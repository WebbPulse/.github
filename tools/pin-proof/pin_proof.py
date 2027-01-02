"""Show which WebbPulse/.github commit every level of a finished workflow run used.

A caller that pins WebbPulse/.github to a commit must get that commit all the way down: in
the reusable workflows it calls, in the workflows those call, and in the composite actions
and tools their jobs check out. This tool reads a finished run and compares each level with
the pinned commit:

- the run's `referenced_workflows`, which covers every called and nested workflow
- `Uses:` in each job log, the workflow the job was defined in
- `Download action repository` in each job log, an action named directly by a caller
- each checkout of WebbPulse/.github in a job log, where the composite actions and tools
  named by a local path come from; the commit is the one git reports after the checkout

A level passes only when the commit it was named by and the commit it resolved to are both
the pinned one, so a tag that happens to point at the pinned commit still fails.

It reads through a `gh` compatible command and changes nothing. It prints a Markdown table.
The exit status is 0 when every level used the pinned commit, 1 when one did not or the run
used WebbPulse/.github nowhere, and 2 when the run could not be read or has not finished.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, cast

if TYPE_CHECKING:
    from collections.abc import Sequence

SHARED = "WebbPulse/.github"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
TIMESTAMP = re.compile(r"^\ufeff?\S+Z ")
USES = re.compile(
    rf"Uses: {re.escape(SHARED)}/(?P<path>[^@\s]+)@(?P<ref>\S+)(?: \((?P<sha>[0-9a-f]{{40}})\))?"
)
DOWNLOAD = re.compile(
    rf"Download action repository '{re.escape(SHARED)}@(?P<ref>[^']+)' \(SHA:(?P<sha>[0-9a-f]{{40}})\)"
)
SYNC = re.compile(r"Syncing repository: (?P<repository>\S+)")
CHECKOUT_REF = re.compile(r"  ref: (?P<ref>\S+)")
CHECKOUT_LOG = re.compile(r"\[command\]\S*git log -1 --format=%H")
STEP_START = re.compile(r"##\[group\]Run ")
UNRESOLVED = "unresolved"


class ProofError(RuntimeError):
    """The run could not be read."""


@dataclass(frozen=True)
class Job:
    """One job of a run.

    Attributes:
        id: The job id.
        name: The job name.
        conclusion: How it ended.
        ran: Whether a runner took it. A job reported through the API has none and no log.
    """

    id: int
    name: str
    conclusion: str
    ran: bool


@dataclass(frozen=True)
class Level:
    """One place where a run used WebbPulse/.github.

    Attributes:
        where: The run or the job that used it.
        what: What was used.
        ref: The ref it was named by.
        sha: The commit it resolved to, or `unresolved`.
    """

    where: str
    what: str
    ref: str
    sha: str

    def matches(self, pin: str) -> bool:
        """Tell whether this level was named by, and resolved to, the pinned commit.

        Args:
            pin: The pinned commit.

        Returns:
            True when both are the pinned commit.
        """
        return self.ref == pin and self.sha == pin


class RunReader(Protocol):
    """The reads this tool makes."""

    def workflows(self, repository: str, run_id: int) -> list[Level]:
        """Read the shared workflows a finished run referenced.

        Args:
            repository: The repository as owner/name.
            run_id: The run.

        Returns:
            One level per referenced workflow of WebbPulse/.github.

        Raises:
            ProofError: When the run cannot be read or has not finished.
        """
        ...

    def jobs(self, repository: str, run_id: int) -> list[Job]:
        """List the jobs of a run's latest attempt.

        Args:
            repository: The repository as owner/name.
            run_id: The run.

        Returns:
            The jobs.

        Raises:
            ProofError: When the jobs cannot be read.
        """
        ...

    def log(self, repository: str, job_id: int) -> str:
        """Read one job's log.

        Args:
            repository: The repository as owner/name.
            job_id: The job.

        Returns:
            The log.

        Raises:
            ProofError: When the log cannot be read.
        """
        ...


def parse_run(text: str) -> list[Level]:
    """Read the shared workflows from a workflow run's API answer.

    Args:
        text: The JSON body of the run.

    Returns:
        One level per referenced workflow of WebbPulse/.github.

    Raises:
        ProofError: When the body is not a finished run.
    """
    try:
        run: object = json.loads(text)
    except ValueError as error:
        message = "the run is not valid JSON"
        raise ProofError(message) from error
    if not isinstance(run, dict) or run.get("status") != "completed":
        message = "the run has not finished"
        raise ProofError(message)
    references: object = run.get("referenced_workflows")
    if not isinstance(references, list):
        message = "the run has no referenced_workflows list"
        raise ProofError(message)
    levels: list[Level] = []
    for reference in cast("list[dict[str, object]]", references):
        path, _, named = str(reference.get("path", "")).partition("@")
        if not path.startswith(f"{SHARED}/"):
            continue
        ref = str(reference.get("ref") or named)
        sha = str(reference.get("sha") or UNRESOLVED)
        levels.append(Level("run", path.removeprefix(f"{SHARED}/"), ref, sha))
    return levels


def parse_log(job: str, text: str) -> list[Level]:
    """Read every use of WebbPulse/.github from one job log.

    Args:
        job: The job name.
        text: The log.

    Returns:
        The levels in log order.
    """
    levels: list[Level] = []
    checkout_ref = ""
    pending: str | None = None
    expect_sha = False
    for raw in [*text.splitlines(), "##[group]Run end of log"]:
        line = TIMESTAMP.sub("", raw)
        if expect_sha and pending is not None:
            sha = line.strip().strip("'")
            resolved = sha if FULL_SHA.fullmatch(sha) else UNRESOLVED
            levels.append(Level(job, "checkout", pending, resolved))
            pending, expect_sha = None, False
        if STEP_START.match(line):
            if pending is not None:
                levels.append(Level(job, "checkout", pending, UNRESOLVED))
            checkout_ref, pending = "", None
        elif match := USES.fullmatch(line):
            levels.append(
                Level(job, match["path"], match["ref"], match["sha"] or match["ref"])
            )
        elif match := DOWNLOAD.fullmatch(line):
            levels.append(Level(job, "action", match["ref"], match["sha"]))
        elif match := CHECKOUT_REF.fullmatch(line):
            checkout_ref = match["ref"]
        elif match := SYNC.fullmatch(line):
            pending = (
                (checkout_ref or "default branch")
                if match["repository"] == SHARED
                else None
            )
        elif pending is not None and CHECKOUT_LOG.fullmatch(line):
            expect_sha = True
    return levels


class GhReader:
    """Read runs through a `gh` compatible command."""

    def __init__(self, command: str) -> None:
        """Keep the command.

        Args:
            command: The executable, such as webbpulse-gh.
        """
        self._command = command

    def workflows(self, repository: str, run_id: int) -> list[Level]:
        """Read the shared workflows a finished run referenced.

        Args:
            repository: The repository as owner/name.
            run_id: The run.

        Returns:
            One level per referenced workflow of WebbPulse/.github.

        Raises:
            ProofError: When the run cannot be read or has not finished.
        """
        return parse_run(self._api(f"repos/{repository}/actions/runs/{run_id}"))

    def jobs(self, repository: str, run_id: int) -> list[Job]:
        """List the jobs of a run's latest attempt.

        Args:
            repository: The repository as owner/name.
            run_id: The run.

        Returns:
            The jobs.

        Raises:
            ProofError: When the jobs cannot be read.
        """
        text = self._api(
            f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=100",
            "--paginate",
            "--jq",
            ".jobs[] | {id, name, conclusion, ran: ((.runner_id // 0) > 0 or (.steps | length) > 0)}",
        )
        try:
            rows = [json.loads(line) for line in text.splitlines() if line]
            return [
                Job(
                    int(row["id"]),
                    str(row["name"]),
                    str(row["conclusion"]),
                    row["ran"] is True,
                )
                for row in rows
            ]
        except (ValueError, KeyError, TypeError) as error:
            message = "the job listing is malformed"
            raise ProofError(message) from error

    def log(self, repository: str, job_id: int) -> str:
        """Read one job's log.

        Args:
            repository: The repository as owner/name.
            job_id: The job.

        Returns:
            The log.

        Raises:
            ProofError: When the log cannot be read.
        """
        return self._api(
            f"repos/{repository}/actions/jobs/{job_id}/logs", "--allow-escape-sequences"
        )

    def _api(self, path: str, *flags: str) -> str:
        """Send one GET request.

        Args:
            path: The API path.
            *flags: Extra `gh api` flags.

        Returns:
            The body.

        Raises:
            ProofError: When the command is missing or fails.
        """
        try:
            result = subprocess.run(  # noqa: S603
                [self._command, "api", "--method", "GET", path, *flags],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except OSError as error:
            message = f"{self._command} could not be run: {error}"
            raise ProofError(message) from error
        if result.returncode != 0:
            message = f"GET {path} failed: {result.stderr.strip()}"
            raise ProofError(message)
        return result.stdout


def collect(reader: RunReader, repository: str, run_id: int) -> list[Level]:
    """Gather every level of a run, from the run itself down to its job logs.

    Args:
        reader: Where to read the run.
        repository: The repository as owner/name.
        run_id: The run.

    Returns:
        The distinct levels in the order they were found.

    Raises:
        ProofError: When any part of the run cannot be read.
    """
    levels = reader.workflows(repository, run_id)
    for job in reader.jobs(repository, run_id):
        if job.ran and job.conclusion != "skipped":
            levels.extend(parse_log(job.name, reader.log(repository, job.id)))
    return list(dict.fromkeys(levels))


def render(levels: Sequence[Level], pin: str) -> str:
    """Render the levels as a Markdown table.

    Args:
        levels: The levels.
        pin: The pinned commit.

    Returns:
        The table.
    """
    rows = [
        "| Where | What | Named by | Resolved to | Pinned |",
        "|---|---|---|---|---|",
    ]
    for level in levels:
        where = level.where.replace("|", "\\|")
        verdict = "yes" if level.matches(pin) else "**no**"
        rows.append(
            f"| {where} | `{level.what}` | `{level.ref}` | `{level.sha}` | {verdict} |"
        )
    return "\n".join(rows)


def main(argv: Sequence[str] | None = None, reader: RunReader | None = None) -> int:
    """Prove or refute that a run used one commit of WebbPulse/.github throughout.

    Args:
        argv: The arguments, or None for the process's own.
        reader: Where to read the run, or None for the `--gh` command.

    Returns:
        The exit status described in the module docstring.
    """
    parser = argparse.ArgumentParser(description="Prove a run's WebbPulse/.github pin.")
    parser.add_argument("--repository", required=True, help="owner/name of the caller")
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--pin", required=True, help="full commit SHA the caller pins")
    parser.add_argument("--gh", default="webbpulse-gh", help="gh compatible command")
    args = parser.parse_args(argv)
    repository: str = args.repository
    run_id: int = args.run_id
    pin: str = args.pin
    if FULL_SHA.fullmatch(pin) is None:
        parser.error("--pin must be a full 40 character commit SHA")
    try:
        levels = collect(reader or GhReader(args.gh), repository, run_id)
    except ProofError as error:
        print(
            f"Run {run_id} of {repository} could not be read: {error}", file=sys.stderr
        )
        return 2
    if not levels:
        print(f"Run {run_id} of {repository} never used {SHARED}.")
        return 1
    failed = sum(not level.matches(pin) for level in levels)
    print(render(levels, pin))
    print(
        f"\nRun {run_id} of {repository}: {len(levels) - failed} of {len(levels)} levels used `{pin}`."
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
