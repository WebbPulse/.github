"""Plan, select and record duration-balanced pytest shards for python-ci.yml.

python-ci.yml runs one pytest job per test group: one per domain directory, plus `shared`
for everything outside them. A caller that opts in through the `pytest-shards` input splits
a slow group into several jobs. This tool decides which test files each job runs, balancing
the jobs by the per-file durations the caller commits, and turns a run's JUnit reports back
into that durations file so it can be refreshed.

Every shard of a group sees the same file list and the same durations, so the assignment is
deterministic. Shard 1 runs the group root with every file of the other shards ignored, so a
file the walk below does not recognise still runs exactly once, in shard 1.

The tool uses only the standard library: discover runs it in a bare interpreter.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import shlex
import sys
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

SHARED = "shared"
MAX_SHARDS = 32
DEFAULT_SECONDS = 1.0
NORECURSE = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}", "__pycache__")


class ShardEntry(TypedDict):
    """One matrix entry of a pytest job.

    Attributes:
        domain: The group the job runs, a domain name or `shared`.
        shard: The 1-based shard index.
        shards: How many shards the group has.
        label: A file-name-safe name for the job's reports and artifacts.
        title: The text the job name shows between the parentheses of `Tests (...)`.
    """

    domain: str
    shard: int
    shards: int
    label: str
    title: str


class ShardError(Exception):
    """Raised when the caller's shard configuration cannot be honoured."""


@dataclass(frozen=True)
class Layout:
    """Where a project keeps its tests.

    Attributes:
        test_root: The directory the shared group sweeps.
        domains_root: The parent of the per-domain test directories.
    """

    test_root: str
    domains_root: str


@dataclass(frozen=True)
class Group:
    """The files one test group would run unsharded.

    Attributes:
        root: The path pytest is given for the group, relative to the project.
        ignore: A path pytest is told to ignore for the group, or None.
        files: Every test file under root and outside ignore, sorted.
    """

    root: str
    ignore: str | None
    files: tuple[str, ...]


def read_layout(project: Path) -> Layout:
    """Read the test roots from the project's `[tool.webbpulse.ci]` table.

    Args:
        project: The directory holding pyproject.toml.

    Returns:
        The roots, with python-ci.yml's defaults for any key left out.
    """
    table: dict[str, object] = {}
    path = project / "pyproject.toml"
    if path.is_file():
        with path.open("rb") as handle:
            document = tomllib.load(handle)
        tool = document.get("tool", {})
        table = tool.get("webbpulse", {}).get("ci", {}) if isinstance(tool, dict) else {}
    test_root = str(table.get("test-root", "tests"))
    domains_root = str(table.get("domains-root", f"{test_root}/domains"))
    return Layout(test_root=test_root, domains_root=domains_root)


def is_test_file(name: str) -> bool:
    """Say whether a file name matches pytest's default test module patterns.

    Args:
        name: The file's base name.

    Returns:
        True for `test_*.py` and `*_test.py`.
    """
    return fnmatch.fnmatch(name, "test_*.py") or fnmatch.fnmatch(name, "*_test.py")


def is_pruned(name: str) -> bool:
    """Say whether pytest's default norecursedirs skips a directory.

    Args:
        name: The directory's base name.

    Returns:
        True when pytest would not recurse into it.
    """
    return any(fnmatch.fnmatch(name, pattern) for pattern in NORECURSE)


def walk(project: Path, root: str, ignore: str | None) -> tuple[str, ...]:
    """List the test files under a root, as pytest would collect them by default.

    Args:
        project: The project directory the paths are relative to.
        root: The directory to walk, relative to project.
        ignore: A directory below root to leave out, relative to project, or None.

    Returns:
        The test files as POSIX paths relative to project, sorted.
    """
    base = project / root
    if not base.is_dir():
        return ()
    skip = (project / ignore).resolve() if ignore else None
    found: list[str] = []
    pending = [base]
    while pending:
        directory = pending.pop()
        if skip is not None and directory.resolve() == skip:
            continue
        for entry in sorted(directory.iterdir()):
            if entry.is_dir():
                if not is_pruned(entry.name):
                    pending.append(entry)
            elif is_test_file(entry.name):
                found.append(entry.relative_to(project).as_posix())
    return tuple(sorted(found))


def resolve_group(project: Path, layout: Layout, name: str) -> Group:
    """Work out what a test group runs.

    Args:
        project: The project directory.
        layout: The project's test roots.
        name: A domain name, or `shared`.

    Returns:
        The group's pytest root, ignore path and files.
    """
    if name == SHARED:
        ignore = layout.domains_root if (project / layout.domains_root).is_dir() else None
        return Group(root=layout.test_root, ignore=ignore, files=walk(project, layout.test_root, ignore))
    root = f"{layout.domains_root}/{name}"
    return Group(root=root, ignore=None, files=walk(project, root, None))


def load_durations(path: Path) -> dict[str, float]:
    """Load per-file test durations in seconds.

    Both a per-file map (`{"tests/test_a.py": 12.5}`) and pytest-split's per-test map
    (`{"tests/test_a.py::test_b": 0.4}`) are accepted; per-test entries add up per file.

    Args:
        path: The durations file. A missing file means no durations.

    Returns:
        Seconds by test file path.

    Raises:
        ShardError: When the file is not a JSON object of non-negative numbers.
    """
    if not path.is_file():
        return {}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        message = f"{path} is not valid JSON: {error}"
        raise ShardError(message) from error
    if not isinstance(document, dict):
        message = f"{path} must be a JSON object of test file paths to seconds."
        raise ShardError(message)
    totals: dict[str, float] = {}
    for key, value in document.items():
        if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
            message = f"{path}: the duration of {key} must be a non-negative number."
            raise ShardError(message)
        file = str(key).split("::", 1)[0]
        totals[file] = totals.get(file, 0.0) + float(value)
    return totals


def weights(files: tuple[str, ...], durations: dict[str, float]) -> dict[str, float]:
    """Give every file a duration, estimating the ones with none recorded.

    Args:
        files: The group's test files.
        durations: Recorded seconds by file.

    Returns:
        Seconds by file. A file with no record weighs the mean of the recorded files in the
        group, or one second when none are recorded.
    """
    known = [durations[file] for file in files if file in durations]
    fallback = sum(known) / len(known) if known else DEFAULT_SECONDS
    return {file: durations.get(file, fallback) for file in files}


def assign(files: tuple[str, ...], durations: dict[str, float], shards: int) -> list[list[str]]:
    """Split files into shards of about equal total duration.

    Longest processing time first: the heaviest remaining file goes to the lightest shard,
    ties broken by path and by shard index so every job computes the same split.

    Args:
        files: The group's test files.
        durations: Recorded seconds by file.
        shards: How many shards to fill; at least 1.

    Returns:
        One sorted list of files per shard, in shard order.
    """
    weighted = weights(files, durations)
    loads = [0.0] * shards
    buckets: list[list[str]] = [[] for _ in range(shards)]
    for file in sorted(files, key=lambda name: (-weighted[name], name)):
        lightest = min(range(shards), key=lambda index: (loads[index], index))
        buckets[lightest].append(file)
        loads[lightest] += weighted[file]
    return [sorted(bucket) for bucket in buckets]


def parse_counts(text: str) -> dict[str, int]:
    """Parse the `pytest-shards` input.

    Args:
        text: A JSON object of group names to shard counts, or blank for none.

    Returns:
        Shard counts by group.

    Raises:
        ShardError: When the text is not such an object, or a count is out of range.
    """
    if not text.strip():
        return {}
    try:
        document = json.loads(text)
    except json.JSONDecodeError as error:
        message = f"pytest-shards is not valid JSON: {error}"
        raise ShardError(message) from error
    if not isinstance(document, dict):
        message = 'pytest-shards must be a JSON object such as {"integrations": 3, "shared": 2}.'
        raise ShardError(message)
    counts: dict[str, int] = {}
    for name, value in document.items():
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_SHARDS:
            message = f"pytest-shards: the count for {name} must be a whole number from 1 to {MAX_SHARDS}."
            raise ShardError(message)
        counts[str(name)] = value
    return counts


def parse_domains(text: str) -> list[str]:
    """Parse the domains discover selected.

    Args:
        text: A JSON array of domain names.

    Returns:
        The names, in order.

    Raises:
        ShardError: When the text is not a JSON array.
    """
    try:
        document = json.loads(text)
    except json.JSONDecodeError as error:
        message = f"--domains is not valid JSON: {error}"
        raise ShardError(message) from error
    if not isinstance(document, list):
        message = "--domains must be a JSON array."
        raise ShardError(message)
    return [str(name) for name in document]


def entries_for(name: str, shards: int) -> list[ShardEntry]:
    """Build the matrix entries of one group.

    Args:
        name: The group name.
        shards: How many shards it runs as.

    Returns:
        One entry per shard. An unsharded group keeps its plain name as label and title,
        so its job name and artifacts are what they were before sharding existed.
    """
    if shards == 1:
        return [ShardEntry(domain=name, shard=1, shards=1, label=name, title=name)]
    return [
        ShardEntry(
            domain=name, shard=index, shards=shards, label=f"{name}-shard-{index}", title=f"{name} {index}/{shards}"
        )
        for index in range(1, shards + 1)
    ]


def plan(
    project: Path, counts: dict[str, int], domains: list[str], durations: dict[str, float], workers: int = 1
) -> tuple[list[ShardEntry], list[ShardEntry], list[str]]:
    """Plan the domain and shared pytest matrices.

    Args:
        project: The project directory.
        counts: Requested shard counts by group.
        domains: The domains discover selected, in order.
        durations: Recorded seconds by file.
        workers: The pytest-xdist workers each shard runs, which share a shard's files.

    Returns:
        The domain matrix entries, the shared matrix entries, and warnings to log: a group
        capped at its file count, a requested group that is not running, and a file that
        takes longer on its own than one worker's balanced share of a shard, so it sets that
        shard's floor however many shards the group gets.
    """
    layout = read_layout(project)
    warnings = [
        f"pytest-shards names {name}, which is not a group in this run, so it is ignored."
        for name in sorted(set(counts) - {*domains, SHARED})
    ]

    def shard_count(name: str) -> int:
        """Return the shard count a group actually gets.

        Args:
            name: The group name.

        Returns:
            The requested count, capped at the group's file count and at least 1.
        """
        requested = counts.get(name, 1)
        if requested == 1:
            return 1
        group = resolve_group(project, layout, name)
        actual = max(1, min(requested, len(group.files)))
        if actual < requested:
            warnings.append(
                f"{name} has {len(group.files)} test file(s), so it runs as {actual} shard(s), not {requested}."
            )
        weighted = weights(group.files, durations)
        share = sum(weighted.values()) / (actual * max(1, workers))
        heavy = [file for file in group.files if actual > 1 and weighted[file] > share]
        warnings.extend(
            f"{file} takes {math.ceil(weighted[file])}s on its own, more than the {math.ceil(share)}s each "
            f"worker of the {actual} {name} shards should take. Split the file so it stops setting the shard's floor."
            for file in heavy
        )
        return actual

    domain_entries = [entry for name in domains for entry in entries_for(name, shard_count(name))]
    shared_entries = entries_for(SHARED, shard_count(SHARED))
    return domain_entries, shared_entries, warnings


def select(project: Path, name: str, shard: int, shards: int, durations: dict[str, float]) -> list[str]:
    """Return the pytest path arguments of one shard.

    Args:
        project: The project directory.
        name: The group name.
        shard: The 1-based shard index.
        shards: How many shards the group has.
        durations: Recorded seconds by file.

    Returns:
        For shard 1, the group root with its ignore path and every file of the other shards
        passed to --ignore, so anything the walk missed still runs once. For any other shard,
        its files.

    Raises:
        ShardError: When the index is out of range or the shard has no files.
    """
    if not 1 <= shard <= shards:
        message = f"shard {shard} is outside 1..{shards}."
        raise ShardError(message)
    group = resolve_group(project, read_layout(project), name)
    buckets = assign(group.files, durations, shards)
    if shard > 1:
        if not buckets[shard - 1]:
            message = f"{name} shard {shard} of {shards} has no test files, so plan and select disagree."
            raise ShardError(message)
        return buckets[shard - 1]
    arguments = [group.root]
    if group.ignore:
        arguments.append(f"--ignore={group.ignore}")
    arguments.extend(f"--ignore={file}" for bucket in buckets[1:] for file in bucket)
    return arguments


def module_file(project: Path, classname: str) -> str | None:
    """Map a JUnit classname back to the test file it came from.

    Args:
        project: The directory pytest ran in.
        classname: A dotted classname such as `tests.domains.a.test_x.TestY`.

    Returns:
        The file's POSIX path relative to project, or None when no prefix of the classname
        names a file.
    """
    parts = classname.split(".")
    for end in range(len(parts), 0, -1):
        candidate = "/".join(parts[:end]) + ".py"
        if (project / candidate).is_file():
            return candidate
    return None


def record(project: Path, reports: list[Path]) -> dict[str, float]:
    """Sum the test durations of JUnit reports per file.

    Args:
        project: The directory pytest ran in.
        reports: JUnit XML files pytest wrote with --junitxml. Missing files are skipped.

    Returns:
        Seconds by test file, rounded to milliseconds.
    """
    totals: dict[str, float] = {}
    for report in reports:
        if not report.is_file():
            continue
        tree = ET.parse(report)  # noqa: S314 # nosemgrep: python.lang.security.use-defused-xml-parse.use-defused-xml-parse
        for case in tree.getroot().iter("testcase"):
            file = module_file(project, case.get("classname", ""))
            if file is None:
                continue
            totals[file] = totals.get(file, 0.0) + float(case.get("time", "0") or 0)
    return {file: round(seconds, 3) for file, seconds in sorted(totals.items())}


def merge(project: Path, base: dict[str, float], updates: list[dict[str, float]]) -> dict[str, float]:
    """Overlay fresh durations on the committed ones and drop deleted files.

    Args:
        project: The project directory the paths are relative to.
        base: The committed durations.
        updates: Durations recorded by this run's shards.

    Returns:
        Seconds by file for every file that still exists, sorted by path.
    """
    merged = dict(base)
    for update in updates:
        merged.update(update)
    return {file: round(seconds, 3) for file, seconds in sorted(merged.items()) if (project / file).is_file()}


def main(argv: list[str] | None = None) -> int:
    """Run the command line.

    Args:
        argv: Arguments after the program name; None reads sys.argv.

    Returns:
        The process exit status.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", type=Path, default=Path(), help="Directory holding pyproject.toml.")
    parser.add_argument(
        "--durations", type=Path, default=Path(".test_durations"), help="Durations file, relative to --project."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    plan_parser = commands.add_parser("plan", help="Print the domain-shards and shared-shards outputs.")
    plan_parser.add_argument("--shards", default="", help="The pytest-shards input.")
    plan_parser.add_argument("--domains", default="[]", help="JSON array of the domains discover selected.")
    plan_parser.add_argument("--workers", type=int, default=1, help="pytest-xdist workers per shard.")

    select_parser = commands.add_parser("select", help="Print one shard's shell-quoted pytest path arguments.")
    select_parser.add_argument("--group", required=True)
    select_parser.add_argument("--shard", type=int, required=True)
    select_parser.add_argument("--shards", type=int, required=True)

    record_parser = commands.add_parser("record", help="Write per-file durations from JUnit reports.")
    record_parser.add_argument("--output", type=Path, required=True)
    record_parser.add_argument("reports", type=Path, nargs="*")

    merge_parser = commands.add_parser("merge", help="Overlay recorded durations on the durations file.")
    merge_parser.add_argument("--output", type=Path, required=True)
    merge_parser.add_argument("updates", type=Path, nargs="*")

    arguments = parser.parse_args(argv)
    project: Path = arguments.project
    durations_path: Path = project / arguments.durations
    try:
        if arguments.command == "plan":
            domain_entries, shared_entries, warnings = plan(
                project,
                parse_counts(arguments.shards),
                parse_domains(arguments.domains),
                load_durations(durations_path),
                arguments.workers,
            )
            for warning in warnings:
                print(f"::warning::{warning}", file=sys.stderr)
            print(f"domain-shards={json.dumps(domain_entries)}")
            print(f"shared-shards={json.dumps(shared_entries)}")
        elif arguments.command == "select":
            selected = select(
                project, arguments.group, arguments.shard, arguments.shards, load_durations(durations_path)
            )
            print(" ".join(shlex.quote(argument) for argument in selected))
        elif arguments.command == "record":
            recorded = record(project, arguments.reports)
            arguments.output.write_text(json.dumps(recorded, indent=2) + "\n", encoding="utf-8")
        else:
            updates = [load_durations(path) for path in arguments.updates]
            merged = merge(project, load_durations(durations_path), updates)
            arguments.output.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    except ShardError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
