"""Select the unit and end to end tests a pull request can affect, and check that selection.

typescript-ci.yml and e2e-local.yml run this with affected-tests set to report. The full
suites still run and still gate; this only reports what a narrowed run would have selected
and whether it would have caught every failure the full run found.

`select` diffs the pull request's merge commit against its first parent. A change to a
lockfile, a package manifest, a Vite, Vitest, TypeScript or Playwright config, a shared test
setup file, an env file, a workflow or a caller's affected-run-all-paths selects every test.
Otherwise the unit tests are the files `vitest list --changed <base> --filesOnly` prints,
which follows the import graph from the changed files, and a deleted file inside the working
directory selects every unit test, because no import graph holds it any more. The end to
end tests are the caller's smoke set plus every test the e2e-test-map maps a changed path
to; a changed path the map does not name selects every end to end test. Any event other
than a pull request runs the full suites by policy and selects nothing. With --e2e-runner
pytest, as e2e-local.yml passes, a change to a Python project file, a uv or pip lockfile, a
pytest config or a conftest.py also selects every test.

`unit-command` and `playwright-command` add the blob and JSON reporters the comparison
reads to the single-job Vitest command and to every Playwright command. `names` names the
artifacts of one typescript-ci call. `report` reads the selection, the Vitest blob reports
and the Playwright JSON reports, writes the comparison to the job summary and a JSON file,
and never fails the job. `pytest-report` does the same for e2e-local.yml's end to end suite
from the JUnit XML pytest writes, pinning each failing test case to its test file.

Every subcommand writes its results as step outputs to GITHUB_OUTPUT, or prints them when it
is unset.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, TypedDict

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "test-shards"))

import test_shards

SuiteStatus = Literal["off", "policy", "unavailable", "all", "selected"]
SuiteName = Literal["unit", "e2e"]
Verdict = Literal["caught", "missed", "unknown", "no-failures", "not-run", "no-selection"]

SELECTION_VERSION = 1
REPORT_VERSION = 1
PULL_REQUEST_EVENTS = frozenset({"pull_request", "pull_request_target"})
GIT_TIMEOUT_SECONDS = 120
VITEST_TIMEOUT_SECONDS = 600
SUMMARY_LIMIT = 50
RUN_ALL_PATTERNS = (
    ".github/workflows/**",
    ".github/actions/**",
    "**/package.json",
    "**/package-lock.json",
    "**/npm-shrinkwrap.json",
    "**/pnpm-lock.yaml",
    "**/pnpm-workspace.yaml",
    "**/yarn.lock",
    "**/bun.lock",
    "**/bun.lockb",
    "**/.npmrc",
    "**/.nvmrc",
    "**/.node-version",
    "**/vite.config.*",
    "**/vitest.config.*",
    "**/vitest.workspace.*",
    "**/tsconfig*.json",
    "**/babel.config.*",
    "**/.babelrc*",
    "**/playwright.config.*",
    "**/setupTests.*",
    "**/setup-tests.*",
    "**/vitest.setup.*",
    "**/vitest-setup.*",
    "**/test-setup.*",
    "**/global-setup.*",
    "**/globalSetup.*",
    "**/global-teardown.*",
    "**/globalTeardown.*",
    "**/.env",
    "**/.env.*",
)
PYTEST_RUN_ALL_PATTERNS = (
    "**/pyproject.toml",
    "**/uv.lock",
    "**/poetry.lock",
    "**/requirements*.txt",
    "**/requirements*.in",
    "**/.python-version",
    "**/pytest.ini",
    "**/setup.cfg",
    "**/tox.ini",
    "**/conftest.py",
)
VERDICT_TEXT: dict[Verdict, str] = {
    "caught": "caught every failure",
    "missed": "MISSED a failure",
    "unknown": "cannot tell",
    "no-failures": "no failures to catch",
    "not-run": "full suite did not run",
    "no-selection": "no selection",
}


class SelectionError(ValueError):
    """An input, the git history or Vitest could not produce a selection."""


class SuiteDocument(TypedDict):
    """The selection for one suite."""

    status: SuiteStatus
    reason: str
    tests: list[str]


class SelectionDocument(TypedDict):
    """The selection file `select` writes and `report` reads."""

    version: int
    event: str
    base: str
    working_directory: str
    changed: list[str]
    unit: SuiteDocument
    e2e: SuiteDocument


class SuiteReport(TypedDict):
    """The comparison for one suite."""

    verdict: Verdict
    status: SuiteStatus
    reason: str
    full_result: str
    selected: int
    total: int
    failing: list[str]
    missed: list[str]
    unattributed: int
    reports: int


class ReportDocument(TypedDict):
    """The comparison file `report` writes."""

    version: int
    base: str
    changed: int
    unit: SuiteReport
    e2e: SuiteReport


@dataclass(frozen=True)
class Change:
    """One file a pull request changes.

    Attributes:
        status: The git status letter: A, M, D or T.
        path: The path from the repository root.
    """

    status: str
    path: str


@dataclass(frozen=True)
class Outcome:
    """What a full run's reports show.

    Attributes:
        files: Every test file the reports list, relative to the working directory.
        failing: The test files that failed.
        unattributed: Errors the reports hold that belong to no test file.
        reports: How many report files were read.
    """

    files: frozenset[str]
    failing: frozenset[str]
    unattributed: int
    reports: int


@dataclass(frozen=True)
class Judgement:
    """Whether a selection would have caught a full run's failures.

    Attributes:
        verdict: The verdict.
        selected: How many test files the selection would have run.
        total: How many test files the full run ran.
        missed: The failing files the selection would not have run.
    """

    verdict: Verdict
    selected: int
    total: int
    missed: tuple[str, ...]


def normalize_directory(working_directory: str) -> str:
    """Turn the working-directory input into a path prefix from the repository root.

    Args:
        working_directory: The caller's working-directory input.

    Returns:
        The directory without leading ./ or a trailing slash; empty for the repository root.
    """
    value = re.sub(r"^(\./)+", "", working_directory.strip()).strip("/")
    return "" if value == "." else value


def inside(path: str, directory: str) -> bool:
    """Tell whether a repository path is inside a directory.

    Args:
        path: The path from the repository root.
        directory: A normalized directory; empty is the repository root.

    Returns:
        True when the path is the directory or below it.
    """
    return not directory or path == directory or path.startswith(f"{directory}/")


def glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile a path glob.

    `**/` matches any number of leading directories, a trailing `/**` anything below, any
    other `**` any characters, `*` any characters but a slash and `?` one such character.
    The pattern must match the whole path.

    Args:
        pattern: The glob.

    Returns:
        The compiled regular expression.
    """
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("/**", index) and index + 3 == len(pattern):
            parts.append("(?:/.*)?")
            index += 3
        elif pattern.startswith("**", index):
            parts.append(".*")
            index += 2
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(parts))


def first_match(path: str, patterns: tuple[str, ...]) -> str | None:
    """Find the first glob a path matches.

    Args:
        path: The path.
        patterns: The globs, in order.

    Returns:
        The first matching glob, or None.
    """
    return next((pattern for pattern in patterns if glob_regex(pattern).fullmatch(path)), None)


def parse_patterns(raw: str) -> tuple[str, ...]:
    """Read a newline-separated list of globs or paths.

    Args:
        raw: The input; blank lines and lines starting with # are skipped.

    Returns:
        The entries, in order, with leading ./ removed.
    """
    entries = (re.sub(r"^(\./)+", "", line.strip()) for line in raw.splitlines())
    return tuple(entry for entry in entries if entry and not entry.startswith("#"))


def parse_map(raw: str) -> dict[str, tuple[str, ...]]:
    """Read the e2e-test-map input.

    Args:
        raw: A JSON object from changed-path globs to a test path or a list of them; an
            empty list marks paths that affect no end to end test.

    Returns:
        The map, with every value a tuple.

    Raises:
        SelectionError: When the input is not such an object.
    """
    if not raw.strip():
        return {}
    try:
        value: object = json.loads(raw)
    except json.JSONDecodeError as error:
        message = f"e2e-test-map is not valid JSON: {error}."
        raise SelectionError(message) from error
    if not isinstance(value, dict):
        message = "e2e-test-map must be a JSON object from changed-path globs to test paths."
        raise SelectionError(message)
    mapping: dict[str, tuple[str, ...]] = {}
    for key, tests in value.items():
        entries: list[object] = [tests] if isinstance(tests, str) else tests if isinstance(tests, list) else [None]
        if not all(isinstance(entry, str) and entry for entry in entries):
            message = f"e2e-test-map entry {key!r} must map to a test path or a list of test paths."
            raise SelectionError(message)
        mapping[str(key)] = tuple(re.sub(r"^(\./)+", "", str(entry)) for entry in entries)
    return mapping


def parse_name_status(output: str) -> list[Change]:
    """Read `git diff --name-status -z --no-renames` output.

    Args:
        output: The NUL-separated status letters and paths.

    Returns:
        The changes, in git's order.

    Raises:
        SelectionError: When the output does not pair a status with each path.
    """
    fields = [field for field in output.split("\0") if field]
    if len(fields) % 2:
        message = "git diff --name-status printed a status without a path."
        raise SelectionError(message)
    return [Change(status=fields[index][0], path=fields[index + 1]) for index in range(0, len(fields), 2)]


def git(arguments: list[str], cwd: Path) -> str:
    """Run git and return its standard output.

    Args:
        arguments: The git arguments.
        cwd: The directory to run in.

    Returns:
        The output.

    Raises:
        SelectionError: When git fails.
    """
    try:
        result = subprocess.run(
            ["git", *arguments], cwd=cwd, capture_output=True, text=True, check=True, timeout=GIT_TIMEOUT_SECONDS
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as error:
        detail = (
            error.stderr.strip() if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
        )
        message = f"git {' '.join(arguments)} failed: {detail}"
        raise SelectionError(message) from error
    return result.stdout


def resolve_base(explicit: str, cwd: Path) -> str:
    """Find the commit the pull request's changes are measured from.

    Args:
        explicit: The affected-tests-base input; empty uses the merge commit's first parent.
        cwd: A directory inside the checkout.

    Returns:
        The base commit SHA.

    Raises:
        SelectionError: When the base is not in the checkout, or HEAD is not a merge commit.
    """
    if explicit.strip():
        return git(["rev-parse", "--verify", f"{explicit.strip()}^{{commit}}"], cwd).strip()
    parents = git(["rev-list", "--parents", "-n", "1", "HEAD"], cwd).split()
    if len(parents) != 3:
        message = (
            "HEAD is not a pull request merge commit with two parents in the checkout, so there is "
            "no base to diff against. Check out the merge ref with fetch-depth 2, or set affected-tests-base."
        )
        raise SelectionError(message)
    return parents[1]


def changed_files(base: str, cwd: Path) -> list[Change]:
    """List the files changed between a base and HEAD.

    Args:
        base: The base commit.
        cwd: A directory inside the checkout.

    Returns:
        The changes; a rename is a deletion and an addition.
    """
    top = Path(git(["rev-parse", "--show-toplevel"], cwd).strip())
    return parse_name_status(git(["diff", "--name-status", "-z", "--no-renames", base, "HEAD"], top))


def run_all_reason(changes: list[Change], run_all: tuple[str, ...]) -> str | None:
    """Explain why a change selects every test, if one does.

    Args:
        changes: The changed files.
        run_all: The built-in and caller globs that select every test.

    Returns:
        The reason, or None when no change matches.
    """
    for change in changes:
        pattern = first_match(change.path, run_all)
        if pattern is not None:
            return f"`{change.path}` changed, which matches `{pattern}`"
    return None


def select_e2e(
    changes: list[Change],
    run_all: tuple[str, ...],
    mapping: dict[str, tuple[str, ...]],
    smoke: tuple[str, ...],
) -> SuiteDocument:
    """Select the end to end tests a set of changes can affect.

    Args:
        changes: The changed files.
        run_all: The globs that select every test.
        mapping: The e2e-test-map input.
        smoke: The e2e-smoke-tests input, which always runs.

    Returns:
        Every test when a change is a run-all path or matches no map entry, else the smoke
        set and every mapped test.
    """
    reason = run_all_reason(changes, run_all)
    if reason is not None:
        return {"status": "all", "reason": reason, "tests": []}
    selected: dict[str, None] = dict.fromkeys(smoke)
    for change in changes:
        keys = [key for key in mapping if glob_regex(key).fullmatch(change.path)]
        if not keys:
            return {"status": "all", "reason": f"`{change.path}` changed and e2e-test-map does not map it", "tests": []}
        for key in keys:
            selected.update(dict.fromkeys(mapping[key]))
    return {"status": "selected", "reason": f"{len(changes)} changed file(s) mapped", "tests": list(selected)}


def vitest_list(base: str, cwd: Path, workspace: Path, output: Path) -> list[str]:
    """Ask Vitest which test files the changes since a base can affect.

    Args:
        base: The base commit.
        cwd: The working directory, where Vitest finds its config.
        workspace: The repository root, the last directory searched for node_modules.
        output: Where Vitest writes its JSON file list.

    Returns:
        The test files, relative to the working directory, sorted.

    Raises:
        SelectionError: When Vitest is not installed, fails, or writes no file list.
    """
    try:
        vitest = test_shards.find_binary("vitest", cwd, workspace)
    except test_shards.ShardError as error:
        message = f"No node_modules/.bin/vitest between {cwd} and {workspace}, so vitest list cannot select tests."
        raise SelectionError(message) from error
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [str(vitest), "list", "--changed", base, "--filesOnly", f"--json={output}"]
    try:
        result = subprocess.run(
            command, cwd=cwd, capture_output=True, text=True, check=False, timeout=VITEST_TIMEOUT_SECONDS
        )
    except (subprocess.TimeoutExpired, OSError) as error:
        message = f"vitest list failed: {error}"
        raise SelectionError(message) from error
    if result.returncode != 0 or not output.is_file():
        tail = (result.stderr or result.stdout).strip().splitlines()[-5:]
        message = f"vitest list exited {result.returncode}: {' '.join(tail)}"
        raise SelectionError(message)
    try:
        entries: object = json.loads(output.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as error:
        message = f"vitest list wrote an unreadable file list: {error}"
        raise SelectionError(message) from error
    if not isinstance(entries, list):
        message = "vitest list wrote a file list that is not a JSON array."
        raise SelectionError(message)
    files = {
        relative(str(entry["file"]), cwd)
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("file"), str)
    }
    return sorted(files)


def relative(path: str, root: Path) -> str:
    """Express a path relative to a root, as a POSIX path.

    Args:
        path: An absolute path, or one relative to the root.
        root: The working directory on the runner.

    Returns:
        The relative path; one outside the root starts with ../.
    """
    return Path(os.path.relpath(Path(root, path), root)).as_posix()


def select_unit(
    changes: list[Change],
    directory: str,
    run_all: tuple[str, ...],
    list_tests: list[str] | SelectionError,
) -> SuiteDocument:
    """Select the unit tests a set of changes can affect.

    Args:
        changes: The changed files.
        directory: The normalized working directory.
        run_all: The globs that select every test.
        list_tests: What `vitest list --changed` printed, or why it could not run.

    Returns:
        Every test when a change is a run-all path or a deletion inside the working
        directory, else the files Vitest listed.
    """
    reason = run_all_reason(changes, run_all)
    if reason is None:
        deleted = next(
            (change.path for change in changes if change.status == "D" and inside(change.path, directory)), None
        )
        if deleted is not None:
            reason = f"`{deleted}` was deleted or renamed, which no import graph holds"
    if reason is not None:
        return {"status": "all", "reason": reason, "tests": []}
    if isinstance(list_tests, SelectionError):
        return {"status": "unavailable", "reason": str(list_tests), "tests": []}
    return {"status": "selected", "reason": "Vitest's import graph from the changed files", "tests": list_tests}


def build_selection(arguments: argparse.Namespace, cwd: Path, workspace: Path) -> SelectionDocument:
    """Build the selection document for one typescript-ci call.

    Args:
        arguments: The parsed select command line.
        cwd: The working directory.
        workspace: The repository root.

    Returns:
        The selection; every failure becomes an unavailable suite with its reason.
    """
    directory = normalize_directory(arguments.working_directory)
    unit_on = arguments.unit == "true"
    smoke = parse_patterns(arguments.e2e_smoke)
    e2e_on = bool(arguments.e2e_map.strip()) or bool(smoke)
    off: SuiteDocument = {"status": "off", "reason": "not configured", "tests": []}
    document: SelectionDocument = {
        "version": SELECTION_VERSION,
        "event": arguments.event_name,
        "base": "",
        "working_directory": directory,
        "changed": [],
        "unit": off if not unit_on else {"status": "unavailable", "reason": "", "tests": []},
        "e2e": off if not e2e_on else {"status": "unavailable", "reason": "", "tests": []},
    }
    if arguments.event_name not in PULL_REQUEST_EVENTS:
        policy: SuiteDocument = {
            "status": "policy",
            "reason": f"a {arguments.event_name} event runs the full suites",
            "tests": [],
        }
        document["unit"] = policy if unit_on else off
        document["e2e"] = policy if e2e_on else off
        return document
    runner_patterns = PYTEST_RUN_ALL_PATTERNS if arguments.e2e_runner == "pytest" else ()
    run_all = (*RUN_ALL_PATTERNS, *runner_patterns, *parse_patterns(arguments.run_all_paths))
    try:
        base = resolve_base(arguments.base, cwd)
        changes = changed_files(base, cwd)
    except SelectionError as error:
        for suite in ("unit", "e2e"):
            if document[suite]["status"] != "off":
                document[suite] = {"status": "unavailable", "reason": str(error), "tests": []}
        return document
    document["base"] = base
    document["changed"] = [change.path for change in changes]
    if e2e_on:
        try:
            document["e2e"] = select_e2e(changes, run_all, parse_map(arguments.e2e_map), smoke)
        except SelectionError as error:
            document["e2e"] = {"status": "unavailable", "reason": str(error), "tests": []}
    if unit_on:
        listed = unit_listing(changes, run_all, base, (cwd, workspace), arguments.vitest_output)
        document["unit"] = select_unit(changes, directory, run_all, listed)
    return document


def unit_listing(
    changes: list[Change], run_all: tuple[str, ...], base: str, directories: tuple[Path, Path], output: Path | None
) -> list[str] | SelectionError:
    """Ask Vitest for the unit tests unless a run-all path already selects them all.

    Args:
        changes: The changed files.
        run_all: The globs that select every test.
        base: The base commit.
        directories: The working directory and the repository root.
        output: Where Vitest writes its file list, or None when the caller gave no place.

    Returns:
        The listed test files, empty when a run-all path changed, or why Vitest could not list.
    """
    if run_all_reason(changes, run_all) is not None:
        return []
    if output is None:
        return SelectionError("select needs --vitest-output to ask Vitest for the unit tests.")
    try:
        return vitest_list(base, directories[0], directories[1], output)
    except SelectionError as error:
        return error


def unit_command(test_command: str, blob_dir: str, working_directory: str) -> tuple[str, str]:
    """Add the blob reporter to a single-job Vitest command.

    The Vitest command-line reporters replace the config's, so the default reporter is
    named too, to keep the log.

    Args:
        test_command: The caller's test-command input.
        blob_dir: The directory the blob report goes to.
        working_directory: The caller's working-directory input.

    Returns:
        The command and the artifact the blob report uploads as.

    Raises:
        SelectionError: When the command is empty or not valid shell.
    """
    try:
        forwarded = test_shards.forwards_arguments(test_command)
    except test_shards.ShardError as error:
        raise SelectionError(str(error)) from error
    flags = ["--reporter=default", "--reporter=blob", f"--outputFile.blob={blob_dir.rstrip('/')}/blob-1-1.json"]
    return f"{forwarded} {shlex.join(flags)}", f"{test_shards.artifact_prefix(working_directory)}-shard-1"


def playwright_command(command: str, *, sharded: bool) -> str:
    """Add the JSON reporter to a Playwright command.

    Playwright keeps the last --reporter flag, so this appends one that repeats what the
    job already reports, blob for a shard and the HTML report otherwise, and adds json,
    which writes to PLAYWRIGHT_JSON_OUTPUT_FILE.

    Args:
        command: The Playwright command the job runs.
        sharded: Whether the job is one shard of several.

    Returns:
        The command with the reporter flag appended.

    Raises:
        SelectionError: When the command is empty or not valid shell.
    """
    try:
        forwarded = command.strip() if sharded else test_shards.forwards_arguments(command, "playwright")
    except test_shards.ShardError as error:
        raise SelectionError(str(error)) from error
    if not forwarded:
        message = "playwright-command is empty."
        raise SelectionError(message)
    return f"{forwarded} --reporter={'list,blob,json' if sharded else 'list,html,json'}"


def artifact_suffix(working_directory: str) -> str:
    """Name a typescript-ci call's artifacts after its working directory.

    Args:
        working_directory: The caller's working-directory input.

    Returns:
        The same suffix the shard artifacts use, with its leading dash, or empty.
    """
    return test_shards.artifact_prefix(working_directory).removeprefix("vitest-blob")


def artifact_names(working_directory: str) -> dict[str, str]:
    """Name every artifact the affected test report reads or writes.

    Args:
        working_directory: The caller's working-directory input.

    Returns:
        The names and download patterns by step output name.
    """
    suffix = artifact_suffix(working_directory)
    return {
        "selection-artifact": f"affected-tests-selection{suffix}",
        "vitest-pattern": f"{test_shards.artifact_prefix(working_directory)}-shard-*",
        "playwright-prefix": f"affected-playwright{suffix}-shard-",
        "playwright-pattern": f"affected-playwright{suffix}-shard-*",
        "report-artifact": f"affected-tests-report{suffix}",
        "e2e-local-report-artifact": f"affected-e2e-local-report{suffix}",
    }


def blob_outcome(blobs: dict[str, bytes], root: Path) -> Outcome:
    """Read the test files and failures out of Vitest blob reports.

    Args:
        blobs: Every blob report by file name.
        root: The working directory the tests ran in.

    Returns:
        The outcome; an unreadable blob counts as an unattributed error.
    """
    files: set[str] = set()
    failing: set[str] = set()
    unattributed = 0
    for name in sorted(blobs):
        try:
            found, failed, errors = blob_files(blobs[name], root)
        except (ValueError, UnicodeDecodeError, OSError, KeyError, TypeError):
            unattributed += 1
            continue
        files |= found
        failing |= failed
        unattributed += errors
    return Outcome(files=frozenset(files), failing=frozenset(failing), unattributed=unattributed, reports=len(blobs))


def flatted_value(table: list[object], value: object) -> object:
    """Resolve a flatted value that is either a reference or already the value.

    Args:
        table: The parsed flatted array.
        value: An object field from it.

    Returns:
        The entry a numeric string points at, or the value itself.
    """
    if isinstance(value, str) and value.isdigit() and int(value) < len(table):
        return table[int(value)]
    return value


def blob_files(content: bytes, root: Path) -> tuple[set[str], set[str], int]:
    """Read one Vitest blob report.

    Args:
        content: The blob, gzipped or not.
        root: The working directory the tests ran in.

    Returns:
        Every test file, the failed ones, and the count of unhandled errors.

    Raises:
        ValueError: When the content is not a Vitest blob report.
        TypeError: When its file or error lists are not lists.
    """
    data = gzip.decompress(content) if content.startswith(test_shards.GZIP_MAGIC) else content
    table: object = json.loads(data.decode("utf-8"))
    if not isinstance(table, list) or not table or not isinstance(table[0], list) or len(table[0]) <= 2:
        message = "not a Vitest blob report"
        raise ValueError(message)
    entries: list[object] = list(table)
    head: list[object] = list(table[0])
    tasks = test_shards.table_entry(entries, head[1])
    errors = test_shards.table_entry(entries, head[2])
    if not isinstance(tasks, list) or not isinstance(errors, list):
        message = "the blob report's file or error list is not a list"
        raise TypeError(message)
    files: set[str] = set()
    failing: set[str] = set()
    for reference in tasks:
        task = test_shards.table_entry(entries, reference)
        if not isinstance(task, dict):
            continue
        filepath = test_shards.table_entry(entries, task.get("filepath"))
        if not isinstance(filepath, str):
            continue
        path = relative(filepath, root)
        files.add(path)
        result = flatted_value(entries, task.get("result"))
        state = flatted_value(entries, result.get("state")) if isinstance(result, dict) else None
        if state == "fail":
            failing.add(path)
    return files, failing, len(errors)


def playwright_outcome(reports: dict[str, bytes], root: Path) -> Outcome:
    """Read the spec files and failures out of Playwright JSON reports.

    A test whose final status is unexpected failed; a flaky test passed on retry and the
    run passed with it.

    Args:
        reports: Every JSON report by file name.
        root: The working directory the tests ran in.

    Returns:
        The outcome; an unreadable report and each global error count as unattributed.
    """
    files: set[str] = set()
    failing: set[str] = set()
    unattributed = 0
    for name in sorted(reports):
        try:
            document: object = json.loads(reports[name].decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            unattributed += 1
            continue
        if not isinstance(document, dict):
            unattributed += 1
            continue
        config = document.get("config")
        test_root = Path(str(config.get("rootDir", root))) if isinstance(config, dict) else root
        errors = document.get("errors")
        unattributed += len(errors) if isinstance(errors, list) else 0
        suites = document.get("suites")
        stack: list[tuple[object, str]] = [(suite, "") for suite in suites] if isinstance(suites, list) else []
        while stack:
            suite, inherited = stack.pop()
            if not isinstance(suite, dict):
                continue
            file = str(suite.get("file") or inherited)
            children = suite.get("suites")
            if isinstance(children, list):
                stack.extend((child, file) for child in children)
            specs = suite.get("specs")
            for spec in specs if isinstance(specs, list) else []:
                if not isinstance(spec, dict):
                    continue
                path = relative(str(test_root / str(spec.get("file") or file)), root)
                files.add(path)
                tests = spec.get("tests")
                if any(
                    isinstance(test, dict) and test.get("status") == "unexpected"
                    for test in tests
                    if isinstance(tests, list)
                ):
                    failing.add(path)
    return Outcome(files=frozenset(files), failing=frozenset(failing), unattributed=unattributed, reports=len(reports))


def python_modules(root: Path, e2e_directory: str) -> dict[tuple[str, ...], str]:
    """List the Python files pytest can collect under the e2e directory.

    Args:
        root: The working directory pytest ran in.
        e2e_directory: The e2e-directory input, a directory or one file, relative to root.

    Returns:
        Each file's module path, its parts without the .py suffix, mapped to the file
        relative to root.
    """
    base = root / e2e_directory
    if base.is_file():
        paths = [base]
    elif base.is_dir():
        paths = sorted(path for path in base.rglob("*.py") if path.is_file())
    else:
        paths = []
    modules: dict[tuple[str, ...], str] = {}
    for path in paths:
        file = relative(str(path), root)
        modules[PurePosixPath(file).with_suffix("").parts] = file
    return modules


def module_match(address: tuple[str, ...], module: tuple[str, ...]) -> int:
    """Measure how well a JUnit test address names a module.

    pytest writes the module path relative to its rootdir. When that rootdir is above the
    working directory the whole module path appears in the address; when it is below, the
    address starts with a tail of it.

    Args:
        address: The dotted test address, split into parts.
        module: A module path, split into parts.

    Returns:
        How many module parts the address names, or 0 when it names none.
    """
    size = len(module)
    if any(address[index : index + size] == module for index in range(len(address) - size + 1)):
        return size
    return next((count for count in range(size - 1, 0, -1) if address[:count] == module[-count:]), 0)


def testcase_file(case: ET.Element, modules: dict[tuple[str, ...], str]) -> str | None:
    """Pin a JUnit test case to the test file that holds it.

    Args:
        case: The testcase element.
        modules: The collectable files by module path.

    Returns:
        The file relative to the working directory, or None when no single file matches.
    """
    file = case.get("file", "")
    if file:
        address = PurePosixPath(file).with_suffix("").parts
    else:
        dotted = case.get("classname", "") or case.get("name", "")
        address = tuple(part for part in dotted.split(".") if part)
    scores = {path: module_match(address, module) for module, path in modules.items()}
    best = max(scores.values(), default=0)
    winners = [path for path, score in scores.items() if score == best]
    return winners[0] if best and len(winners) == 1 else None


def junit_outcome(reports: dict[str, bytes], root: Path, e2e_directory: str) -> Outcome:
    """Read the test files and failures out of pytest JUnit XML reports.

    A test case with a failure or error element failed. pytest's default xunit2 family
    names a case only by its dotted class name, so each case is matched against the Python
    files under the e2e directory.

    Args:
        reports: Every JUnit report by file name.
        root: The working directory pytest ran in.
        e2e_directory: The e2e-directory input.

    Returns:
        The outcome; an unreadable report and each failing case no single file matches count
        as unattributed.
    """
    modules = python_modules(root, e2e_directory)
    files: set[str] = set()
    failing: set[str] = set()
    unattributed = 0
    for name in sorted(reports):
        try:
            document = ET.fromstring(reports[name])
        except ET.ParseError:
            unattributed += 1
            continue
        for case in document.iter("testcase"):
            failed = any(child.tag in {"failure", "error"} for child in case)
            path = testcase_file(case, modules)
            if path is None:
                unattributed += int(failed)
                continue
            files.add(path)
            if failed:
                failing.add(path)
    return Outcome(files=frozenset(files), failing=frozenset(failing), unattributed=unattributed, reports=len(reports))


def covered(path: str, suite: SuiteDocument, *, globs: bool) -> bool:
    """Tell whether a selection would have run a test file.

    Args:
        path: The test file, relative to the working directory.
        suite: The selection.
        globs: Whether the selection's entries are globs, as end to end tests are.

    Returns:
        True when the selection runs every test or names this file.
    """
    if suite["status"] == "all":
        return True
    if globs:
        return first_match(path, tuple(suite["tests"])) is not None
    return path in suite["tests"]


def judge(suite: SuiteDocument, outcome: Outcome, full_result: str, *, globs: bool) -> Judgement:
    """Decide whether a selection would have caught a full run's failures.

    Args:
        suite: The selection.
        outcome: What the full run's reports show.
        full_result: The full run's job or step result: success, failure, cancelled or skipped.
        globs: Whether the selection's entries are globs.

    Returns:
        The judgement.
    """
    total = len(outcome.files)
    if suite["status"] == "all":
        selected = total
    elif outcome.files:
        selected = sum(1 for path in outcome.files if covered(path, suite, globs=globs))
    else:
        selected = len(suite["tests"])
    missed = tuple(sorted(path for path in outcome.failing if not covered(path, suite, globs=globs)))
    return Judgement(
        verdict=verdict_for(suite, outcome, full_result, missed), selected=selected, total=total, missed=missed
    )


def verdict_for(suite: SuiteDocument, outcome: Outcome, full_result: str, missed: tuple[str, ...]) -> Verdict:
    """Pick the verdict for a selection against a full run.

    A selection of every test catches whatever the full run caught. A narrower one is
    trusted only when every failure the run had is pinned to a test file it selects.

    Args:
        suite: The selection.
        outcome: What the full run's reports show.
        full_result: The full run's result.
        missed: The failing files the selection would not have run.

    Returns:
        The verdict.
    """
    failed = bool(outcome.failing) or full_result == "failure" or outcome.unattributed > 0
    checks: tuple[tuple[bool, Verdict], ...] = (
        (full_result in {"", "skipped"}, "not-run"),
        (suite["status"] not in {"all", "selected"}, "no-selection"),
        (bool(missed), "missed"),
        (outcome.reports == 0 or full_result not in {"success", "failure"}, "unknown"),
        (not failed, "no-failures"),
        (suite["status"] == "all", "caught"),
        (bool(outcome.unattributed) or not outcome.failing, "unknown"),
    )
    return next((verdict for condition, verdict in checks if condition), "caught")


def suite_report(suite: SuiteDocument, outcome: Outcome, full_result: str, *, globs: bool) -> SuiteReport:
    """Build the report entry for one suite.

    Args:
        suite: The selection.
        outcome: What the full run's reports show.
        full_result: The full run's result.
        globs: Whether the selection's entries are globs.

    Returns:
        The entry.
    """
    judgement = judge(suite, outcome, full_result, globs=globs)
    return {
        "verdict": judgement.verdict,
        "status": suite["status"],
        "reason": suite["reason"],
        "full_result": full_result or "skipped",
        "selected": judgement.selected,
        "total": judgement.total,
        "failing": sorted(outcome.failing),
        "missed": list(judgement.missed),
        "unattributed": outcome.unattributed,
        "reports": outcome.reports,
    }


def read_selection(path: Path) -> SelectionDocument | None:
    """Read the selection file `select` wrote.

    Args:
        path: The file.

    Returns:
        The document, or None when it is missing or is not a selection.
    """
    try:
        document: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict) or document.get("version") != SELECTION_VERSION:
        return None
    unit = suite_document(document.get("unit"))
    e2e = suite_document(document.get("e2e"))
    changed = document.get("changed")
    if unit is None or e2e is None or not isinstance(changed, list):
        return None
    return {
        "version": SELECTION_VERSION,
        "event": str(document.get("event", "")),
        "base": str(document.get("base", "")),
        "working_directory": str(document.get("working_directory", "")),
        "changed": [str(path) for path in changed],
        "unit": unit,
        "e2e": e2e,
    }


def suite_document(value: object) -> SuiteDocument | None:
    """Validate one suite of a selection file.

    Args:
        value: The parsed entry.

    Returns:
        The suite, or None when it is malformed.
    """
    statuses: tuple[SuiteStatus, ...] = ("off", "policy", "unavailable", "all", "selected")
    if not isinstance(value, dict):
        return None
    status = next((known for known in statuses if known == value.get("status")), None)
    tests = value.get("tests")
    if status is None or not isinstance(tests, list):
        return None
    return {"status": status, "reason": str(value.get("reason", "")), "tests": [str(test) for test in tests]}


def read_reports(directory: Path, suffix: str) -> dict[str, bytes]:
    """Read every report file in a download directory.

    Args:
        directory: Where the artifacts were downloaded.
        suffix: The file name suffix, .json.

    Returns:
        The contents by file name.
    """
    if not directory.is_dir():
        return {}
    return {path.name: path.read_bytes() for path in sorted(directory.rglob(f"*{suffix}")) if path.is_file()}


def summary_lines(
    selection: SelectionDocument | None,
    unit: SuiteReport,
    e2e: SuiteReport,
    suites: tuple[SuiteName, ...] = ("unit", "e2e"),
    heading: str = "Affected test selection",
) -> list[str]:
    """Describe the comparison for the job summary.

    Args:
        selection: The selection, or None when the selection step left none.
        unit: The unit test comparison.
        e2e: The end to end comparison.
        suites: The suites the table shows, in order.
        heading: The summary heading, before "(report-only)".

    Returns:
        The Markdown lines.
    """
    lines = [f"### {heading} (report-only)", ""]
    if selection is None:
        lines.append("The selection step left no selection file, so there is nothing to compare. Its log says why.")
        return lines
    base = f"`{selection['base'][:12]}`" if selection["base"] else "none"
    lines.extend(
        [
            (
                f"Event `{selection['event']}`, base {base}, {len(selection['changed'])} changed file(s). "
                "The full suites ran and gated this run; the selection gated nothing."
            ),
            "",
            "| Suite | Selection | Would run | Full run | Verdict |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    rows: dict[SuiteName, tuple[str, str, SuiteReport]] = {
        "unit": ("Unit tests", "unit", unit),
        "e2e": ("Local end to end tests", "end to end", e2e),
    }
    for title, _, entry in (rows[name] for name in suites):
        would = f"{entry['selected']} of {entry['total']}" if entry["total"] else f"{entry['selected']} listed"
        selection_text = f"{entry['status']}: {entry['reason']}".replace("|", "\\|")
        lines.append(
            f"| {title} | {selection_text} | {would} | {entry['full_result']} | {VERDICT_TEXT[entry['verdict']]} |"
        )
    for name in suites:
        _, title, entry = rows[name]
        suite = selection[name]
        if entry["missed"]:
            lines.extend(["", f"Failing {title} test files the selection would have skipped:", ""])
            lines.extend(f"- `{path}`" for path in entry["missed"][:SUMMARY_LIMIT])
        if suite["status"] == "selected" and suite["tests"]:
            heading = f"{title.capitalize()} tests the selection would run ({len(suite['tests'])})"
            lines.extend(["", f"<details><summary>{heading}</summary>", ""])
            lines.extend(f"- `{test}`" for test in suite["tests"][:SUMMARY_LIMIT])
            if len(suite["tests"]) > SUMMARY_LIMIT:
                lines.append(f"- and {len(suite['tests']) - SUMMARY_LIMIT} more")
            lines.extend(["", "</details>"])
    return lines


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    select = commands.add_parser("select", help="Select the affected tests and write the selection file.")
    select.add_argument("--event-name", required=True)
    select.add_argument("--base", default="")
    select.add_argument("--working-directory", required=True)
    select.add_argument(
        "--unit", choices=("true", "false"), default="false", help="Select unit tests with vitest list."
    )
    select.add_argument("--run-all-paths", default="")
    select.add_argument("--e2e-map", default="")
    select.add_argument("--e2e-smoke", default="")
    select.add_argument(
        "--e2e-runner",
        choices=("playwright", "pytest"),
        default="playwright",
        help="pytest adds the Python project, lockfile and pytest config paths to the run-all globs.",
    )
    select.add_argument("--workspace", type=Path, default=Path())
    select.add_argument("--vitest-output", type=Path, default=None)
    select.add_argument("--output", type=Path, required=True)
    unit = commands.add_parser("unit-command", help="Add the blob reporter to the single-job Vitest command.")
    unit.add_argument("--test-command", required=True)
    unit.add_argument("--blob-dir", required=True)
    unit.add_argument("--working-directory", required=True)
    playwright = commands.add_parser("playwright-command", help="Add the JSON reporter to a Playwright command.")
    playwright.add_argument("--command", dest="playwright_command", required=True)
    playwright.add_argument("--shard", required=True)
    playwright.add_argument("--count", required=True)
    playwright.add_argument("--json-dir", required=True)
    playwright.add_argument("--working-directory", required=True)
    names = commands.add_parser("names", help="Name the artifacts of one typescript-ci call.")
    names.add_argument("--working-directory", required=True)
    report = commands.add_parser("report", help="Compare the selection with the full run.")
    report.add_argument("--selection", type=Path, required=True)
    report.add_argument("--vitest-blobs", type=Path, required=True)
    report.add_argument("--playwright-reports", type=Path, required=True)
    report.add_argument("--unit-result", default="")
    report.add_argument("--e2e-result", default="")
    report.add_argument("--root", type=Path, required=True)
    report.add_argument("--output", type=Path, required=True)
    pytest_report = commands.add_parser(
        "pytest-report", help="Compare the end to end selection with a pytest JUnit XML report."
    )
    pytest_report.add_argument("--selection", type=Path, required=True)
    pytest_report.add_argument("--junit", type=Path, required=True)
    pytest_report.add_argument("--e2e-directory", required=True)
    pytest_report.add_argument("--e2e-result", default="")
    pytest_report.add_argument("--root", type=Path, required=True)
    pytest_report.add_argument("--output", type=Path, required=True)
    return parser.parse_args(argv)


def run_select(arguments: argparse.Namespace) -> dict[str, str]:
    """Write the selection file and report it.

    Args:
        arguments: The parsed select command line.

    Returns:
        The unit and e2e statuses as step outputs.
    """
    document = build_selection(arguments, Path.cwd(), arguments.workspace)
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    arguments.output.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    for suite in ("unit", "e2e"):
        entry = document[suite]
        if entry["status"] == "unavailable":
            print(f"::warning::No affected {suite} test selection: {entry['reason']}")
        else:
            print(f"Affected {suite} tests: {entry['status']} ({len(entry['tests'])} listed). {entry['reason']}")
    return {"unit-status": document["unit"]["status"], "e2e-status": document["e2e"]["status"]}


def run_report(arguments: argparse.Namespace) -> dict[str, str]:
    """Compare the selection with the full run, for the summary and the report file.

    Args:
        arguments: The parsed report command line.

    Returns:
        The unit and e2e verdicts as step outputs.
    """
    selection = read_selection(arguments.selection)
    missing: SuiteDocument = {"status": "unavailable", "reason": "no selection file", "tests": []}
    unit_suite = selection["unit"] if selection else missing
    e2e_suite = selection["e2e"] if selection else missing
    unit = suite_report(
        unit_suite,
        blob_outcome(read_reports(arguments.vitest_blobs, ".json"), arguments.root),
        arguments.unit_result,
        globs=False,
    )
    e2e = suite_report(
        e2e_suite,
        playwright_outcome(read_reports(arguments.playwright_reports, ".json"), arguments.root),
        arguments.e2e_result,
        globs=True,
    )
    document: ReportDocument = {
        "version": REPORT_VERSION,
        "base": selection["base"] if selection else "",
        "changed": len(selection["changed"]) if selection else 0,
        "unit": unit,
        "e2e": e2e,
    }
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    arguments.output.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    test_shards.write_summary(summary_lines(selection, unit, e2e))
    for title, entry in (("unit", unit), ("end to end", e2e)):
        if entry["verdict"] == "missed":
            print(
                f"::warning::The affected {title} test selection would have skipped failing files: "
                f"{', '.join(entry['missed'])}"
            )
    return {"unit-verdict": unit["verdict"], "e2e-verdict": e2e["verdict"]}


def run_pytest_report(arguments: argparse.Namespace) -> dict[str, str]:
    """Compare the end to end selection with a pytest run, for the summary and the report file.

    Args:
        arguments: The parsed pytest-report command line.

    Returns:
        The end to end verdict as a step output.
    """
    selection = read_selection(arguments.selection)
    missing: SuiteDocument = {"status": "unavailable", "reason": "no selection file", "tests": []}
    off: SuiteDocument = {"status": "off", "reason": "e2e-local runs no unit tests", "tests": []}
    junit: Path = arguments.junit
    reports = {junit.name: junit.read_bytes()} if junit.is_file() else {}
    e2e = suite_report(
        selection["e2e"] if selection else missing,
        junit_outcome(reports, arguments.root, arguments.e2e_directory),
        arguments.e2e_result,
        globs=True,
    )
    unit = suite_report(off, Outcome(frozenset(), frozenset(), 0, 0), "", globs=False)
    document: ReportDocument = {
        "version": REPORT_VERSION,
        "base": selection["base"] if selection else "",
        "changed": len(selection["changed"]) if selection else 0,
        "unit": unit,
        "e2e": e2e,
    }
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    arguments.output.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    test_shards.write_summary(
        summary_lines(selection, unit, e2e, suites=("e2e",), heading="Affected local end to end test selection")
    )
    if e2e["verdict"] == "missed":
        print(
            "::warning::The affected end to end test selection would have skipped failing files: "
            f"{', '.join(e2e['missed'])}"
        )
    return {"e2e-verdict": e2e["verdict"]}


def run_playwright_command(arguments: argparse.Namespace) -> dict[str, str]:
    """Build the Playwright command and report file of one Playwright job.

    Args:
        arguments: The parsed playwright-command command line.

    Returns:
        The command, the JSON report file and the artifact it uploads as.
    """
    shard = test_shards.parse_index(arguments.shard)
    sharded = test_shards.parse_count(arguments.count, "playwright") > 1
    return {
        "command": playwright_command(arguments.playwright_command, sharded=sharded),
        "json-file": f"{arguments.json_dir.rstrip('/')}/results-{shard}.json",
        "artifact": f"{artifact_names(arguments.working_directory)['playwright-prefix']}{shard}",
    }


def run(arguments: argparse.Namespace) -> dict[str, str]:
    """Run one subcommand.

    Args:
        arguments: The parsed command line.

    Returns:
        The step outputs.

    Raises:
        SelectionError: When a command cannot be built.
    """
    if arguments.command == "select":
        return run_select(arguments)
    if arguments.command == "unit-command":
        command, artifact = unit_command(arguments.test_command, arguments.blob_dir, arguments.working_directory)
        return {"command": command, "artifact": artifact}
    if arguments.command == "playwright-command":
        try:
            return run_playwright_command(arguments)
        except test_shards.ShardError as error:
            raise SelectionError(str(error)) from error
    if arguments.command == "names":
        return artifact_names(arguments.working_directory)
    if arguments.command == "pytest-report":
        return run_pytest_report(arguments)
    return run_report(arguments)


def main(argv: list[str]) -> int:
    """Run the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        0 on success, 1 when a command cannot be built.
    """
    arguments = parse_args(argv)
    try:
        outputs = run(arguments)
    except SelectionError as error:
        print(f"::error::{error}")
        return 1
    test_shards.write_outputs(outputs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
