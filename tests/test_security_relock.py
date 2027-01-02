"""PLAT-1107: tools/advisories/security_relock.py takes one security fix and nothing else."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "advisories"))

import security_relock  # noqa: E402
from lockfiles import Package  # noqa: E402
from osv import Advisory, OsvError  # noqa: E402
from registry import RegistryError, Release, read_release  # noqa: E402
from relock import RelockError, relock, run_command  # noqa: E402
from security_relock import (  # noqa: E402
    Move,
    Outcome,
    RefusedError,
    check_moves,
    choose_fix,
    main,
    relock_checkout,
    render_body,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

NOW = datetime(2027, 1, 1, tzinfo=UTC)
OLD = Package("npm", "glob", "15.0.12")
FIXED = Package("npm", "glob", "15.0.14")
ADVISORY = Advisory(
    "GHSA-aaaa",
    frozenset({"GHSA-aaaa", "CVE-1"}),
    "HIGH",
    "Bad glob",
    ("14.9.0", "16.0.0", "15.0.14", "16.0.0-rc.1"),
)


def release(  # noqa: PLR0913
    days: int = 30,
    *,
    runs_code: bool = False,
    publishers: frozenset[str] = frozenset({"npm:alice"}),
    trusted: frozenset[str] = frozenset({"npm:alice", "npm:bob"}),
    provenance: bool = True,
    withdrawn: bool = False,
) -> Release:
    """Build a registry record.

    Args:
        days: Its age.
        runs_code: Whether installing it runs code.
        publishers: Who published it.
        trusted: Who may publish the next one.
        provenance: Whether it has provenance.
        withdrawn: Whether it was yanked.

    Returns:
        The release.
    """
    return Release(
        uploaded=NOW - timedelta(days=days),
        runs_code=runs_code,
        publishers=publishers,
        trusted=trusted,
        provenance=provenance,
        withdrawn=withdrawn,
        hashes=frozenset({"sha512-ok"}),
    )


def npm_lock(
    *packages: str, host: str = "https://registry.npmjs.org", integrity: str = "sha512-ok"
) -> str:
    """Build a package-lock.json.

    Args:
        packages: The packages as name@version.
        host: Where they download from.
        integrity: The hash they are pinned to.

    Returns:
        The JSON.
    """
    entries: dict[str, dict[str, str]] = {"": {"name": "app"}}
    for package in packages:
        name, _, version = package.rpartition("@")
        entries[f"node_modules/{name}"] = {
            "version": version,
            "resolved": f"{host}/{name}/-/{version}.tgz",
            "integrity": integrity,
        }
    return json.dumps({"lockfileVersion": 3, "packages": entries})


def check(before: str, after: str, records: dict[str, Release] | None = None) -> list[Move]:
    """Check a relock of glob against fixed registry records.

    Args:
        before: The lockfile before.
        after: The lockfile after.
        records: Records by name@version; anything else is an ordinary old release.

    Returns:
        The moves.
    """
    known = records or {}
    return check_moves(
        "package-lock.json",
        before,
        after,
        {OLD: FIXED.version},
        lambda package: known.get(f"{package.name}@{package.version}", release()),
        NOW,
    )


def test_the_named_package_may_be_young() -> None:
    """The fix itself is exempt from the window, and its age is reported."""
    moves = check(
        npm_lock("glob@15.0.12", "other@1.0.0"),
        npm_lock("glob@15.0.14", "other@1.0.0"),
        {"glob@15.0.14": release(1)},
    )
    assert [(move.package, move.replaced, move.age.days, move.named) for move in moves] == [
        (FIXED, OLD, 1, True)
    ]


@pytest.mark.parametrize(("days", "allowed"), [(6, False), (7, True)])
def test_a_second_package_must_be_seven_days_old(days: int, *, allowed: bool) -> None:
    """A relock that also moves another young package is refused."""
    before = npm_lock("glob@15.0.12", "minimatch@11.0.25")
    after = npm_lock("glob@15.0.14", "minimatch@11.0.26")
    records = {"glob@15.0.14": release(1), "minimatch@11.0.26": release(days)}
    if allowed:
        assert len(check(before, after, records)) == 2
        return
    with pytest.raises(RefusedError, match=r"minimatch 11\.0\.26 is 6 days old"):
        check(before, after, records)


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        (release(1, runs_code=True), "runs code"),
        (release(1, provenance=False), "no provenance"),
        (release(1, publishers=frozenset({"npm:mallory"})), "did not trust"),
        (release(1, withdrawn=True), "yanked"),
    ],
)
def test_a_fix_that_looks_different_is_refused(record: Release, reason: str) -> None:
    """The fix itself is still checked against the release it replaces."""
    with pytest.raises(RefusedError, match=reason):
        check(npm_lock("glob@15.0.12"), npm_lock("glob@15.0.14"), {"glob@15.0.14": record})


@pytest.mark.parametrize(
    ("after", "reason"),
    [
        (npm_lock("glob@15.0.14", "extra@1.0.0"), "extra 1.0.0 is a new dependency"),
        (npm_lock("glob@15.0.12"), "does not hold the fixed version"),
        (npm_lock("glob@15.0.13"), "does not hold the fixed version"),
        (npm_lock("glob@15.0.14", "@webbpulse/ui@2.0.0"), "not from a public registry"),
        (npm_lock("glob@15.0.14", host="https://evil.example"), "not hold the fixed version"),
    ],
)
def test_anything_unexpected_in_the_lockfile_is_refused(after: str, reason: str) -> None:
    """New dependencies, a missing fix and our own packages moving all stop the run."""
    with pytest.raises(RefusedError, match=reason):
        check(npm_lock("glob@15.0.12"), after)


def test_a_new_download_host_is_refused() -> None:
    """An address the lockfile did not use before stops the run."""
    after = json.loads(npm_lock("glob@15.0.14"))
    after["packages"][""]["funding"] = "https://evil.example/x"
    with pytest.raises(RefusedError, match=r"downloads from evil\.example"):
        check(npm_lock("glob@15.0.12"), json.dumps(after))


def test_picks_the_oldest_fix_above_the_locked_version() -> None:
    """Fixes for older release lines and pre-releases are passed over."""
    assert choose_fix(OLD, ADVISORY, lambda _: {OLD: [ADVISORY]}) == "15.0.14"


def test_a_fix_with_its_own_advisory_is_refused() -> None:
    """An advisory the old version also has is tolerated; a new one is not."""
    shared = Advisory("GHSA-both", frozenset({"GHSA-both"}), "LOW", "", ())
    fresh = Advisory("GHSA-new", frozenset({"GHSA-new"}), "LOW", "", ())
    assert choose_fix(OLD, ADVISORY, lambda _: {OLD: [ADVISORY, shared], FIXED: [shared]})
    with pytest.raises(RefusedError, match="GHSA-new"):
        choose_fix(OLD, ADVISORY, lambda _: {OLD: [ADVISORY], FIXED: [fresh]})


def test_an_advisory_without_a_fix_is_refused() -> None:
    """There is nothing to move to."""
    unfixed = Advisory("GHSA-aaaa", frozenset({"GHSA-aaaa"}), "HIGH", "", ())
    with pytest.raises(RefusedError, match="no fixed version"):
        choose_fix(OLD, unfixed, lambda _: {OLD: [unfixed]})


@pytest.mark.parametrize("odd", ["15.0.13-rc.1", "15.0.14-rc.1", "latest"])
def test_an_unclear_lowest_fix_is_refused(odd: str) -> None:
    """A version that cannot be ordered might be the lowest fix."""
    unclear = Advisory("GHSA-aaaa", frozenset({"GHSA-aaaa"}), "HIGH", "", ("15.0.14", odd))
    with pytest.raises(RefusedError, match="unclear"):
        choose_fix(OLD, unclear, lambda _: {OLD: [unclear]})


def test_a_version_the_advisory_does_not_affect_is_refused() -> None:
    """The command runs for nothing but an advisory on the locked version."""
    with pytest.raises(RefusedError, match="does not affect"):
        choose_fix(OLD, ADVISORY, lambda _: {})


def test_a_fix_without_its_published_hash_is_refused() -> None:
    """The lockfile has to pin the archive the registry describes."""
    with pytest.raises(RefusedError, match="published hash"):
        check(npm_lock("glob@15.0.12"), npm_lock("glob@15.0.14", integrity="sha512-other"))


@pytest.mark.parametrize(("age", "exempt"), [(6, True), (7, False), (60, False)])
def test_only_a_fix_inside_the_window_is_exempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age: int, *, exempt: bool
) -> None:
    """A fix that is already 7 days old needs no exemption, so it gets none."""
    asked: list[bool] = []
    record = replace(release(), uploaded=datetime.now(UTC) - timedelta(days=age, minutes=1))

    def fake(lockfile: Path, *_: object, exempt: bool) -> None:
        """Record the request and write the fixed lockfile.

        Args:
            lockfile: The lockfile.
            exempt: Whether the window is lifted.
        """
        asked.append(exempt)
        lockfile.write_text(npm_lock("glob@15.0.14"))

    monkeypatch.setattr(security_relock, "relock", fake)
    monkeypatch.setattr(security_relock, "choose_fix", lambda *_: "15.0.14")
    monkeypatch.setattr(security_relock, "read_release", lambda _: record)
    monkeypatch.setattr(
        security_relock,
        "check_moves",
        lambda *arguments, now: check_moves(*arguments, lambda _: record, now),
    )
    (tmp_path / "package-lock.json").write_text(npm_lock("glob@15.0.12"))
    moves = relock_checkout(tmp_path, {"package-lock.json": {OLD: ADVISORY}})
    assert asked == [exempt]
    assert [move.exempt for move in moves["package-lock.json"]] == [exempt]


def npm_registry(config: str, *, scripts: dict[str, str] | None = None) -> dict[str, object]:
    """Build an npm registry document with one version published from CI.

    Args:
        config: The trusted publisher's id.
        scripts: The version's scripts.

    Returns:
        The document.
    """
    return {
        "time": {"15.0.14": "2026-12-25T00:00:00.000Z"},
        "versions": {
            "15.0.14": {
                "dist": {"tarball": "t", "integrity": "i", "attestations": {}},
                "scripts": scripts or {"test": "x"},
                "maintainers": [{"name": "alice"}],
                "_npmUser": {
                    "name": "GitHub Actions",
                    "trustedPublisher": {"id": "github", "oidcConfigId": config},
                },
            }
        },
    }


def test_reads_an_npm_release() -> None:
    """Both spellings of a trusted publisher's id are the same identity."""
    new = read_release(FIXED, lambda *_: npm_registry("abc"))
    old = read_release(FIXED, lambda *_: npm_registry("oidc:abc"))
    assert new.publishers == old.publishers == {"ci:abc"}
    assert new.trusted == {"ci:abc", "npm:alice"}
    assert new.provenance
    assert not new.runs_code
    scripted = read_release(FIXED, lambda *_: npm_registry("abc", scripts={"postinstall": "x"}))
    assert scripted.runs_code


@pytest.mark.parametrize(("status", "readable"), [(404, True), (503, False)])
def test_reads_a_pypi_release(status: int, *, readable: bool) -> None:
    """Missing provenance is a fact about the release; an outage is an error."""

    def transport(url: str, *_: object) -> object:
        """Answer like PyPI.

        Args:
            url: The address.

        Returns:
            The release document.

        Raises:
            OsvError: The address is the provenance lookup.
        """
        if "/integrity/" in url:
            message = f"{url} answered HTTP {status}"
            raise OsvError(message)
        file = {
            "filename": "a.tar.gz",
            "packagetype": "sdist",
            "upload_time_iso_8601": "2026-12-25T00:00:00Z",
            "yanked": False,
            "digests": {"sha256": "ab"},
        }
        return {"urls": [file]}

    package = Package("PyPI", "a", "1.0")
    if not readable:
        with pytest.raises(RegistryError):
            read_release(package, transport)
        return
    found = read_release(package, transport)
    assert found.runs_code
    assert not found.provenance
    assert not found.publishers
    assert found.hashes == {"sha256:ab"}


@pytest.mark.parametrize("exempt", [True, False])
def test_uv_exempts_only_a_young_fix_for_one_run(tmp_path: Path, *, exempt: bool) -> None:
    """The exemption uv records is dropped, and the lockfile is checked without it."""
    lockfile = tmp_path / "uv.lock"
    head = 'version = 1\n\n[options]\nexclude-newer-span = "P7D"\n\n'
    lockfile.write_text(f'{head}[[package]]\nname = "a"\n')
    commands: list[Sequence[str]] = []

    def run(command: Sequence[str], _: Path) -> None:
        """Write what uv would.

        Args:
            command: The command.
        """
        commands.append(command)
        if "--check" not in command:
            exempt = "[options.exclude-newer-package]\na = false\n\n"
            lockfile.write_text(f'{head}{exempt}[[package]]\nname = "a"\nversion = "2"\n')

    relock(lockfile, Package("PyPI", "a", "1"), "2", exempt=exempt, run=run)
    assert lockfile.read_text() == f'{head}[[package]]\nname = "a"\nversion = "2"\n'
    first, second = (" ".join(command) for command in commands)
    assert "--exclude-newer 7 days" in first
    assert ("--exclude-newer-package a=false" in first) is exempt
    assert "--upgrade-package a==2" in first
    assert second == "uv lock --check --no-build"
    assert "--no-build" in first


def test_npm_moves_the_entry_and_keeps_the_window(tmp_path: Path) -> None:
    """Exact pins and every copy move; npm then resolves the rest inside the window."""
    lockfile = tmp_path / "package-lock.json"
    lockfile.write_text(npm_lock("glob@15.0.12", "a/node_modules/glob@14.0.0"))
    manifest = tmp_path / "package.json"
    manifest.write_text('{"overrides": {"glob": "15.0.12", "x": "15.0.12"}}')
    commands: list[Sequence[str]] = []
    relock(
        lockfile,
        OLD,
        "15.0.14",
        exempt=True,
        run=lambda command, _: commands.append(command),
        manifest=lambda _: {
            "dist": {"tarball": "https://registry.npmjs.org/new.tgz", "integrity": "sha512-n"},
            "dependencies": {"minimatch": "^11.0.26"},
        },
    )
    entries = json.loads(lockfile.read_text())["packages"]
    assert entries["node_modules/glob"] == {
        "version": "15.0.14",
        "resolved": "https://registry.npmjs.org/new.tgz",
        "integrity": "sha512-n",
        "dependencies": {"minimatch": "^11.0.26"},
    }
    assert entries["node_modules/a/node_modules/glob"]["version"] == "14.0.0"
    assert json.loads(manifest.read_text())["overrides"] == {"glob": "15.0.14", "x": "15.0.12"}
    assert {"--ignore-scripts", "--allow-git=none", "--min-release-age=7"} <= set(commands[0])


@pytest.mark.parametrize("exempt", [True, False])
def test_pnpm_keeps_only_the_exact_exemption(tmp_path: Path, *, exempt: bool) -> None:
    """The override goes before the last run; a young exact version stays exempt."""
    (tmp_path / "package.json").write_text('{"packageManager": "pnpm@12.28.0+sha512.a"}')
    workspace = tmp_path / "pnpm-workspace.yaml"
    (tmp_path / "pnpm-lock.yaml").write_text("")
    workspace.write_text("minimumReleaseAgeExclude:\n  - '@webbpulse/*'\n")
    seen: list[tuple[Sequence[str], str]] = []
    relock(
        tmp_path / "pnpm-lock.yaml",
        OLD,
        "15.0.14",
        exempt=exempt,
        run=lambda command, _: seen.append((command, workspace.read_text())),
    )
    added = "  - 'glob@15.0.14'\n" if exempt else ""
    kept = f"minimumReleaseAgeExclude:\n{added}  - '@webbpulse/*'\n"
    assert [text for _, text in seen] == [
        f"{kept}overrides:\n  'glob@15.0.12': 15.0.14\n",
        kept,
    ]
    assert workspace.read_text() == kept
    assert "pnpm@12.28.0" in seen[0][0]
    command = seen[0][0]
    assert command.index("--ignore-scripts") < command.index("pnpm@12.28.0")
    assert command.count("--ignore-scripts") == 2
    assert {"--lockfile-only", "--config.minimum-release-age=10080"} <= set(command)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("package-lock.json", '{"resolved": "git+ssh://git@github.com/a/b.git#c"}'),
        ("pnpm-lock.yaml", "resolution: {commit: c, repo: r, type: git}"),
        ("pnpm-lock.yaml", "tarball: https://codeload.github.com/a/b/tar.gz/c"),
    ],
)
def test_a_git_dependency_is_refused_before_anything_runs(
    tmp_path: Path, name: str, text: str
) -> None:
    """Both npm and pnpm prepare a git dependency by running its code."""
    lockfile = tmp_path / name
    lockfile.write_text(text)
    with pytest.raises(RelockError, match="git dependency"):
        relock(lockfile, OLD, "15.0.14", exempt=True, run=lambda *_: pytest.fail("ran"))


@pytest.mark.parametrize("hook", [".pnpmfile.cjs", "pnpm-workspace.yaml"])
def test_pnpm_hooks_are_refused_before_anything_runs(tmp_path: Path, hook: str) -> None:
    """A hook file, or a package that may bring one, would run while pnpm resolves."""
    (tmp_path / "package.json").write_text('{"packageManager": "pnpm@12.28.0"}')
    (tmp_path / "pnpm-lock.yaml").write_text("")
    (tmp_path / hook).write_text("configDependencies:\n  a: 1.0.0\n")
    with pytest.raises(RelockError, match="hooks"):
        relock(
            tmp_path / "pnpm-lock.yaml",
            OLD,
            "15.0.14",
            exempt=True,
            run=lambda *_: pytest.fail("ran"),
        )


def run_git(directory: Path, *arguments: str) -> str:
    """Run git in a test repository.

    Args:
        directory: The repository.
        arguments: The arguments.

    Returns:
        Its output.
    """
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *arguments]
    result = subprocess.run(  # noqa: S603
        command, cwd=directory, check=True, capture_output=True, text=True
    )
    return result.stdout


@pytest.fixture
def clones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Build a directory with one affected clone whose base is staging.

    Args:
        tmp_path: The test's directory.
        monkeypatch: Replaces the advisory lookup.

    Returns:
        The directory of clones.
    """
    origin = tmp_path / "WebbPulse" / "App.git"
    origin.mkdir(parents=True)
    run_git(origin, "init", "--quiet", "--bare", "--initial-branch=main")
    clone = tmp_path / "clones" / "App"
    clone.mkdir(parents=True)
    run_git(clone, "init", "--quiet", "--initial-branch=main")
    (clone / "package-lock.json").write_text(npm_lock("glob@15.0.12"))
    run_git(clone, "add", ".")
    run_git(clone, "commit", "--quiet", "--message", "base")
    address = "https://github.com/WebbPulse/App.git"
    run_git(clone, "remote", "add", "origin", address)
    run_git(clone, "config", f"url.{origin}.insteadOf", address)
    run_git(clone, "push", "--quiet", "origin", "main", "main:staging")
    monkeypatch.setattr(
        security_relock,
        "find_advisories",
        lambda packages: {OLD: [ADVISORY]} if OLD in packages else {},
    )
    return clone.parent


def fake_relock(after: str) -> Callable[..., dict[str, list[Move]]]:
    """Build a relock that writes a lockfile without calling a package manager.

    Args:
        after: The lockfile it writes.

    Returns:
        The replacement for relock_checkout.
    """

    def replace(checkout: Path, affected: dict[str, object]) -> dict[str, list[Move]]:
        """Write the lockfile and check it.

        Args:
            checkout: The checkout.
            affected: The affected lockfiles.

        Returns:
            The moves.
        """
        (path,) = affected
        before = (checkout / path).read_text()
        (checkout / path).write_text(after)
        return {path: check(before, after)}

    return replace


def test_a_dry_run_reports_and_leaves_nothing_behind(
    clones: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without --open there is no branch and no worktree afterwards."""
    monkeypatch.setattr(security_relock, "relock_checkout", fake_relock(npm_lock("glob@15.0.14")))
    assert main(["--advisory", "CVE-1", "--clones", str(clones)]) == 0
    assert "glob 15.0.12 -> 15.0.14" in capsys.readouterr().out
    assert run_git(clones / "App", "branch", "--list", "tw/*") == ""
    assert len(run_git(clones / "App", "worktree", "list").splitlines()) == 1


def test_a_refusal_fails_the_run_and_cleans_up(
    clones: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refused repository is named, opens nothing and leaves nothing behind."""
    published: list[object] = []
    monkeypatch.setenv("WEBBPULSE_AGENT_ID", "agent")
    monkeypatch.setattr(security_relock, "_publish", lambda *arguments: published.append(arguments))
    monkeypatch.setattr(
        security_relock, "relock_checkout", fake_relock(npm_lock("glob@15.0.14", "new@1.0.0"))
    )
    arguments = ["--advisory", "CVE-1", "--clones", str(clones), "--open", "--ticket", "App=CAR-1"]
    assert main(arguments) == 1
    assert "REFUSED WebbPulse/App: new 1.0.0 is a new dependency" in capsys.readouterr().out
    assert published == []
    assert run_git(clones / "App", "branch", "--list", "tw/*") == ""


def test_open_publishes_against_staging(
    clones: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With --open the checked relock becomes one pull request into staging."""
    published: list[tuple[str, ...]] = []

    def publish(_: Path, *arguments: str) -> str:
        """Record the pull request.

        Args:
            arguments: The repository, base, branch, title and body.

        Returns:
            An address.
        """
        published.append(arguments)
        return "https://example/pull/1"

    monkeypatch.setenv("WEBBPULSE_AGENT_ID", "agent")
    monkeypatch.setattr(security_relock, "_publish", publish)
    monkeypatch.setattr(security_relock, "relock_checkout", fake_relock(npm_lock("glob@15.0.14")))
    arguments = ["--advisory", "CVE-1", "--clones", str(clones), "--open", "--ticket", "App=CAR-1"]
    assert main(arguments) == 0
    assert "OPENED WebbPulse/App" in capsys.readouterr().out
    repository, base, branch, title, body = published[0]
    assert (repository, base, branch) == ("WebbPulse/App", "staging", "tw/cve-1")
    assert title == "CAR-1: Fix CVE-1 in glob"
    assert body.endswith("Fixes CAR-1\n")


def test_open_needs_an_agent_id_before_anything_is_pushed(
    clones: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the id webbpulse-gh would refuse after the branch was already pushed."""
    monkeypatch.delenv("WEBBPULSE_AGENT_ID", raising=False)
    monkeypatch.setattr(security_relock, "fix_repository", pytest.fail)
    assert main(["--advisory", "CVE-1", "--clones", str(clones), "--open"]) == 2
    assert "WEBBPULSE_AGENT_ID" in capsys.readouterr().err


def test_open_needs_a_ticket(
    clones: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pull request without a ticket is not opened."""
    monkeypatch.setenv("WEBBPULSE_AGENT_ID", "agent")
    assert main(["--advisory", "CVE-1", "--clones", str(clones), "--open"]) == 1
    assert "--ticket App=KEY-N" in capsys.readouterr().out


def test_an_unaffected_clone_is_left_alone(
    clones: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An advisory no lockfile has is a success that says so."""
    assert main(["--advisory", "CVE-2", "--clones", str(clones)]) == 0
    assert "No lockfile in 1 repositories is affected" in capsys.readouterr().out


@pytest.mark.parametrize("advisory", ["--upload-pack=x", "../x", "x"])
def test_an_odd_advisory_id_is_refused(advisory: str, tmp_path: Path) -> None:
    """The id names a branch and a directory, so its form is checked."""
    assert main([f"--advisory={advisory}", "--clones", str(tmp_path)]) == 2


def test_the_pull_request_names_what_was_checked() -> None:
    """The body carries the advisory ids, each move with its age, and what to look at."""
    move = Move(FIXED, OLD, release(1), timedelta(days=1), named=True, notes=("no provenance",))
    body = render_body([ADVISORY], Outcome("WebbPulse/App", {"package-lock.json": [move]}), "CAR-1")
    assert "GHSA-aaaa](https://osv.dev/vulnerability/GHSA-aaaa) (CVE-1), high: `Bad glob`" in body
    assert "| glob (the fix) | 15.0.12 | 15.0.14 |" in body
    assert "| 1 days | no provenance |" in body


@pytest.mark.parametrize(
    ("lockfile", "left"),
    [
        ("backend/uv.lock", "used for one run; nothing is left in the repository"),
        ("web/package-lock.json", "used for one run; nothing is left in the repository"),
        (
            "web/pnpm-lock.yaml",
            "`glob@15.0.14` in `web/pnpm-workspace.yaml`; remove it after 2027-01-07 00:00 UTC",
        ),
    ],
)
def test_the_pull_request_names_an_exemption(lockfile: str, left: str) -> None:
    """Every manager's exemption is visible, and a pnpm one says when it ends."""
    move = Move(FIXED, OLD, release(1), timedelta(days=1), named=True, notes=())
    body = render_body([ADVISORY], Outcome("WebbPulse/App", {lockfile: [move]}), "CAR-1")
    assert body.startswith("**SECURITY:** takes a security fix without waiting")
    link = "[GHSA-aaaa](https://osv.dev/vulnerability/GHSA-aaaa)"
    assert f"| `{lockfile}` | glob | 15.0.14 | 1 days | {link} | {left} |" in body


def test_the_pull_request_claims_no_exemption_for_an_old_fix() -> None:
    """A fix that is 7 days old is still marked, without an exemption."""
    move = Move(FIXED, OLD, release(7), timedelta(days=7), named=True, notes=())
    body = render_body([ADVISORY], Outcome("WebbPulse/App", {"pnpm-lock.yaml": [move]}), "CAR-1")
    assert body.startswith("**SECURITY:** takes a security fix. Everything")
    assert "## Exempt" not in body


def test_a_failing_package_manager_is_a_refusal(tmp_path: Path) -> None:
    """The last lines of its error are kept for the report."""
    with pytest.raises(RelockError, match="too young"):
        run_command([sys.executable, "-c", "import sys; sys.exit('too young')"], tmp_path)
