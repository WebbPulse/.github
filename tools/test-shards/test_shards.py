"""Build the commands of the sharded Vitest and Playwright jobs in typescript-ci.yml.

With vitest-shards above 1, typescript-ci.yml runs the caller's test-command once per
shard in a matrix and merges the shards in a report job. `vitest-shard` appends
`--shard=i/n`, the default and blob reporters and a blob file path to test-command, and
zeroes the four global coverage thresholds, because one shard covers only part of the
code and Vitest would fail it against thresholds meant for the whole suite.
`vitest-merge` finds the caller's Vitest binary and builds `vitest --merge-reports` with
the caller's own coverage flags, so the merged run writes the same coverage report a
single run did and enforces the vitest.config thresholds on the whole suite.

With playwright-shards above 1, the Playwright job runs as a matrix the same way.
`playwright-shard` appends `--shard=i/n` and the list and blob reporters to
playwright-command; the job points PLAYWRIGHT_BLOB_OUTPUT_DIR at the directory it
uploads. `playwright-merge` builds `playwright merge-reports`, which writes one HTML
report from every shard's blob.

With vitest-shard-target-seconds set, the shards are sized and balanced from recorded
per-file durations instead. `vitest-scope` names the durations cache and the plan
artifact of one typescript-ci call. `vitest-plan` reads the durations restored from the
cache, picks the shard count as the recorded seconds over the target, clamped to
vitest-max-shards and the file count, and bin-packs the files longest first; with no
durations it keeps vitest-shards and Vitest's own --shard split. Every shard reads the
same uploaded plan, so plan and shards cannot disagree. Shard 1 runs the whole suite
with every file of the other shards excluded, so a file the durations do not know still
runs once, in shard 1; shards 2 to n run their own files and exclude every other planned
file. `vitest-record` reads the per-file times out of the shard blob reports, merges them
over the planned durations and writes the file the next run's plan restores.

Every subcommand writes its results as step outputs to GITHUB_OUTPUT, or prints them
when it is unset.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypedDict

if TYPE_CHECKING:
    from collections.abc import Callable

Runner = Literal["vitest", "playwright"]
PlanMode = Literal["durations", "count"]

MIN_SHARDS = 1
MAX_SHARDS = 8
THRESHOLD_METRICS = ("lines", "functions", "branches", "statements")
DURATIONS_VERSION = 1
PLAN_VERSION = 1
FILE_COST_FIELDS = ("environmentLoad", "prepareDuration", "collectDuration", "setupDuration")
GLOB_SPECIAL = frozenset("\\*?[]{}()!+@|")
SHELL_GLOB = frozenset("*?[]{}")
MAX_PATH_LENGTH = 1024
GZIP_MAGIC = b"\x1f\x8b"
INPUTS: dict[Runner, tuple[str, str]] = {
    "vitest": ("vitest-shards", "test-command"),
    "playwright": ("playwright-shards", "playwright-command"),
}


class ShardError(ValueError):
    """An input the sharded test jobs cannot run with."""


@dataclass(frozen=True)
class ShardPlan:
    """What one shard job runs and uploads.

    Attributes:
        command: The shell command that runs the shard.
        artifact: The name of the artifact that carries the shard's blob report.
    """

    command: str
    artifact: str


@dataclass(frozen=True)
class MergePlan:
    """What a report job runs.

    Attributes:
        command: The shell command that merges the shard blob reports.
        pattern: The artifact name pattern that matches every shard's blob report.
    """

    command: str
    pattern: str


class PlanDocument(TypedDict):
    """The shard plan one typescript-ci call uploads for its shard and report jobs.

    Attributes:
        version: The plan format version.
        mode: `durations` when the files are bin-packed, `count` for Vitest's --shard split.
        count: How many shard jobs run.
        target_seconds: The vitest-shard-target-seconds input.
        working_directory: The caller's working-directory input.
        shards: In durations mode, the files of each shard, shard 1 first.
        durations: The recorded seconds per file the plan was made from.
    """

    version: int
    mode: PlanMode
    count: int
    target_seconds: float
    working_directory: str
    shards: list[list[str]]
    durations: dict[str, float]


@dataclass(frozen=True)
class VitestPlan:
    """How many Vitest shards run and which files each one owns.

    Attributes:
        mode: `durations` when the files are bin-packed, `count` for Vitest's --shard split.
        count: How many shard jobs run.
        shards: In durations mode, the files of each shard, lightest shard first.
        loads: The recorded seconds of each shard, in the order of shards.
        oversized: Every file whose recorded seconds exceed the target, slowest first.
        total: The recorded seconds of every file.
    """

    mode: PlanMode
    count: int
    shards: tuple[tuple[str, ...], ...]
    loads: tuple[float, ...]
    oversized: tuple[str, ...]
    total: float


@dataclass(frozen=True)
class Recording:
    """What the shard blob reports say about one run.

    Attributes:
        durations: The planned durations with this run's measurements merged over them,
            limited to files that still exist.
        measured: How many files this run measured.
        duplicates: Every file more than one shard ran, with the blobs that ran it.
        unplanned_runs: Planned files that ran in a shard other than their own.
        blobs: How many blob reports were read.
        unreadable: The blob reports that could not be read.
    """

    durations: dict[str, float]
    measured: int
    duplicates: dict[str, tuple[str, ...]]
    unplanned_runs: tuple[str, ...]
    blobs: int
    unreadable: tuple[str, ...]


def parse_count(raw: str, runner: Runner = "vitest") -> int:
    """Read a shard count input.

    Args:
        raw: The input as text.
        runner: Which runner's input it is, for the error message.

    Returns:
        The shard count.

    Raises:
        ShardError: When the value is not a whole number from 1 to 8.
    """
    return parse_bounded(raw, INPUTS[runner][0])


def parse_index(raw: str) -> int:
    """Read the matrix shard number, treating anything but a whole number as 0.

    Args:
        raw: The matrix value as text.

    Returns:
        The shard number, or 0 when it is not a whole number.
    """
    text = raw.strip()
    return int(text) if re.fullmatch(r"[0-9]+", text) else 0


def artifact_prefix(working_directory: str, runner: Runner = "vitest") -> str:
    """Name the blob artifacts after the runner and the working directory.

    Two typescript-ci calls in one run with different working directories then upload
    distinct artifacts, the same way the Playwright report is named.

    Args:
        working_directory: The caller's working-directory input.
        runner: The test runner the blobs come from.

    Returns:
        The prefix every shard artifact of this call starts with.
    """
    suffix = re.sub(r"^(\./)+", "", working_directory)
    suffix = re.sub(r"[^A-Za-z0-9._-]+", "-", suffix)
    suffix = re.sub(r"^[-.]+", "", suffix)
    suffix = re.sub(r"[-.]+$", "", suffix)
    return f"{runner}-blob-{suffix}" if suffix else f"{runner}-blob"


def forwards_arguments(command: str, runner: Runner = "vitest") -> str:
    """Make sure arguments appended to the caller's command reach the test runner.

    npm reads flags after `npm run script` or `npm test` as its own configuration unless
    a `--` separates them, so an npm command without one gets it. pnpm, yarn, npx and a
    bare runner pass appended flags through unchanged.

    Args:
        command: The caller's test-command or playwright-command input.
        runner: Which runner's command it is, for the error messages.

    Returns:
        The command, ready for runner flags to be appended.

    Raises:
        ShardError: When the command is empty or cannot be split as shell words.
    """
    name = INPUTS[runner][1]
    try:
        words = shlex.split(command)
    except ValueError as error:
        message = f"{name} is not valid shell: {error}."
        raise ShardError(message) from error
    if not words:
        message = f"{name} is empty, so there are no tests to shard."
        raise ShardError(message)
    stripped = command.strip()
    if words[0] == "npm" and "--" not in words:
        return f"{stripped} --"
    return stripped


def coverage_flags(test_command: str) -> list[str]:
    """Pick the coverage flags of test-command, for the merge run to repeat.

    Args:
        test_command: The caller's test-command input.

    Returns:
        Every `--coverage` or `--coverage.*` word of the command, in order.
    """
    words = shlex.split(test_command)
    return [word for word in words if word == "--coverage" or word.startswith(("--coverage.", "--coverage="))]


def check_shard(index: int, count: int, runner: Runner) -> None:
    """Fail on a shard number or count a shard job cannot run with.

    Args:
        index: The shard number.
        count: The shard count.
        runner: Which runner's input the count is.

    Raises:
        ShardError: When the count is outside 2 to 8 or the index outside 1 to count.
    """
    name = INPUTS[runner][0]
    if count < MIN_SHARDS + 1 or count > MAX_SHARDS:
        message = f"{name} must be from {MIN_SHARDS + 1} to {MAX_SHARDS} to run shard jobs, got {count}."
        raise ShardError(message)
    if not 1 <= index <= count:
        message = f"Shard {index} is outside 1 to {count}; check the {name} input."
        raise ShardError(message)


def plan_vitest_shard(
    test_command: str,
    index: int,
    count: int,
    blob_dir: str,
    working_directory: str,
) -> ShardPlan:
    """Build the command and artifact name of one Vitest shard.

    Args:
        test_command: The caller's test-command input.
        index: The shard number, from 1 to count.
        count: The vitest-shards input.
        blob_dir: The directory the shard writes its blob report to.
        working_directory: The caller's working-directory input.

    Returns:
        The shard's command and artifact name.

    Raises:
        ShardError: When the count, the index or the command is invalid.
    """
    check_shard(index, count, "vitest")
    extra = [f"--shard={index}/{count}", *vitest_shard_flags(index, count, blob_dir)]
    command = f"{forwards_arguments(test_command)} {shlex.join(extra)}"
    return ShardPlan(command=command, artifact=f"{artifact_prefix(working_directory)}-shard-{index}")


def plan_playwright_shard(
    playwright_command: str,
    index: int,
    count: int,
    working_directory: str,
) -> ShardPlan:
    """Build the command and artifact name of one Playwright shard.

    The blob lands in PLAYWRIGHT_BLOB_OUTPUT_DIR, which the job sets, named after the
    shard so the merged download keeps every shard's file.

    Args:
        playwright_command: The caller's playwright-command input.
        index: The shard number, from 1 to count.
        count: The playwright-shards input.
        working_directory: The caller's working-directory input.

    Returns:
        The shard's command and artifact name.

    Raises:
        ShardError: When the count, the index or the command is invalid.
    """
    check_shard(index, count, "playwright")
    extra = [f"--shard={index}/{count}", "--reporter=list,blob"]
    command = f"{forwards_arguments(playwright_command, 'playwright')} {shlex.join(extra)}"
    return ShardPlan(
        command=command,
        artifact=f"{artifact_prefix(working_directory, 'playwright')}-shard-{index}",
    )


def find_binary(name: str, start: Path, stop: Path) -> Path:
    """Find a caller's node_modules binary, walking up from the working directory.

    A workspaces monorepo hoists node_modules to the repository root, so the search
    continues up to the workspace.

    Args:
        name: The binary, vitest or playwright.
        start: The working directory.
        stop: The workspace root, the last directory searched.

    Returns:
        The path of node_modules/.bin/<name>.

    Raises:
        ShardError: When no directory up to the workspace has the binary installed.
    """
    directory = start.resolve()
    root = stop.resolve()
    while True:
        candidate = directory / "node_modules" / ".bin" / name
        if candidate.exists():
            return candidate
        if directory in (root, directory.parent):
            input_name = INPUTS["vitest" if name == "vitest" else "playwright"][0]
            message = (
                f"No node_modules/.bin/{name} between {start} and {stop}. {input_name} needs "
                f"{name} installed as a dependency; set {input_name} to 1 to run without shards."
            )
            raise ShardError(message)
        directory = directory.parent


def plan_vitest_merge(
    test_command: str,
    blob_dir: str,
    working_directory: str,
    vitest: Path,
) -> MergePlan:
    """Build the command that merges the Vitest shards and the pattern of their artifacts.

    Args:
        test_command: The caller's test-command input.
        blob_dir: The directory the shard blob reports are downloaded to.
        working_directory: The caller's working-directory input.
        vitest: The caller's Vitest binary.

    Returns:
        The merge command and the artifact pattern.

    Raises:
        ShardError: When the command cannot be split as shell words.
    """
    forwards_arguments(test_command)
    arguments = [str(vitest), f"--merge-reports={blob_dir}", *coverage_flags(test_command)]
    return MergePlan(command=shlex.join(arguments), pattern=f"{artifact_prefix(working_directory)}-shard-*")


def plan_playwright_merge(blob_dir: str, working_directory: str, playwright: Path) -> MergePlan:
    """Build the command that merges the Playwright shards into one HTML report.

    Args:
        blob_dir: The directory the shard blob reports are downloaded to.
        working_directory: The caller's working-directory input.
        playwright: The caller's Playwright binary.

    Returns:
        The merge command and the artifact pattern.
    """
    arguments = [str(playwright), "merge-reports", "--reporter=html", blob_dir]
    return MergePlan(
        command=shlex.join(arguments),
        pattern=f"{artifact_prefix(working_directory, 'playwright')}-shard-*",
    )


def parse_bounded(raw: str, name: str) -> int:
    """Read a whole-number input from 1 to the most shards a matrix lists.

    Args:
        raw: The input as text.
        name: The input's name, for the error message.

    Returns:
        The number.

    Raises:
        ShardError: When the value is not a whole number from 1 to 8.
    """
    text = raw.strip()
    if not re.fullmatch(r"[0-9]+", text) or not MIN_SHARDS <= int(text) <= MAX_SHARDS:
        message = f"{name} must be a whole number from {MIN_SHARDS} to {MAX_SHARDS}, got {raw!r}."
        raise ShardError(message)
    return int(text)


def parse_target(raw: str) -> float:
    """Read the vitest-shard-target-seconds input.

    Args:
        raw: The input as text.

    Returns:
        The target seconds of recorded test time per shard.

    Raises:
        ShardError: When the value is not a positive decimal number.
    """
    text = raw.strip()
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", text) or float(text) <= 0:
        message = f"vitest-shard-target-seconds must be a positive number of seconds, got {raw!r}."
        raise ShardError(message)
    return float(text)


def durations_scope(working_directory: str) -> str:
    """Name the durations cache and plan artifact of one working directory.

    The readable part keeps letters, digits and dashes. The hash of the exact input keeps
    two working directories apart even when one's readable part extends the other's, so a
    `vitest-durations-<scope>-` restore prefix never matches another call's entries.

    Args:
        working_directory: The caller's working-directory input.

    Returns:
        The scope, made of letters, digits and dashes only.
    """
    normalized = re.sub(r"^(\./)+", "", working_directory.strip().rstrip("/") + "/").rstrip("/")
    readable = re.sub(r"[^A-Za-z0-9]+", "-", normalized).strip("-") or "root"
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
    return f"{readable}-{digest}"


def is_test_path(path: str) -> bool:
    """Tell whether a recorded path is safe to plan with.

    A planned path becomes a Vitest filter and an --exclude glob, so it must be a plain
    relative path: no parent segments, no line-number suffix Vitest would parse, no
    control characters.

    Args:
        path: A path relative to the working directory.

    Returns:
        True when the path can be planned.
    """
    if not path or len(path) > MAX_PATH_LENGTH or path.startswith("/") or "\\" in path or ":" in path:
        return False
    if re.search(r"[\x00-\x1f\x7f]", path):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def read_durations(raw: object, working_directory: str) -> dict[str, float]:
    """Keep the valid entries of a durations document.

    Args:
        raw: The parsed JSON of the durations file.
        working_directory: The working-directory input the durations must belong to.

    Returns:
        The seconds per file, or an empty mapping when the document is not this
        call's durations.
    """
    if not isinstance(raw, dict) or raw.get("version") != DURATIONS_VERSION:
        return {}
    if raw.get("working_directory") != working_directory:
        return {}
    files = raw.get("files")
    if not isinstance(files, dict):
        return {}
    durations: dict[str, float] = {}
    for path, seconds in files.items():
        if not isinstance(path, str) or not is_test_path(path):
            continue
        if isinstance(seconds, bool) or not isinstance(seconds, int | float):
            continue
        if math.isfinite(seconds) and seconds >= 0:
            durations[path] = float(seconds)
    return durations


def load_durations(path: Path, working_directory: str) -> dict[str, float]:
    """Read the durations file restored from the cache.

    Args:
        path: The durations file.
        working_directory: The caller's working-directory input.

    Returns:
        The seconds per file, empty when there is no usable file.
    """
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        print(f"::notice::{path} is not a readable durations file, so the shards fall back to vitest-shards.")
        return {}
    return read_durations(raw, working_directory)


def pinned(path: str) -> bool:
    """Tell whether a file must run in shard 1, the shard that needs no filter for it.

    npm passes a script's arguments through a shell and quotes only some of them, so an
    argument holding a glob or brace character but no backslash, such as the filter for a
    src/[id].test.ts route file, reaches Vitest expanded against the files on disk.
    Shard 1 selects files by escaped excludes alone, and those survive the shell.

    Args:
        path: A test file path relative to the working directory.

    Returns:
        True when the path holds a shell glob or brace character.
    """
    return any(character in SHELL_GLOB for character in path)


def shard_capacity(durations: dict[str, float]) -> int:
    """Count the most shards the recorded files can fill.

    Args:
        durations: The seconds per file.

    Returns:
        One shard per file that can be filtered for, plus one for the pinned files.
    """
    free = sum(1 for path in durations if not pinned(path))
    return free + (1 if free < len(durations) else 0)


def pack(durations: dict[str, float], count: int) -> tuple[tuple[tuple[str, ...], ...], tuple[float, ...]]:
    """Bin-pack files into shards, longest processing time first.

    Pinned files go into the first shard. The rest go slowest first, ties by path, each
    into the shard with the least recorded time, ties to the one with fewer files and then
    the lower number, so with count at most shard_capacity every shard gets one. The
    shards are then ordered lightest first, because shard 1 also runs every file the
    durations do not know, except that the shard holding pinned files stays first.

    Args:
        durations: The seconds per file.
        count: How many shards to fill.

    Returns:
        The sorted files of each shard and each shard's recorded seconds, lightest first.
    """
    loads = [0.0] * count
    bins: list[list[str]] = [[] for _ in range(count)]
    fixed = sorted(path for path in durations if pinned(path))
    bins[0].extend(fixed)
    loads[0] = sum(durations[path] for path in fixed)
    for path in sorted((name for name in durations if not pinned(name)), key=lambda name: (-durations[name], name)):
        target = min(range(count), key=lambda index: (loads[index], len(bins[index]), index))
        bins[target].append(path)
        loads[target] += durations[path]
    order = sorted(range(count), key=lambda index: (not (fixed and index == 0), loads[index], index))
    return tuple(tuple(sorted(bins[index])) for index in order), tuple(loads[index] for index in order)


def plan_vitest_shards(
    durations: dict[str, float],
    target: float,
    max_shards: int,
    fallback_count: int,
) -> VitestPlan:
    """Size and balance the Vitest shards from recorded durations.

    Args:
        durations: The recorded seconds per file; empty when nothing is recorded.
        target: The vitest-shard-target-seconds input.
        max_shards: The vitest-max-shards input.
        fallback_count: The vitest-shards input, used when nothing is recorded.

    Returns:
        The plan. With durations, count is the recorded seconds over the target rounded
        up, clamped to 1 and to the smaller of max_shards and shard_capacity. Without,
        count is fallback_count and Vitest's --shard splits the files.
    """
    if not durations:
        return VitestPlan(mode="count", count=fallback_count, shards=(), loads=(), oversized=(), total=0.0)
    total = sum(durations.values())
    count = max(1, min(math.ceil(total / target), max_shards, shard_capacity(durations)))
    shards, loads = pack(durations, count)
    oversized = tuple(sorted((path for path, seconds in durations.items() if seconds > target), key=lambda path: (-durations[path], path)))
    return VitestPlan(mode="durations", count=count, shards=shards, loads=loads, oversized=oversized, total=total)


def plan_document(plan: VitestPlan, durations: dict[str, float], target: float, working_directory: str) -> PlanDocument:
    """Turn a plan into the document every shard and the report job read.

    Args:
        plan: The plan.
        durations: The recorded seconds per file the plan was made from.
        target: The vitest-shard-target-seconds input.
        working_directory: The caller's working-directory input.

    Returns:
        The plan document.
    """
    return PlanDocument(
        version=PLAN_VERSION,
        mode=plan.mode,
        count=plan.count,
        target_seconds=target,
        working_directory=working_directory,
        shards=[list(files) for files in plan.shards],
        durations=dict(sorted(durations.items())),
    )


def read_plan(path: Path) -> PlanDocument:
    """Read the plan document the plan job uploaded.

    Args:
        path: The plan file.

    Returns:
        The plan document.

    Raises:
        ShardError: When the file is missing or is not a plan this tool wrote.
    """
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        message = f"Could not read the shard plan {path}: {error}."
        raise ShardError(message) from error
    if not isinstance(raw, dict) or raw.get("version") != PLAN_VERSION:
        message = f"{path} is not a version {PLAN_VERSION} shard plan."
        raise ShardError(message)
    mode = raw.get("mode")
    count = raw.get("count")
    target = raw.get("target_seconds")
    working_directory = raw.get("working_directory")
    shards = raw.get("shards")
    if mode not in ("durations", "count") or not isinstance(count, int) or not MIN_SHARDS <= count <= MAX_SHARDS:
        message = f"{path} has an invalid mode or count."
        raise ShardError(message)
    if not isinstance(target, int | float) or not isinstance(working_directory, str) or not isinstance(shards, list):
        message = f"{path} has an invalid target, working directory or shard list."
        raise ShardError(message)
    files: list[list[str]] = []
    for entry in shards:
        if not isinstance(entry, list) or not all(isinstance(item, str) and is_test_path(item) for item in entry):
            message = f"{path} lists a shard that is not a list of test paths."
            raise ShardError(message)
        files.append([str(item) for item in entry])
    if mode == "durations" and len(files) != count:
        message = f"{path} lists {len(files)} shards for a count of {count}."
        raise ShardError(message)
    durations = read_durations(
        {"version": DURATIONS_VERSION, "working_directory": working_directory, "files": raw.get("durations")},
        working_directory,
    )
    return PlanDocument(
        version=PLAN_VERSION,
        mode="durations" if mode == "durations" else "count",
        count=count,
        target_seconds=float(target),
        working_directory=working_directory,
        shards=files,
        durations=durations,
    )


def glob_escape(path: str) -> str:
    """Escape a path so a Vitest --exclude glob matches that path only.

    Args:
        path: A file path.

    Returns:
        The path with every glob metacharacter behind a backslash.
    """
    return "".join(f"\\{character}" if character in GLOB_SPECIAL else character for character in path)


def selection(plan: PlanDocument, index: int, root: Path) -> list[str]:
    """Build the Vitest arguments that pick one shard's files.

    In count mode the arguments are Vitest's own --shard split, or none for one shard.
    In durations mode shard 1 runs the whole suite with every file of the other shards
    excluded, so a file the plan does not know still runs once, there. Any other shard
    passes its own files as filters, which Vitest matches as case-insensitive substrings
    of each test file's path, and excludes every planned file of the other shards, so a
    longer planned path its filter also matches still runs only in its own shard. It also
    passes --passWithNoTests, because a planned file deleted since it was recorded leaves
    the filter nothing to match. Paths are absolute, so the excludes match whatever root
    the caller's Vitest config sets.

    Args:
        plan: The plan document.
        index: The shard number, from 1 to the plan's count.
        root: The working directory, the base of every planned path.

    Returns:
        The arguments to append to the test command.
    """
    if plan["mode"] == "count":
        return [f"--shard={index}/{plan['count']}"] if plan["count"] > 1 else []
    others = [path for number, files in enumerate(plan["shards"], start=1) if number != index for path in files]
    excludes = [f"--exclude={glob_escape(str(root / path))}" for path in others]
    if index == 1:
        return excludes
    own = [str(root / path) for path in plan["shards"][index - 1]]
    if not own or any(pinned(path) for path in plan["shards"][index - 1]):
        message = f"Shard {index} of the plan is empty or holds a file only shard 1 can select."
        raise ShardError(message)
    return ["--passWithNoTests", *excludes, *own]


def vitest_shard_flags(index: int, count: int, blob_dir: str) -> list[str]:
    """Build the reporter and threshold flags every Vitest shard appends.

    Args:
        index: The shard number.
        count: The shard count.
        blob_dir: The directory the shard writes its blob report to.

    Returns:
        The flags.
    """
    blob = f"{blob_dir.rstrip('/')}/blob-{index}-{count}.json"
    return [
        "--reporter=default",
        "--reporter=blob",
        f"--outputFile.blob={blob}",
        *(f"--coverage.thresholds.{metric}=0" for metric in THRESHOLD_METRICS),
    ]


def check_plan(plan: PlanDocument, count: int, working_directory: str) -> None:
    """Fail when a shard job's matrix or inputs do not match the uploaded plan.

    Args:
        plan: The plan document the shard downloaded.
        count: The shard count the job matrix was built from.
        working_directory: The caller's working-directory input.

    Raises:
        ShardError: When the counts or the working directories differ.
    """
    if count != plan["count"]:
        message = f"The job matrix has {count} shards but the uploaded plan has {plan['count']}."
        raise ShardError(message)
    if plan["working_directory"] != working_directory:
        message = f"The uploaded plan is for {plan['working_directory']!r}, not {working_directory!r}."
        raise ShardError(message)


def plan_planned_vitest_shard(test_command: str, index: int, plan: PlanDocument, blob_dir: str, root: Path) -> ShardPlan:
    """Build the command and artifact name of one shard of an uploaded plan.

    Args:
        test_command: The caller's test-command input.
        index: The shard number, from 1 to the plan's count.
        plan: The plan document every shard downloaded.
        blob_dir: The directory the shard writes its blob report to.
        root: The working directory, the base of every planned path.

    Returns:
        The shard's command and artifact name.

    Raises:
        ShardError: When the index or the command is invalid.
    """
    count = plan["count"]
    if not 1 <= index <= count:
        message = f"Shard {index} is outside 1 to {count}; check the shard plan."
        raise ShardError(message)
    extra = [*selection(plan, index, root), *vitest_shard_flags(index, count, blob_dir)]
    command = f"{forwards_arguments(test_command)} {shlex.join(extra)}"
    return ShardPlan(command=command, artifact=f"{artifact_prefix(plan['working_directory'])}-shard-{index}")


def table_entry(table: list[object], reference: object) -> object:
    """Follow one reference of a flatted document.

    Vitest writes blob reports with flatted: a JSON array whose first entry is the root,
    in which every string inside an object or array is the index of another entry.

    Args:
        table: The parsed flatted array.
        reference: A string index into it.

    Returns:
        The entry the reference points at.

    Raises:
        ValueError: When the reference is not an index into the table.
    """
    if not isinstance(reference, str) or not reference.isdigit() or int(reference) >= len(table):
        message = f"{reference!r} is not a flatted reference."
        raise ValueError(message)
    return table[int(reference)]


def blob_seconds(content: bytes, root: Path) -> dict[str, float]:
    """Read the seconds each test file took out of one Vitest blob report.

    A file's time is its environment setup, preparation, collection (imports included),
    setup files and test run, which is what the file costs a shard.

    Args:
        content: The blob report, gzipped or not.
        root: The working directory the paths are made relative to.

    Returns:
        The seconds per file, relative to root; files outside root are left out.

    Raises:
        ValueError: When the content is not a Vitest blob report.
    """
    data = gzip.decompress(content) if content.startswith(GZIP_MAGIC) else content
    table: object = json.loads(data.decode("utf-8"))
    if not isinstance(table, list) or not table:
        message = "not a Vitest blob report"
        raise ValueError(message)
    entries: list[object] = list(table)
    head = entries[0]
    if not isinstance(head, list) or len(head) <= 1:
        message = "not a Vitest blob report"
        raise ValueError(message)
    files = table_entry(entries, head[1])
    if not isinstance(files, list):
        message = "the blob report has no file list"
        raise TypeError(message)
    base = root.resolve()
    seconds: dict[str, float] = {}
    for reference in files:
        task = table_entry(entries, reference)
        if not isinstance(task, dict):
            continue
        filepath = table_entry(entries, task.get("filepath"))
        if not isinstance(filepath, str):
            continue
        result = table_entry(entries, task["result"]) if isinstance(task.get("result"), str) else {}
        parts = [task.get(name) for name in FILE_COST_FIELDS]
        parts.append(result.get("duration") if isinstance(result, dict) else None)
        milliseconds = sum(float(part) for part in parts if isinstance(part, int | float) and not isinstance(part, bool) and math.isfinite(part))
        path = Path(filepath)
        if not path.is_absolute() or not path.is_relative_to(base):
            continue
        relative = path.relative_to(base).as_posix()
        if is_test_path(relative):
            seconds[relative] = max(seconds.get(relative, 0.0), round(max(milliseconds, 0.0) / 1000, 3))
    return seconds


def blob_shard(name: str) -> int:
    """Read the shard number out of a blob report's file name.

    Args:
        name: The file name, blob-<index>-<count>.json.

    Returns:
        The shard number, or 0 when the name has none.
    """
    match = re.fullmatch(r"blob-([0-9]+)-[0-9]+\.json", name)
    return int(match.group(1)) if match else 0


def record_durations(plan: PlanDocument, blobs: dict[str, bytes], root: Path) -> Recording:
    """Merge one run's measured file times over the durations it was planned from.

    Args:
        plan: The plan document the shards ran.
        blobs: Every shard blob report by file name.
        root: The working directory; a file no longer under it is dropped.

    Returns:
        The merged durations and what the blobs show about the shards' selection.
    """
    owner = {path: number for number, files in enumerate(plan["shards"], start=1) for path in files}
    measured: dict[str, float] = {}
    runs: dict[str, list[str]] = {}
    unplanned: set[str] = set()
    unreadable: list[str] = []
    for name in sorted(blobs):
        try:
            seconds = blob_seconds(blobs[name], root)
        except (ValueError, UnicodeDecodeError, OSError, KeyError, TypeError):
            unreadable.append(name)
            continue
        shard = blob_shard(name)
        for path, value in seconds.items():
            runs.setdefault(path, []).append(name)
            measured[path] = max(measured.get(path, 0.0), value)
            if path in owner and shard and owner[path] != shard:
                unplanned.add(path)
    merged = {**plan["durations"], **measured}
    kept = {path: merged[path] for path in sorted(merged) if (root / path).is_file()}
    duplicates = {path: tuple(names) for path, names in sorted(runs.items()) if len(names) > 1}
    return Recording(
        durations=kept,
        measured=len(measured),
        duplicates=duplicates,
        unplanned_runs=tuple(sorted(unplanned)),
        blobs=len(blobs),
        unreadable=tuple(unreadable),
    )


def durations_document(durations: dict[str, float], working_directory: str) -> dict[str, object]:
    """Build the durations file the cache stores.

    Args:
        durations: The seconds per file.
        working_directory: The caller's working-directory input.

    Returns:
        The document.
    """
    return {"version": DURATIONS_VERSION, "working_directory": working_directory, "files": dict(sorted(durations.items()))}


def write_summary(lines: list[str]) -> None:
    """Append Markdown lines to the job summary, when the runner provides one.

    Args:
        lines: The lines.
    """
    path = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if path:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def plan_summary(plan: VitestPlan, target: float, fallback_count: int) -> list[str]:
    """Describe a shard plan for the job summary.

    Args:
        plan: The plan.
        target: The vitest-shard-target-seconds input.
        fallback_count: The vitest-shards input.

    Returns:
        The Markdown lines.
    """
    if plan.mode == "count":
        return [
            "### Unit test shards",
            "",
            f"No recorded durations, so {fallback_count} shard(s) run with Vitest's own split (vitest-shards).",
        ]
    lines = [
        "### Unit test shards",
        "",
        f"{plan.count} shard(s) for {plan.total:.1f} recorded seconds over {sum(len(files) for files in plan.shards)} files, target {target:g} seconds per shard.",
        "",
        "| Shard | Files | Recorded seconds |",
        "| --- | --- | --- |",
    ]
    lines.extend(f"| {number} | {len(files)} | {load:.1f} |" for number, (files, load) in enumerate(zip(plan.shards, plan.loads, strict=True), start=1))
    if plan.oversized:
        lines.extend(["", f"Files slower than the {target:g} second target set the floor of a shard's time:", ""])
        lines.extend(f"- `{path}`" for path in plan.oversized)
    return lines


def write_outputs(values: dict[str, str]) -> None:
    """Write step outputs to GITHUB_OUTPUT, or print them when it is unset.

    Args:
        values: The output names and their single-line values.
    """
    lines = "".join(f"{key}={value}\n" for key, value in values.items())
    path = os.environ.get("GITHUB_OUTPUT", "")
    if path:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(lines)
    print(lines, end="")


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    vitest_shard = commands.add_parser("vitest-shard", help="Plan one Vitest shard job.")
    vitest_shard.add_argument("--test-command", required=True)
    vitest_shard.add_argument("--index", required=True)
    vitest_shard.add_argument("--count", required=True)
    vitest_shard.add_argument("--blob-dir", required=True)
    vitest_shard.add_argument("--working-directory", default="")
    vitest_shard.add_argument("--plan", type=Path, default=None)
    vitest_shard.add_argument("--script", type=Path, default=None)
    vitest_scope = commands.add_parser("vitest-scope", help="Name the durations cache and plan artifact.")
    vitest_scope.add_argument("--working-directory", default="")
    vitest_plan = commands.add_parser("vitest-plan", help="Size and balance the Vitest shards from durations.")
    vitest_plan.add_argument("--durations", type=Path, required=True)
    vitest_plan.add_argument("--target", required=True)
    vitest_plan.add_argument("--max-shards", required=True)
    vitest_plan.add_argument("--fallback-count", required=True)
    vitest_plan.add_argument("--working-directory", default="")
    vitest_plan.add_argument("--output", type=Path, required=True)
    vitest_record = commands.add_parser("vitest-record", help="Record the shard file times over the plan.")
    vitest_record.add_argument("--plan", type=Path, required=True)
    vitest_record.add_argument("--blob-dir", type=Path, required=True)
    vitest_record.add_argument("--working-directory", default="")
    vitest_record.add_argument("--output", type=Path, required=True)
    vitest_merge = commands.add_parser("vitest-merge", help="Plan the Vitest report job.")
    vitest_merge.add_argument("--test-command", required=True)
    vitest_merge.add_argument("--blob-dir", required=True)
    vitest_merge.add_argument("--working-directory", default="")
    vitest_merge.add_argument("--workspace", type=Path, required=True)
    playwright_shard = commands.add_parser("playwright-shard", help="Plan one Playwright shard job.")
    playwright_shard.add_argument("--playwright-command", required=True)
    playwright_shard.add_argument("--index", required=True)
    playwright_shard.add_argument("--count", required=True)
    playwright_shard.add_argument("--working-directory", default="")
    playwright_merge = commands.add_parser("playwright-merge", help="Plan the Playwright report job.")
    playwright_merge.add_argument("--blob-dir", required=True)
    playwright_merge.add_argument("--working-directory", default="")
    playwright_merge.add_argument("--workspace", type=Path, required=True)
    return parser.parse_args(argv)


def run_planned_shard(arguments: argparse.Namespace) -> dict[str, str]:
    """Build one shard's command from the uploaded plan.

    With --script the command is written to that file and the step output sources it,
    because a shard's filters and excludes can outgrow the size of one environment
    variable.

    Args:
        arguments: The parsed vitest-shard command line, with --plan set.

    Returns:
        The command and artifact step outputs.

    Raises:
        ShardError: When the plan, the matrix or the command is invalid.
    """
    document = read_plan(arguments.plan)
    check_plan(document, parse_count(arguments.count), arguments.working_directory)
    shard = plan_planned_vitest_shard(arguments.test_command, parse_index(arguments.index), document, arguments.blob_dir, Path.cwd())
    if arguments.script is None:
        return {"command": shard.command, "artifact": shard.artifact}
    arguments.script.parent.mkdir(parents=True, exist_ok=True)
    arguments.script.write_text(shard.command + "\n", encoding="utf-8")
    return {"command": f". {shlex.quote(str(arguments.script))}", "artifact": shard.artifact}


def run_plan(arguments: argparse.Namespace) -> dict[str, str]:
    """Plan the Vitest shards, write the plan file and report the plan.

    Args:
        arguments: The parsed vitest-plan command line.

    Returns:
        The count, matrix and mode step outputs.

    Raises:
        ShardError: When an input is invalid.
    """
    target = parse_target(arguments.target)
    max_shards = parse_bounded(arguments.max_shards, "vitest-max-shards")
    fallback = parse_bounded(arguments.fallback_count, "vitest-shards")
    durations = load_durations(arguments.durations, arguments.working_directory)
    shards = plan_vitest_shards(durations, target, max_shards, fallback)
    document = plan_document(shards, durations, target, arguments.working_directory)
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    arguments.output.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for path in shards.oversized:
        print(f"::warning::{path} took {durations[path]:.1f} recorded seconds, more than the {target:g} second shard target, so no split can bring its shard under the target.")
    write_summary(plan_summary(shards, target, fallback))
    matrix = json.dumps(list(range(1, shards.count + 1)), separators=(",", ":"))
    return {"count": str(shards.count), "matrix": matrix, "mode": shards.mode}


def run_record(arguments: argparse.Namespace) -> dict[str, str]:
    """Record this run's file times over the plan's durations and report the selection.

    Args:
        arguments: The parsed vitest-record command line.

    Returns:
        The recorded and measured step outputs.

    Raises:
        ShardError: When the plan cannot be read.
    """
    document = read_plan(arguments.plan)
    blob_dir: Path = arguments.blob_dir
    blobs = {path.name: path.read_bytes() for path in sorted(blob_dir.iterdir()) if path.is_file()} if blob_dir.is_dir() else {}
    recording = record_durations(document, blobs, Path.cwd())
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(durations_document(recording.durations, arguments.working_directory), indent=2, sort_keys=True)
    arguments.output.write_text(text + "\n", encoding="utf-8")
    for name in recording.unreadable:
        print(f"::warning::{name} is not a Vitest blob report this tool can read, so its file times are not recorded.")
    if recording.blobs != document["count"]:
        print(f"::warning::Found {recording.blobs} shard blob reports for {document['count']} planned shards.")
    for path, names in recording.duplicates.items():
        print(f"::warning::{path} ran in more than one shard ({', '.join(names)}).")
    for path in recording.unplanned_runs:
        print(f"::warning::{path} ran outside the shard the plan gave it.")
    lines = [
        "### Unit test durations",
        "",
        f"Measured {recording.measured} files across {recording.blobs} shard reports; {len(recording.durations)} files recorded.",
    ]
    if recording.duplicates:
        lines.extend(["", "Files that ran in more than one shard:", ""])
        lines.extend(f"- `{path}`" for path in recording.duplicates)
    write_summary(lines)
    return {"recorded": str(len(recording.durations)), "measured": str(recording.measured)}


def run_vitest_shard(arguments: argparse.Namespace) -> dict[str, str]:
    """Build one Vitest shard's step outputs, from the plan when one is given.

    Args:
        arguments: The parsed vitest-shard command line.

    Returns:
        The command and artifact step outputs.

    Raises:
        ShardError: When an input is invalid.
    """
    if arguments.plan is not None:
        return run_planned_shard(arguments)
    shard = plan_vitest_shard(
        arguments.test_command,
        parse_index(arguments.index),
        parse_count(arguments.count),
        arguments.blob_dir,
        arguments.working_directory,
    )
    return {"command": shard.command, "artifact": shard.artifact}


def run_scope(arguments: argparse.Namespace) -> dict[str, str]:
    """Name the durations cache and the plan artifact of one typescript-ci call.

    Args:
        arguments: The parsed vitest-scope command line.

    Returns:
        The scope, plan-artifact and cache-prefix step outputs.
    """
    scope = durations_scope(arguments.working_directory)
    return {"scope": scope, "plan-artifact": f"vitest-plan-{scope}", "cache-prefix": f"vitest-durations-{scope}-"}


def run_playwright_shard(arguments: argparse.Namespace) -> dict[str, str]:
    """Build one Playwright shard's step outputs.

    Args:
        arguments: The parsed playwright-shard command line.

    Returns:
        The command and artifact step outputs.

    Raises:
        ShardError: When an input is invalid.
    """
    shard = plan_playwright_shard(
        arguments.playwright_command,
        parse_index(arguments.index),
        parse_count(arguments.count, "playwright"),
        arguments.working_directory,
    )
    return {"command": shard.command, "artifact": shard.artifact}


def run_vitest_merge(arguments: argparse.Namespace) -> dict[str, str]:
    """Build the Vitest report job's step outputs.

    Args:
        arguments: The parsed vitest-merge command line.

    Returns:
        The command and pattern step outputs.

    Raises:
        ShardError: When an input is invalid or Vitest is not installed.
    """
    vitest = find_binary("vitest", Path.cwd(), arguments.workspace)
    merged = plan_vitest_merge(arguments.test_command, arguments.blob_dir, arguments.working_directory, vitest)
    return {"command": merged.command, "pattern": merged.pattern}


def run_playwright_merge(arguments: argparse.Namespace) -> dict[str, str]:
    """Build the Playwright report job's step outputs.

    Args:
        arguments: The parsed playwright-merge command line.

    Returns:
        The command and pattern step outputs.

    Raises:
        ShardError: When Playwright is not installed.
    """
    playwright = find_binary("playwright", Path.cwd(), arguments.workspace)
    merged = plan_playwright_merge(arguments.blob_dir, arguments.working_directory, playwright)
    return {"command": merged.command, "pattern": merged.pattern}


HANDLERS: dict[str, Callable[[argparse.Namespace], dict[str, str]]] = {
    "vitest-shard": run_vitest_shard,
    "vitest-scope": run_scope,
    "vitest-plan": run_plan,
    "vitest-record": run_record,
    "vitest-merge": run_vitest_merge,
    "playwright-shard": run_playwright_shard,
    "playwright-merge": run_playwright_merge,
}


def plan(arguments: argparse.Namespace) -> dict[str, str]:
    """Build the step outputs of one subcommand.

    Args:
        arguments: The parsed command line.

    Returns:
        The step outputs by name.

    Raises:
        ShardError: When an input is invalid.
    """
    return HANDLERS[arguments.mode](arguments)


def main(argv: list[str]) -> int:
    """Plan a shard or a merge and write the plan as step outputs.

    Args:
        argv: The arguments after the program name.

    Returns:
        0 when the plan was written, 1 when an input is invalid.
    """
    try:
        values = plan(parse_args(argv))
    except ShardError as error:
        print(f"::error::{error}")
        return 1
    write_outputs(values)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
