"""Hold a staging deploy until the suite verifying an older commit has finished (PLAT-1076).

A staging deploy that lands while `e2e (staging)` runs replaces the environment under the suite,
so the suite proves nothing about either commit. With steady merges that happened to every suite
and no release was ever cut. This wait runs just before a deploy changes staging and holds it
while an older commit is still being deployed or verified. Deploys and suites then alternate, and
each finished suite is a verdict on one commit.

Only older commits are waited on, so two waits never wait on each other. The wait is a courtesy,
never a gate: when it runs out, or GitHub cannot be read, the deploy goes ahead with a warning.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Protocol

E2E_CHECK = "e2e (staging)"
TURN_JOB = "Wait for the staging suite"
CHECK_APP = "github-actions"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
ANCESTORS = 10
POLL_SECONDS = 120
WAIT_SECONDS = 75 * 60
SUITE_START_SECONDS = 6 * 60
REFUSALS = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND})
USER_AGENT = "webbpulse-staging-turn"

Clock = Callable[[], float]
Sleeper = Callable[[float], None]
Logger = Callable[[str], None]


class ReadError(Exception):
    """GitHub did not answer a read, and may answer the next one."""


class RefusedError(Exception):
    """GitHub refused a read, and will refuse it again."""


@dataclass(frozen=True)
class DeployRun:
    """One run of a listed deploy workflow on staging.

    Attributes:
        run_id: The run's id.
        name: The workflow name.
        head_sha: The commit it deploys.
        status: The run status, such as queued, in_progress or completed.
        conclusion: The conclusion once completed, otherwise empty.
        updated_at: When the run last changed, in seconds since the epoch.
    """

    run_id: int
    name: str
    head_sha: str
    status: str
    conclusion: str
    updated_at: float


@dataclass(frozen=True)
class SuiteCheck:
    """One `e2e (staging)` check run on a commit.

    Attributes:
        check_id: The check run's id.
        status: The check status, such as in_progress or completed.
        changed_at: When the check opened or completed, whichever is later, in seconds since the epoch.
        url: The page of the run that published it.
    """

    check_id: int
    status: str
    changed_at: float
    url: str


@dataclass(frozen=True)
class Hold:
    """Why the deploy has to wait.

    Attributes:
        reason: One line for the job log.
        check_id: The unfinished suite check waited on, or None when the hold is not a check.
    """

    reason: str
    check_id: int | None = None


class Reader(Protocol):
    """Reads what the wait judges."""

    def ancestors(self) -> list[str]:
        """List the commits just before the deployed one, newest first."""
        ...

    def turn_taken(self) -> bool:
        """Tell whether an earlier job of this run already took the turn."""
        ...

    def deploys(self) -> list[DeployRun]:
        """List the recent runs of the listed deploy workflows on staging."""
        ...

    def checks(self, sha: str) -> list[SuiteCheck]:
        """List the suite checks on one commit."""
        ...

    def check_finished(self, check_id: int) -> bool:
        """Tell whether one suite check has completed."""
        ...


def parse_timestamp(value: object) -> float:
    """Read a GitHub ISO 8601 timestamp.

    Args:
        value: The timestamp, for example 2026-12-28T04:09:00Z.

    Returns:
        Seconds since the epoch, or 0 when the value is missing or malformed.
    """
    if not isinstance(value, str):
        return 0.0
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return 0.0
    return (moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)).timestamp()


def find_hold(reader: Reader, own_run_id: int, now: float) -> Hold | None:
    """Decide whether an older commit is still being deployed or verified on staging.

    Args:
        reader: Reads the commits, deploys and checks.
        own_run_id: The deploy run that is waiting.
        now: The current time, in seconds since the epoch.

    Returns:
        The reason to wait, or None when the deploy may change staging.
    """
    ancestors = reader.ancestors()
    older = set(ancestors)
    deploys = [run for run in reader.deploys() if run.run_id != own_run_id and run.head_sha in older]
    for run in deploys:
        if run.status != "completed":
            return Hold(f"{run.name} run {run.run_id} is still deploying older commit {run.head_sha[:7]}.")
    newest_check = 0.0
    for sha in ancestors:
        for check in reader.checks(sha):
            if check.status != "completed":
                return Hold(f"`{E2E_CHECK}` is verifying older commit {sha[:7]} ({check.url}).", check.check_id)
            newest_check = max(newest_check, check.changed_at)
    landed = [run for run in deploys if run.conclusion == "success"]
    if landed:
        last = max(landed, key=lambda run: run.updated_at)
        if newest_check < last.updated_at and now - last.updated_at < SUITE_START_SECONDS:
            return Hold(f"{last.name} just deployed older commit {last.head_sha[:7]}, and its suite has not started yet.")
    return None


def wait(
    reader: Reader,
    own_run_id: int,
    *,
    clock: Clock = time.time,
    sleep: Sleeper = time.sleep,
    log: Logger = print,
) -> bool:
    """Wait until no older commit is being deployed or verified, or the wait runs out.

    While one suite check is unfinished only that check is read, to spare the REST budget.

    Args:
        reader: Reads the commits, deploys and checks.
        own_run_id: The deploy run that is waiting.
        clock: Returns the current time in seconds since the epoch.
        sleep: Sleeps for the given seconds.
        log: Writes one line to the job log.

    Returns:
        True when staging was free, False when the deploy goes ahead without knowing that.
    """
    deadline = clock() + WAIT_SECONDS
    held: Hold | None = None
    reason = ""
    while True:
        try:
            if held is None and reader.turn_taken():
                log("An earlier job of this run already took the turn, so this one goes straight on.")
                return True
            if held is None or held.check_id is None or reader.check_finished(held.check_id):
                held = find_hold(reader, own_run_id, clock())
            if held is None:
                log("No older commit is being deployed or verified, so this deploy may change staging.")
                return True
            current = held.reason
        except RefusedError as error:
            log(f"::warning::GitHub refused a read ({error}), so this deploy goes ahead without knowing whether a suite is running.")
            return False
        except ReadError as error:
            current = f"GitHub did not answer: {error}"
        if current != reason:
            log(f"Waiting: {current}")
            reason = current
        if clock() + POLL_SECONDS > deadline:
            log(
                f"::warning::Waited {WAIT_SECONDS // 60} minutes and staging is still busy, so this deploy goes ahead. "
                f"A suite running now cannot vouch for its commit. Last reason: {reason}"
            )
            return False
        sleep(POLL_SECONDS)


class GitHubReader:
    """Reads the commits, deploys and checks through the REST API."""

    def __init__(self, api_url: str, repository: str, sha: str, run_id: int, workflows: Sequence[str], token: str) -> None:  # noqa: PLR0913, PLR0917
        """Point the reader at one deploy.

        Args:
            api_url: The REST API root, for example https://api.github.com.
            repository: The repository as owner/name.
            sha: The commit being deployed.
            run_id: The deploy run that is waiting.
            workflows: The names of the deploy workflows the suite waits on.
            token: The job's GITHUB_TOKEN.
        """
        self.root = f"{api_url.rstrip('/')}/repos/{repository}"
        self.sha = sha
        self.run_id = run_id
        self.workflows = frozenset(workflows)
        self.token = token

    def read(self, path: str, query: Mapping[str, str] | None = None) -> object:
        """Read one REST answer.

        Args:
            path: The path under the repository.
            query: The query parameters.

        Returns:
            The decoded JSON.

        Raises:
            RefusedError: The token may not read this, or it does not exist.
            ReadError: GitHub failed, rate limited the read or answered something that is not JSON.
        """
        url = f"{self.root}/{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        request = urllib.request.Request(  # noqa: S310
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "User-Agent": USER_AGENT,
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            message = f"HTTP {error.code} for {path}"
            limited = error.headers.get("x-ratelimit-remaining") == "0" or error.headers.get("retry-after") is not None
            if error.code in REFUSALS and not limited:
                raise RefusedError(message) from error
            raise ReadError(message) from error
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            message = f"{error} for {path}"
            raise ReadError(message) from error

    def entries(self, path: str, key: str, query: Mapping[str, str]) -> list[dict[str, object]]:
        """Read the objects of one list answer.

        Args:
            path: The path under the repository.
            key: The field that holds the list, or empty when the answer is the list.
            query: The query parameters.

        Returns:
            The objects listed.

        Raises:
            ReadError: The answer holds no such list.
        """
        answer = self.read(path, query)
        listed = answer.get(key) if key and isinstance(answer, dict) else answer
        if not isinstance(listed, list):
            message = f"no list in the answer for {path}"
            raise ReadError(message)
        return [entry for entry in listed if isinstance(entry, dict)]

    def ancestors(self) -> list[str]:
        """List the commits just before the deployed one, newest first.

        Returns:
            Up to ANCESTORS full commit shas.
        """
        listed = self.entries("commits", "", {"sha": self.sha, "per_page": str(ANCESTORS + 1)})
        shas = [str(entry.get("sha")) for entry in listed]
        return [sha for sha in shas if sha != self.sha and FULL_SHA.fullmatch(sha)]

    def turn_taken(self) -> bool:
        """Tell whether an earlier job of this run already took the turn.

        Returns:
            True when a turn job of this run has succeeded.
        """
        jobs = self.entries(f"actions/runs/{self.run_id}/jobs", "jobs", {"per_page": "100"})
        return any(str(job.get("name")).endswith(TURN_JOB) and job.get("conclusion") == "success" for job in jobs)

    def deploys(self) -> list[DeployRun]:
        """List the recent runs of the listed deploy workflows on staging.

        Returns:
            The runs, or nothing when no workflow is listed.
        """
        if not self.workflows:
            return []
        runs: list[DeployRun] = []
        for entry in self.entries("actions/runs", "workflow_runs", {"branch": "staging", "per_page": "100"}):
            run_id = entry.get("id")
            name = entry.get("name")
            if not isinstance(run_id, int) or not isinstance(name, str) or name not in self.workflows:
                continue
            runs.append(
                DeployRun(
                    run_id=run_id,
                    name=name,
                    head_sha=str(entry.get("head_sha") or ""),
                    status=str(entry.get("status") or ""),
                    conclusion=str(entry.get("conclusion") or ""),
                    updated_at=parse_timestamp(entry.get("updated_at")),
                )
            )
        return runs

    def checks(self, sha: str) -> list[SuiteCheck]:
        """List the suite checks GitHub Actions published on one commit.

        Args:
            sha: The commit.

        Returns:
            Every such check run, finished or not.
        """
        found: list[SuiteCheck] = []
        query = {"check_name": E2E_CHECK, "filter": "all", "per_page": "100"}
        for entry in self.entries(f"commits/{sha}/check-runs", "check_runs", query):
            check_id = entry.get("id")
            app = entry.get("app")
            if not isinstance(check_id, int) or not isinstance(app, dict) or app.get("slug") != CHECK_APP:
                continue
            found.append(
                SuiteCheck(
                    check_id=check_id,
                    status=str(entry.get("status") or ""),
                    changed_at=max(parse_timestamp(entry.get("started_at")), parse_timestamp(entry.get("completed_at"))),
                    url=str(entry.get("details_url") or entry.get("html_url") or ""),
                )
            )
        return found

    def check_finished(self, check_id: int) -> bool:
        """Tell whether one suite check has completed.

        Args:
            check_id: The check run's id.

        Returns:
            True once its status is completed.
        """
        answer = self.read(f"check-runs/{check_id}")
        return isinstance(answer, dict) and answer.get("status") == "completed"


def parse_workflows(text: str) -> tuple[str, ...]:
    """Read the JSON list of deploy workflow names.

    Args:
        text: The list, as the caller's e2e workflow declares it in its workflow_run trigger.

    Returns:
        The names, or nothing when the text is not a list of names.
    """
    try:
        names = json.loads(text or "[]")
    except ValueError:
        return ()
    return tuple(name for name in names if isinstance(name, str)) if isinstance(names, list) else ()


def main(argv: Sequence[str] | None = None) -> int:
    """Run the wait from the command line.

    Args:
        argv: The arguments, or None for sys.argv.

    Returns:
        0 whenever the deploy may go ahead, which includes a wait that ran out; 1 on bad arguments.
    """
    parser = argparse.ArgumentParser(description="Hold a staging deploy until the suite on an older commit has finished.")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--workflows", required=True, help="JSON list of the deploy workflow names.")
    arguments = parser.parse_args(argv)
    if not FULL_SHA.fullmatch(arguments.sha):
        print("::error::--sha must be a full lowercase commit sha.")
        return 1
    workflows = parse_workflows(arguments.workflows)
    if not workflows:
        print("::notice::This repository's e2e.yml names no deploy workflow, so only unfinished suite checks are waited on.")
    reader = GitHubReader(
        os.environ.get("GITHUB_API_URL", "https://api.github.com"),
        arguments.repository,
        arguments.sha,
        arguments.run_id,
        workflows,
        os.environ.get("GH_TOKEN", ""),
    )
    wait(reader, arguments.run_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
