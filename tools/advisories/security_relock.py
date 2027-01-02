"""Take one security fix into every affected repository without waiting out the 7-day window.

For a named advisory this finds the lockfiles that pin an affected version, moves only that
package to the oldest version that fixes it, and checks what moved. It stops, and opens
nothing for that repository, when anything else that moved is younger than 7 days or when the
fixed release looks different from the one it replaces: new install code, another publisher,
lost provenance, another registry or a package that was not there before.

An agent runs it from its own machine, so no workflow needs a credential that can write to
every repository. Without `--open` it reports and leaves nothing behind. With `--open` it
pushes a branch and opens a pull request, which goes through the repository's normal review
and checks.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast

from lockfiles import LockfileError, Package, is_lockfile, read_lockfile, read_packages
from osv import OsvError, find_advisories, quote
from registry import RegistryError, read_release
from relock import WINDOW_DAYS, RelockError, relock

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from osv import Advisory
    from registry import Release

ORIGIN = re.compile(r"github\.com[:/](WebbPulse/[\w.-]+?)(?:\.git)?$")
TICKET = re.compile(r"[A-Z]+-\d+")
ADVISORY = re.compile(r"[A-Za-z]+-[\w-]+")
URL_HOST = re.compile(r"https?://([^/\s\"']+)")
PLAIN_VERSION = re.compile(r"\d+(\.\d+)*")
WINDOW = timedelta(days=WINDOW_DAYS)


class RefusedError(RuntimeError):
    """A fix this command will not make, with the reason."""


@dataclass(frozen=True)
class Move:
    """One package version that entered a lockfile.

    Attributes:
        package: The version that entered.
        replaced: The version it replaced.
        release: What the registry says about it.
        age: How long ago it was uploaded.
        named: Whether it is the package being fixed.
        notes: What a reviewer should still look at.
    """

    package: Package
    replaced: Package
    release: Release
    age: timedelta
    named: bool
    notes: tuple[str, ...]

    @property
    def exempt(self) -> bool:
        """Whether it was taken before it was 7 days old."""
        return self.age < WINDOW


@dataclass
class Outcome:
    """What happened in one repository.

    Attributes:
        repository: The repository as owner/name.
        moves: The checked moves by lockfile.
        refusal: Why nothing was opened, if so.
        pull_request: The pull request's address, once opened.
    """

    repository: str
    moves: dict[str, list[Move]] = field(default_factory=dict)
    refusal: str = ""
    pull_request: str = ""


def version_key(version: str) -> tuple[int, ...] | None:
    """Turn a plain numeric version into something that sorts.

    Args:
        version: The version.

    Returns:
        Its numbers without trailing zeros, or None for a pre-release or other form.
    """
    if not PLAIN_VERSION.fullmatch(version):
        return None
    numbers = [int(part) for part in version.split(".")]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def choose_fix(
    package: Package,
    advisory: Advisory,
    lookup: Callable[[list[Package]], dict[Package, list[Advisory]]] = find_advisories,
) -> str:
    """Pick the oldest version above the locked one that fixes an advisory.

    Args:
        package: The locked version.
        advisory: The advisory that affects it.
        lookup: Finds the advisories of packages.

    Returns:
        The version.

    Raises:
        RefusedError: The advisory data is unclear, there is no fix, or it brings another advisory.
    """
    current = version_key(package.version)
    if current is None:
        message = f"{package.name} {package.version} is not a plain version"
        raise RefusedError(message)
    above = sorted(
        (key, version)
        for version in advisory.fixed
        if (key := version_key(version)) is not None and key > current
    )
    if not above:
        message = f"{advisory.id} names no fixed version above {package.name} {package.version}"
        raise RefusedError(message)
    lowest, fixed = above[0]
    for version in advisory.fixed:
        numbers = PLAIN_VERSION.match(version)
        start = version_key(numbers[0]) if numbers else None
        if version_key(version) is None and (start is None or current <= start <= lowest):
            message = f"{advisory.id} also names {version} as fixed, so the lowest fix is unclear"
            raise RefusedError(message)
    candidate = Package(package.ecosystem, package.name, fixed)
    found = lookup([package, candidate])
    present = {item.id for item in found.get(package, [])}
    if advisory.id not in present:
        message = f"{advisory.id} does not affect {package.name} {package.version}"
        raise RefusedError(message)
    known = present - {advisory.id}
    remaining = {item.id for item in found.get(candidate, [])} - known
    if remaining:
        names = ", ".join(sorted(remaining))
        message = f"{package.name} {fixed} is itself affected by {names}"
        raise RefusedError(message)
    return fixed


def check_moves(  # noqa: PLR0913, PLR0917
    path: str,
    before: str,
    after: str,
    fixes: Mapping[Package, str],
    read: Callable[[Package], Release] = read_release,
    now: datetime | None = None,
) -> list[Move]:
    """Check everything a relock moved.

    Args:
        path: The lockfile's path.
        before: Its content on the base branch.
        after: Its content after the relock.
        fixes: The fixed version for each affected one.
        read: Reads a registry record; tests replace it.
        now: The time to measure ages from, or None for the present.

    Returns:
        The moves, all acceptable.

    Raises:
        RefusedError: Something moved that needs a person, or the fix did not land.
    """
    old, new = read_lockfile(path, before), read_lockfile(path, after)
    targets = {Package(package.ecosystem, package.name, fixed) for package, fixed in fixes.items()}
    left = sorted(set(fixes) & new.public)
    if left or not targets <= new.public:
        message = f"{path} does not hold the fixed version after the relock"
        raise RefusedError(message)
    if old.other != new.other:
        message = f"{path}: a package that is not from a public registry moved too"
        raise RefusedError(message)
    hosts = set(URL_HOST.findall(after)) - set(URL_HOST.findall(before))
    if hosts:
        message = f"{path} now downloads from {', '.join(sorted(hosts))}"
        raise RefusedError(message)
    for package in sorted(targets):
        if not any(digest in after for digest in read(package).hashes):
            message = f"{path} does not pin the published hash of {package.name} {package.version}"
            raise RefusedError(message)
    moment = now or datetime.now(UTC)
    return [
        _check_move(package, old.public, new.public, package in targets, read, moment)
        for package in sorted(new.public - old.public)
    ]


def _check_move(  # noqa: PLR0913, PLR0917
    package: Package,
    old: frozenset[Package],
    new: frozenset[Package],
    named: bool,  # noqa: FBT001
    read: Callable[[Package], Release],
    now: datetime,
) -> Move:
    """Check one version that entered a lockfile.

    Args:
        package: The version.
        old: The packages before.
        new: The packages after.
        named: Whether it is the package being fixed.
        read: Reads a registry record.
        now: The time to measure its age from.

    Returns:
        The move.

    Raises:
        RefusedError: It needs a person.
    """
    label = f"{package.name} {package.version}"
    earlier = sorted(
        (item for item in old if item.name == package.name),
        key=lambda item: (item in new, item),
    )
    if not earlier:
        message = f"{label} is a new dependency"
        raise RefusedError(message)
    release, previous = read(package), read(earlier[0])
    age = now - release.uploaded
    problems = {
        f"is {age.days} days old and is not the package being fixed": not named and age < WINDOW,
        "was yanked": release.withdrawn,
        "runs code when it is installed and the version before did not": release.runs_code
        and not previous.runs_code,
        "has no provenance and the version before had it": previous.provenance
        and not release.provenance,
        "was published by an identity the version before did not trust": bool(previous.trusted)
        and not release.publishers & previous.trusted,
    }
    for problem, present in problems.items():
        if present:
            message = f"{label} {problem}"
            raise RefusedError(message)
    notes = {
        "runs code when it is installed, as before": release.runs_code,
        "the registry does not say who published it": not previous.trusted,
        "no provenance": not release.provenance,
    }
    return Move(
        package=package,
        replaced=earlier[0],
        release=release,
        age=age,
        named=named,
        notes=tuple(note for note, present in notes.items() if present),
    )


def render_body(advisories: Sequence[Advisory], outcome: Outcome, ticket: str) -> str:
    """Write the pull request body.

    Args:
        advisories: The advisories fixed.
        outcome: The checked moves.
        ticket: The ticket's key.

    Returns:
        The Markdown.
    """
    early = [
        (path, move)
        for path, moves in sorted(outcome.moves.items())
        for move in moves
        if move.exempt
    ]
    opening = (
        "**SECURITY:** takes a security fix without waiting out the 7-day package-age rule."
        if early
        else "**SECURITY:** takes a security fix. Everything that moved is at least 7 days old."
    )
    lines = [opening, ""]
    for advisory in advisories:
        others = ", ".join(sorted(advisory.aliases - {advisory.id}))
        link = f"[{advisory.id}](https://osv.dev/vulnerability/{advisory.id})"
        lines.append(
            f"- {link}{f' ({others})' if others else ''}, {advisory.severity.lower()}: "
            f"{quote(advisory.summary)}"
        )
    if early:
        links = ", ".join(
            f"[{item.id}](https://osv.dev/vulnerability/{item.id})" for item in advisories
        )
        lines += [
            "",
            "## Exempt from the 7-day wait",
            "| Lockfile | Package | Version | Age | Advisory | The exemption |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        lines += [
            f"| `{path}` | {move.package.name} | {move.package.version} | {move.age.days} days "
            f"| {links} | {describe_exemption(path, move)} |"
            for path, move in early
        ]
    lines += [
        "",
        "## What moved",
        "| Lockfile | Package | From | To | Uploaded | Age | Look at |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    lines += [
        f"| `{path}` | {move.package.name}{' (the fix)' if move.named else ''} "
        f"| {move.replaced.version} | {move.package.version} "
        f"| {move.release.uploaded:%Y-%m-%d %H:%M} UTC | {move.age.days} days "
        f"| {'; '.join(move.notes) or 'nothing'} |"
        for path, moves in sorted(outcome.moves.items())
        for move in moves
    ]
    lines += [
        "",
        "## Checked by `security_relock.py`",
        "- Nothing else that moved is younger than 7 days.",
        "- No new dependency, no new download host, and none of our own packages moved.",
        "- No version is yanked, and none runs install code that the one before did not.",
        "- Where the registry names a publisher, the version before already trusted it.",
        "- None lost its provenance.",
        "- The fixed version has no advisory that the old one did not have.",
        "- The lockfile pins the hash the registry publishes for the fixed version.",
        "- Nothing was installed or built, and no package code ran.",
        "",
        f"Fixes {ticket}",
    ]
    return "\n".join(lines) + "\n"


def describe_exemption(path: str, move: Move) -> str:
    """Say where an exemption lives and when it ends.

    Args:
        path: The lockfile's path.
        move: The exempt move.

    Returns:
        The sentence.
    """
    if not path.endswith("pnpm-lock.yaml"):
        return "used for one run; nothing is left in the repository"
    workspace = path.replace("pnpm-lock.yaml", "pnpm-workspace.yaml")
    ends = move.release.uploaded.astimezone(UTC) + WINDOW
    return (
        f"`{move.package.name}@{move.package.version}` in `{workspace}`; "
        f"remove it after {ends:%Y-%m-%d %H:%M} UTC"
    )


def git(repository: Path, *arguments: str) -> str:
    """Run git in a repository.

    Args:
        repository: The checkout.
        arguments: The git arguments.

    Returns:
        Its output.

    Raises:
        RelockError: git failed.
    """
    result = subprocess.run(  # noqa: S603
        ["git", "-C", str(repository), *arguments],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        message = f"git {arguments[0]} failed: {result.stderr.strip()}"
        raise RelockError(message)
    return result.stdout


def find_clones(root: Path, only: Sequence[str]) -> dict[str, Path]:
    """Find the organisation's clones in a directory.

    Args:
        root: The directory that holds the clones side by side.
        only: Repository names to keep, or nothing for all.

    Returns:
        The clones by owner/name.

    Raises:
        RefusedError: A named repository has no clone there.
    """
    clones: dict[str, Path] = {}
    for directory in sorted(root.iterdir()):
        if (directory / ".git").is_dir():
            origin = ORIGIN.search(
                git(directory, "config", "--default", "", "--get", "remote.origin.url").strip()
            )
            if origin and (not only or origin[1].partition("/")[2] in only):
                clones[origin[1]] = directory
    missing = set(only) - {name.partition("/")[2] for name in clones}
    if missing:
        message = f"no clone in {root} of {', '.join(sorted(missing))}"
        raise RefusedError(message)
    return clones


def base_branch(clone: Path) -> str:
    """Name the branch a fix is made against.

    Args:
        clone: The clone, already fetched.

    Returns:
        staging where the repository has it, otherwise main.
    """
    branches = git(clone, "branch", "--remotes", "--format=%(refname:short)").split()
    return "staging" if "origin/staging" in branches else "main"


def find_affected(clone: Path, base: str, advisory_id: str) -> dict[str, dict[Package, Advisory]]:
    """Find the lockfiles on a branch that pin a version an advisory affects.

    Args:
        clone: The clone.
        base: The branch.
        advisory_id: The advisory, by any of its ids.

    Returns:
        The affected packages by lockfile.

    Raises:
        LockfileError: A lockfile cannot be read.
        OsvError: The advisories could not be looked up.
        RelockError: git failed.
    """
    paths = git(clone, "ls-tree", "-r", "--name-only", f"origin/{base}").splitlines()
    locked = {
        path: read_packages(path, git(clone, "show", f"origin/{base}:{path}"))
        for path in paths
        if is_lockfile(path)
    }
    found = find_advisories({package for packages in locked.values() for package in packages})
    matching = {
        package: advisory
        for package, advisories in found.items()
        for advisory in advisories
        if advisory_id in advisory.aliases
    }
    affected = {
        path: {package: matching[package] for package in packages & matching.keys()}
        for path, packages in locked.items()
    }
    return {path: packages for path, packages in affected.items() if packages}


def relock_checkout(
    checkout: Path, affected: Mapping[str, Mapping[Package, Advisory]]
) -> dict[str, list[Move]]:
    """Relock and check every affected lockfile of a checkout.

    Args:
        checkout: The checkout.
        affected: The affected packages by lockfile.

    Returns:
        The checked moves by lockfile.

    Raises:
        RefusedError: A check failed.
        RelockError: A package manager refused.
        RegistryError: A registry record could not be read.
        LockfileError: A lockfile cannot be read.
        OsvError: The advisories could not be looked up.
    """
    moves: dict[str, list[Move]] = {}
    now = datetime.now(UTC)
    for path, packages in sorted(affected.items()):
        lockfile = checkout / path
        before = lockfile.read_text()
        fixes = {package: choose_fix(package, advisory) for package, advisory in packages.items()}
        for package, fixed in sorted(fixes.items()):
            release = read_release(Package(package.ecosystem, package.name, fixed))
            relock(lockfile, package, fixed, exempt=now - release.uploaded < WINDOW)
        moves[path] = check_moves(path, before, lockfile.read_text(), fixes, now=now)
    return moves


def fix_repository(
    repository: str, clone: Path, advisory_id: str, ticket: str | None, *, publish: bool
) -> Outcome | None:
    """Make, check and optionally publish the fix for one repository.

    Args:
        repository: The repository as owner/name.
        clone: Its clone.
        advisory_id: The advisory.
        ticket: The ticket the pull request belongs to.
        publish: Whether to push the branch and open the pull request.

    Returns:
        The outcome, or None when the repository is not affected.
    """
    outcome = Outcome(repository)
    try:
        git(clone, "fetch", "--quiet", "--prune", "origin")
        base = base_branch(clone)
        affected = find_affected(clone, base, advisory_id)
        if not affected:
            return None
        if publish and ticket is None:
            name = repository.partition("/")[2]
            message = f"give its ticket with --ticket {name}=KEY-N"
            raise RefusedError(message)  # noqa: TRY301
        branch = f"tw/{advisory_id.lower()}"
        checkout = clone / ".claude" / "worktrees" / advisory_id.lower()
        git(clone, "worktree", "add", "--quiet", str(checkout), "-b", branch, f"origin/{base}")
        kept = False
        try:
            outcome.moves = relock_checkout(checkout, affected)
            if publish and ticket is not None:
                kept = True
                advisories = {
                    advisory.id: advisory
                    for packages in affected.values()
                    for advisory in packages.values()
                }
                body = render_body(list(advisories.values()), outcome, ticket)
                names = {package.name for packages in affected.values() for package in packages}
                title = f"{ticket}: Fix {advisory_id} in {', '.join(sorted(names))}"
                outcome.pull_request = _publish(checkout, repository, base, branch, title, body)
        finally:
            if not kept:
                git(checkout, "restore", ".")
                git(clone, "worktree", "remove", str(checkout))
                git(clone, "branch", "--quiet", "-D", branch)
    except (RefusedError, RelockError, RegistryError, LockfileError, OsvError) as error:
        outcome.refusal = str(error)
    return outcome


def _publish(  # noqa: PLR0913, PLR0917
    checkout: Path, repository: str, base: str, branch: str, title: str, body: str
) -> str:
    """Commit and push the relock and open its pull request.

    Args:
        checkout: The checkout.
        repository: The repository as owner/name.
        base: The branch to merge into.
        branch: The branch to push.
        title: The commit and pull request title.
        body: The pull request body.

    Returns:
        The pull request's address.

    Raises:
        RelockError: git or the pull request call failed.
    """
    git(checkout, "commit", "--quiet", "--all", "--message", title, "--message", body)
    git(checkout, "push", "--quiet", "--set-upstream", "origin", branch)
    result = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "webbpulse-gh",
            "pr",
            "create",
            "--repo",
            repository,
            "--base",
            base,
            "--head",
            branch,
            "--title",
            title,
            "--body-file",
            "-",
        ],
        input=body,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        message = f"{branch} is pushed but its pull request failed: {result.stderr.strip()}"
        raise RelockError(message)
    return result.stdout.strip()


def describe(outcome: Outcome) -> str:
    """Say what happened in one repository.

    Args:
        outcome: The outcome.

    Returns:
        A few lines of text.
    """
    if outcome.refusal:
        return f"REFUSED {outcome.repository}: {outcome.refusal}"
    lines = [f"{'OPENED' if outcome.pull_request else 'READY'} {outcome.repository}"]
    if outcome.pull_request:
        lines.append(f"  {outcome.pull_request}")
    lines += [
        f"  {path}: {move.package.name} {move.replaced.version} -> {move.package.version}, "
        f"{move.age.days} days old" + "".join(f"; {note}" for note in move.notes)
        for path, moves in sorted(outcome.moves.items())
        for move in moves
    ]
    return "\n".join(lines)


def parse_tickets(values: Sequence[str]) -> dict[str, str]:
    """Read the NAME=KEY-N arguments.

    Args:
        values: The arguments.

    Returns:
        Ticket keys by repository name.

    Raises:
        RefusedError: An argument has another form.
    """
    tickets: dict[str, str] = {}
    for value in values:
        name, _, key = value.partition("=")
        if not name or not TICKET.fullmatch(key):
            message = f"--ticket takes NAME=KEY-N, not {value}"
            raise RefusedError(message)
        tickets[name] = key
    return tickets


def main(argv: Sequence[str] | None = None) -> int:
    """Fix one advisory in every affected clone.

    Args:
        argv: The arguments after the program name, or None for sys.argv.

    Returns:
        0 when every affected repository was fixed, 1 when one was refused, 2 on bad usage.
    """
    parser = argparse.ArgumentParser(description="Take one security fix into every repository.")
    parser.add_argument("--advisory", required=True, help="a GHSA, CVE or PYSEC id")
    parser.add_argument("--clones", type=Path, required=True, help="the directory of clones")
    parser.add_argument("--only", action="append", default=[], help="a repository name")
    parser.add_argument("--ticket", action="append", default=[], help="NAME=KEY-N")
    parser.add_argument("--open", action="store_true", help="push and open pull requests")
    namespace = parser.parse_args(argv)
    advisory_id = cast("str", namespace.advisory)
    try:
        if not ADVISORY.fullmatch(advisory_id):
            message = f"{advisory_id} is not an advisory id"
            raise RefusedError(message)  # noqa: TRY301
        if cast("bool", namespace.open) and not os.environ.get("WEBBPULSE_AGENT_ID"):
            message = "set WEBBPULSE_AGENT_ID, which webbpulse-gh needs to open a pull request"
            raise RefusedError(message)  # noqa: TRY301
        tickets = parse_tickets(cast("list[str]", namespace.ticket))
        clones = find_clones(cast("Path", namespace.clones), cast("list[str]", namespace.only))
    except (RefusedError, RelockError) as error:
        print(error, file=sys.stderr)
        return 2
    outcomes = [
        outcome
        for repository, clone in clones.items()
        if (
            outcome := fix_repository(
                repository,
                clone,
                advisory_id,
                tickets.get(repository.partition("/")[2]),
                publish=cast("bool", namespace.open),
            )
        )
    ]
    for outcome in outcomes:
        print(describe(outcome))
    if not outcomes:
        print(f"No lockfile in {len(clones)} repositories is affected by {advisory_id}.")
    return int(any(outcome.refusal for outcome in outcomes))


if __name__ == "__main__":
    sys.exit(main())
