"""Judge whether a staging deploy may start or an older commit's suite must finish first (PLAT-1076).

A staging deploy that lands while `e2e (staging)` runs replaces the environment under the suite,
so the suite proves nothing about either commit. With steady merges that happened to every suite
and no release was ever cut. This judges once and says whether to hold. staging-turn.yml asks
again after an Environment wait timer, so a held deploy keeps no runner. Deploys and suites then
alternate, and each finished suite is a verdict on one commit.

Only older commits hold a deploy, so two turns never hold each other. An older SPA deploy can
still be waiting for this very backend, when the backend run it needs was cancelled or failed, so
that one is let past. The turn is a courtesy, never a gate: on the last check, or when GitHub
refuses a read, the deploy goes ahead with a warning.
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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Protocol

E2E_CHECK = "e2e (staging)"
CHECK_APP = "github-actions"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
ANCESTORS = 99
MAX_CHECK_READS = 30
SUITE_START_SECONDS = 6 * 60
CLOCK_SLACK_SECONDS = 60
E2E_WORKFLOW = "e2e.yml"
SUITE_EVENTS = frozenset({"workflow_run", "workflow_dispatch"})
IDLE_CONCLUSIONS = frozenset({"skipped", "neutral"})
BACKEND_WAIT_JOB = "Wait for the backend deploy"
PULL_REQUEST_EVENTS = frozenset({"pull_request", "pull_request_target"})
REFUSALS = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND})
USER_AGENT = "webbpulse-staging-turn"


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
        status: The check status, such as in_progress or completed.
        changed_at: When the check opened or completed, whichever is later, in seconds since the epoch.
        url: The page of the run that published it.
    """

    status: str
    changed_at: float
    url: str


@dataclass(frozen=True)
class OwnDeploy:
    """The deploy asking for its turn.

    Attributes:
        run_id: Its run id.
        name: Its workflow name.
        sha: The commit it deploys.
    """

    run_id: int
    name: str
    sha: str


class Reader(Protocol):
    """Reads what the wait judges."""

    def ancestors(self) -> list[str]:
        """List the commits just before the deployed one, newest first."""
        ...

    def deploys(self) -> list[DeployRun]:
        """List the recent runs of the listed deploy workflows on staging."""
        ...

    def checks(self, sha: str) -> list[SuiteCheck]:
        """List the suite checks on one commit."""
        ...

    def suite_starting(self, since: float) -> bool:
        """Tell whether an e2e run started since a time has not finished."""
        ...

    def waits_for_backend(self, run_id: int) -> bool:
        """Tell whether an SPA deploy run is holding for a backend deploy right now."""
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


def needs_own_deploy(deploys: Sequence[DeployRun], own_name: str, commits: Sequence[str]) -> bool:
    """Tell whether an older commit's code of this deploy's own workflow never went live.

    Args:
        deploys: The recent deploy runs.
        own_name: The name of the workflow asking for its turn.
        commits: The older commit, then the commits before it, newest first.

    Returns:
        Whether the newest run of this workflow on the nearest of those commits that has one ended
        without success, so only a later run, such as this one, puts that code live.
    """
    for sha in commits:
        runs = [run for run in deploys if run.name == own_name and run.head_sha == sha and run.conclusion not in IDLE_CONCLUSIONS]
        if runs:
            last = max(runs, key=lambda run: run.run_id)
            return last.status == "completed" and last.conclusion != "success"
    return False


def verifiable_commits(ancestors: Sequence[str], deploys: Sequence[DeployRun]) -> list[str]:
    """Pick the older commits whose suite this deploy could still spoil.

    That is the newest commit with a landed deploy, and the commits after it that deploy nothing.
    A suite on anything older has already lost its environment, and a commit whose deploys all
    missed is never verified.

    Args:
        ancestors: The commits before the deployed one, newest first.
        deploys: The recent deploy runs.

    Returns:
        At most MAX_CHECK_READS commits, newest first, always with the newest landed one.
    """
    landed = {run.head_sha for run in deploys if run.conclusion == "success"}
    deploying = {run.head_sha for run in deploys if run.conclusion not in IDLE_CONCLUSIONS}
    found: list[str] = []
    for sha in ancestors:
        if sha in landed:
            return [*found[: MAX_CHECK_READS - 1], sha]
        if sha not in deploying:
            found.append(sha)
    return found[:MAX_CHECK_READS]


def find_hold(reader: Reader, own: OwnDeploy, now: float) -> str:
    """Decide whether an older commit is still being deployed or verified on staging.

    Args:
        reader: Reads the commits, deploys and checks.
        own: The deploy asking for its turn.
        now: The current time, in seconds since the epoch.

    Returns:
        Why the deploy has to wait, or an empty string when it may change staging.
    """
    ancestors = reader.ancestors()
    older = set(ancestors)
    listed = reader.deploys()
    if any(run.head_sha == own.sha and run.conclusion == "success" for run in listed):
        return ""
    deploys = [run for run in listed if run.run_id != own.run_id and run.head_sha in older]
    for run in deploys:
        if run.status != "completed":
            if needs_own_deploy(listed, own.name, ancestors[ancestors.index(run.head_sha) :]) and reader.waits_for_backend(run.run_id):
                continue
            return f"{run.name} run {run.run_id} is still deploying older commit {run.head_sha[:7]}."
    newest_check = 0.0
    for sha in verifiable_commits(ancestors, deploys):
        for check in reader.checks(sha):
            if check.status != "completed":
                return f"`{E2E_CHECK}` is verifying older commit {sha[:7]} ({check.url})."
            newest_check = max(newest_check, check.changed_at)
    landed = [run for run in deploys if run.conclusion == "success"]
    if landed:
        last = max(landed, key=lambda run: run.updated_at)
        starting = now - last.updated_at < SUITE_START_SECONDS
        if newest_check < last.updated_at and (starting or reader.suite_starting(last.updated_at - CLOCK_SLACK_SECONDS)):
            return f"{last.name} just deployed older commit {last.head_sha[:7]}, and its suite has not started yet."
    return ""


def judge(reader: Reader, own: OwnDeploy, now: float, *, last: bool) -> tuple[bool, str]:
    """Decide whether to hold the deploy, and say why.

    Args:
        reader: Reads the commits, deploys and checks.
        own: The deploy asking for its turn.
        now: The current time, in seconds since the epoch.
        last: Whether no later check follows, so the deploy goes ahead whatever this one finds.

    Returns:
        Whether to hold, and one line for the job log.
    """
    try:
        reason = find_hold(reader, own, now)
    except RefusedError as error:
        return False, f"::warning::GitHub refused a read ({error}), so this deploy goes ahead without knowing whether a suite is running."
    except ReadError as error:
        reason = f"GitHub did not answer: {error}"
    if not reason:
        return False, "No older commit is being deployed or verified, so this deploy may change staging."
    if last:
        return False, (
            "::warning::This was the last check and staging is still busy, so this deploy goes ahead. "
            f"A suite running now cannot vouch for its commit. Reason: {reason}"
        )
    return True, f"Held until the next check: {reason}"


class GitHubReader:
    """Reads the commits, deploys and checks through the REST API."""

    def __init__(self, api_url: str, repository: str, sha: str, workflows: Sequence[str], token: str) -> None:  # noqa: PLR0913, PLR0917
        """Point the reader at one deploy.

        Args:
            api_url: The REST API root, for example https://api.github.com.
            repository: The repository as owner/name.
            sha: The commit being deployed.
            workflows: The names of the deploy workflows the suite waits on.
            token: The job's GITHUB_TOKEN.
        """
        self.root = f"{api_url.rstrip('/')}/repos/{repository}"
        self.sha = sha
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

    def deploys(self) -> list[DeployRun]:
        """List the recent runs of the listed deploy workflows on staging.

        Each workflow is read on its own, so a busy branch's other runs never push a deploy off
        the page.

        Returns:
            Up to 100 runs of each workflow, or nothing when no workflow is listed.
        """
        if not self.workflows:
            return []
        runs: list[DeployRun] = []
        for workflow in self.entries("actions/workflows", "workflows", {"per_page": "100"}):
            if workflow.get("name") in self.workflows:
                runs.extend(self.runs_of(str(workflow.get("id")), str(workflow.get("name"))))
        return runs

    def runs_of(self, workflow_id: str, name: str) -> list[DeployRun]:
        """List the newest runs of one workflow on staging.

        Args:
            workflow_id: The workflow's id.
            name: The workflow's name.

        Returns:
            Its newest 100 runs, without those of pull requests.
        """
        runs: list[DeployRun] = []
        query = {"branch": "staging", "per_page": "100"}
        for entry in self.entries(f"actions/workflows/{workflow_id}/runs", "workflow_runs", query):
            run_id = entry.get("id")
            if not isinstance(run_id, int):
                continue
            if entry.get("event") in PULL_REQUEST_EVENTS:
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
            app = entry.get("app")
            if not isinstance(app, dict) or app.get("slug") != CHECK_APP:
                continue
            found.append(
                SuiteCheck(
                    status=str(entry.get("status") or ""),
                    changed_at=max(parse_timestamp(entry.get("started_at")), parse_timestamp(entry.get("completed_at"))),
                    url=str(entry.get("details_url") or entry.get("html_url") or ""),
                )
            )
        return found

    def suite_starting(self, since: float) -> bool:
        """Tell whether an e2e run started since a time has not finished.

        A dispatched suite opens its check only once it has a runner, so while runners are scarce
        the run is the first sign of it.

        Args:
            since: The earliest creation time that counts, in seconds since the epoch.

        Returns:
            Whether such a run is queued or running.
        """
        listed = self.entries(f"actions/workflows/{E2E_WORKFLOW}/runs", "workflow_runs", {"per_page": "50"})
        return any(
            entry.get("event") in SUITE_EVENTS
            and entry.get("status") != "completed"
            and parse_timestamp(entry.get("created_at")) >= since
            for entry in listed
        )

    def waits_for_backend(self, run_id: int) -> bool:
        """Tell whether an SPA deploy run is holding for a backend deploy right now.

        Args:
            run_id: The run.

        Returns:
            Whether its spa-deploy.yml backend wait job is running.
        """
        listed = self.entries(f"actions/runs/{run_id}/jobs", "jobs", {"per_page": "100"})
        return any(
            str(entry.get("name") or "").endswith(f" / {BACKEND_WAIT_JOB}") and entry.get("status") == "in_progress" for entry in listed
        )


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
    """Judge one turn from the command line and write `held` to GITHUB_OUTPUT.

    Args:
        argv: The arguments, or None for sys.argv.

    Returns:
        0 once judged, held or not; 1 on bad arguments.
    """
    parser = argparse.ArgumentParser(description="Hold a staging deploy until the suite on an older commit has finished.")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--workflow", default=os.environ.get("GITHUB_WORKFLOW", ""), help="The name of the workflow asking for its turn.")
    parser.add_argument("--workflows", required=True, help="JSON list of the deploy workflow names.")
    parser.add_argument("--last", action="store_true", help="No later check follows, so never hold.")
    arguments = parser.parse_args(argv)
    if not FULL_SHA.fullmatch(arguments.sha):
        print("::error::--sha must be a full lowercase commit sha.")
        return 1
    workflows = parse_workflows(arguments.workflows)
    if not workflows:
        print("::notice::This repository's e2e.yml names no deploy workflow, so only unfinished suite checks hold this deploy.")
    reader = GitHubReader(
        os.environ.get("GITHUB_API_URL", "https://api.github.com"),
        arguments.repository,
        arguments.sha,
        workflows,
        os.environ.get("GH_TOKEN", ""),
    )
    held, line = judge(reader, OwnDeploy(arguments.run_id, arguments.workflow, arguments.sha), time.time(), last=arguments.last)
    print(line)
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(f"held={'true' if held else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
