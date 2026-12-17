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

Every subcommand writes its results as step outputs to GITHUB_OUTPUT, or prints them
when it is unset.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Runner = Literal["vitest", "playwright"]

MIN_SHARDS = 1
MAX_SHARDS = 8
THRESHOLD_METRICS = ("lines", "functions", "branches", "statements")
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
    text = raw.strip()
    if not re.fullmatch(r"[0-9]+", text) or not MIN_SHARDS <= int(text) <= MAX_SHARDS:
        name = INPUTS[runner][0]
        message = f"{name} must be a whole number from {MIN_SHARDS} to {MAX_SHARDS}, got {raw!r}."
        raise ShardError(message)
    return int(text)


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
    blob = f"{blob_dir.rstrip('/')}/blob-{index}-{count}.json"
    extra = [
        f"--shard={index}/{count}",
        "--reporter=default",
        "--reporter=blob",
        f"--outputFile.blob={blob}",
        *(f"--coverage.thresholds.{metric}=0" for metric in THRESHOLD_METRICS),
    ]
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


def plan(arguments: argparse.Namespace) -> dict[str, str]:
    """Build the step outputs of one subcommand.

    Args:
        arguments: The parsed command line.

    Returns:
        The step outputs by name.

    Raises:
        ShardError: When an input is invalid.
    """
    if arguments.mode == "vitest-shard":
        shard = plan_vitest_shard(
            arguments.test_command,
            parse_index(arguments.index),
            parse_count(arguments.count),
            arguments.blob_dir,
            arguments.working_directory,
        )
        return {"command": shard.command, "artifact": shard.artifact}
    if arguments.mode == "playwright-shard":
        shard = plan_playwright_shard(
            arguments.playwright_command,
            parse_index(arguments.index),
            parse_count(arguments.count, "playwright"),
            arguments.working_directory,
        )
        return {"command": shard.command, "artifact": shard.artifact}
    if arguments.mode == "vitest-merge":
        vitest = find_binary("vitest", Path.cwd(), arguments.workspace)
        merged = plan_vitest_merge(arguments.test_command, arguments.blob_dir, arguments.working_directory, vitest)
        return {"command": merged.command, "pattern": merged.pattern}
    playwright = find_binary("playwright", Path.cwd(), arguments.workspace)
    merged = plan_playwright_merge(arguments.blob_dir, arguments.working_directory, playwright)
    return {"command": merged.command, "pattern": merged.pattern}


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
