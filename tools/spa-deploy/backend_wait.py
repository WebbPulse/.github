"""Hold spa-deploy.yml until the backend deploy runs on the same commit and branch have finished.

The SPA must never go live ahead of the API it calls. Each named backend workflow is looked up
among the workflow runs for this commit on this branch. Its newest run must conclude success,
which means its own jobs, the Terraform wait and the /health smoke among them, all passed. A
workflow with no run for the commit had nothing to deploy, because its push path filter did not
match, so it is not waited on once the grace period after this run's creation has passed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

MINIMUM_POLL_SECONDS = 120
MAXIMUM_WAIT_MINUTES = 110
PASSING_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
USER_AGENT = "webbpulse-spa-deploy-backend-wait"

State = Literal["ready", "waiting", "failed"]
Payload = Mapping[str, object]
Fetcher = Callable[[], Payload]
Clock = Callable[[], float]
Sleeper = Callable[[float], None]
Logger = Callable[[str], None]


class FetchError(Exception):
    """The workflow runs could not be read and waiting longer will not fix it."""


class TransientFetchError(Exception):
    """The workflow runs could not be read this time; the next poll tries again."""


@dataclass(frozen=True)
class Run:
    """One workflow run on the commit.

    Attributes:
        run_id: The run's id.
        name: The workflow name.
        head_branch: The branch the run was triggered on.
        status: queued, in_progress, waiting, requested, pending or completed.
        conclusion: The conclusion once completed, otherwise empty.
        created_at: When the run was created, in seconds since the epoch.
        html_url: The run's page.
    """

    run_id: int
    name: str
    head_branch: str
    status: str
    conclusion: str
    created_at: float
    html_url: str


@dataclass(frozen=True)
class Assessment:
    """Where the backend deploys stand on one read.

    Attributes:
        state: ready when the SPA may deploy, waiting when a run is still going, failed when one did not pass.
        lines: One human readable line per backend workflow.
    """

    state: State
    lines: tuple[str, ...]


@dataclass(frozen=True)
class Settings:
    """The validated wait settings.

    Attributes:
        workflows: The backend workflow names, in the order given.
        wait_minutes: How long the wait may take before it fails.
        poll_seconds: Seconds between reads.
        grace_seconds: How long after this run's creation a missing backend run is still expected to appear.
    """

    workflows: tuple[str, ...]
    wait_minutes: int
    poll_seconds: int
    grace_seconds: int


def parse_workflows(text: str) -> tuple[str, ...]:
    """Split the backend-workflows input into workflow names.

    Args:
        text: Names separated by newlines.

    Returns:
        The stripped, non empty names, without duplicates, in the order given.
    """
    names: list[str] = []
    for line in text.splitlines():
        name = line.strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def validate(workflows: str, wait_minutes: str, poll_seconds: str, grace_seconds: str) -> Settings:
    """Check the inputs and turn them into settings.

    Args:
        workflows: The backend-workflows input.
        wait_minutes: The backend-wait-minutes input.
        poll_seconds: The backend-poll-seconds input.
        grace_seconds: The backend-grace-seconds input.

    Returns:
        The settings.

    Raises:
        ValueError: An input is out of range or not a whole number.
    """
    numbers: dict[str, int] = {}
    for label, raw in (
        ("backend-wait-minutes", wait_minutes),
        ("backend-poll-seconds", poll_seconds),
        ("backend-grace-seconds", grace_seconds),
    ):
        if not raw.strip().isdigit():
            message = f"{label} must be a whole number, got '{raw}'."
            raise ValueError(message)
        numbers[label] = int(raw.strip())
    names = parse_workflows(workflows)
    if not names:
        message = "backend-workflows names no workflow."
        raise ValueError(message)
    if not 1 <= numbers["backend-wait-minutes"] <= MAXIMUM_WAIT_MINUTES:
        message = f"backend-wait-minutes must be between 1 and {MAXIMUM_WAIT_MINUTES}, inside the wait job's timeout."
        raise ValueError(message)
    if numbers["backend-poll-seconds"] < MINIMUM_POLL_SECONDS:
        message = f"backend-poll-seconds must be at least {MINIMUM_POLL_SECONDS}, to keep within the shared REST budget (PLAT-318)."
        raise ValueError(message)
    return Settings(
        workflows=names,
        wait_minutes=numbers["backend-wait-minutes"],
        poll_seconds=numbers["backend-poll-seconds"],
        grace_seconds=numbers["backend-grace-seconds"],
    )


def parse_timestamp(value: object) -> float:
    """Read a GitHub ISO 8601 timestamp.

    Args:
        value: The timestamp, for example 2026-12-17T10:09:00Z.

    Returns:
        Seconds since the epoch, or 0 when the value is missing or malformed.
    """
    if not isinstance(value, str) or not value:
        return 0.0
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


def parse_runs(payload: Payload) -> list[Run]:
    """Read the runs out of a list-workflow-runs answer.

    Args:
        payload: The decoded JSON answer.

    Returns:
        The runs it lists; entries missing an id or a name are left out.
    """
    entries = payload.get("workflow_runs")
    if not isinstance(entries, list):
        return []
    runs: list[Run] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        run_id = entry.get("id")
        name = entry.get("name")
        if not isinstance(run_id, int) or not isinstance(name, str):
            continue
        runs.append(
            Run(
                run_id=run_id,
                name=name,
                head_branch=str(entry.get("head_branch") or ""),
                status=str(entry.get("status") or ""),
                conclusion=str(entry.get("conclusion") or ""),
                created_at=parse_timestamp(entry.get("created_at")),
                html_url=str(entry.get("html_url") or ""),
            )
        )
    return runs


def newest_runs(runs: Sequence[Run], workflows: Sequence[str], branch: str, own_run_id: int) -> dict[str, Run]:
    """Pick the newest run of each backend workflow on the branch.

    Args:
        runs: Every run on the commit.
        workflows: The backend workflow names.
        branch: The branch this SPA deploy runs on; runs on other branches never count.
        own_run_id: This SPA deploy's own run, which never counts.

    Returns:
        Each workflow name that has a run, mapped to its newest run.
    """
    newest: dict[str, Run] = {}
    for run in runs:
        if run.run_id == own_run_id or run.name not in workflows or run.head_branch != branch:
            continue
        current = newest.get(run.name)
        if current is None or (run.created_at, run.run_id) > (current.created_at, current.run_id):
            newest[run.name] = run
    return newest


def assess(runs: Sequence[Run], settings: Settings, branch: str, own_run_id: int, now: float) -> Assessment:
    """Decide whether the SPA may deploy, must keep waiting, or must fail.

    Args:
        runs: Every run on the commit.
        settings: The wait settings.
        branch: The branch this SPA deploy runs on.
        own_run_id: This SPA deploy's own run.
        now: The current time, in seconds since the epoch.

    Returns:
        The assessment, failed when any backend run did not pass, else waiting when any is still
        going or may yet appear, else ready.
    """
    own = next((run for run in runs if run.run_id == own_run_id), None)
    in_grace = own is not None and own.created_at > 0 and now - own.created_at < settings.grace_seconds
    newest = newest_runs(runs, settings.workflows, branch, own_run_id)
    states: list[State] = []
    lines: list[str] = []
    for name in settings.workflows:
        run = newest.get(name)
        if run is None and in_grace:
            states.append("waiting")
            lines.append(f"{name}: no run on {branch} for this commit yet; waiting out the grace period for it to appear.")
        elif run is None:
            states.append("ready")
            lines.append(f"{name}: no run on {branch} for this commit, so the backend had nothing to deploy.")
        elif run.status != "completed":
            states.append("waiting")
            lines.append(f"{name}: run {run.run_id} is {run.status} ({run.html_url}).")
        elif run.conclusion in PASSING_CONCLUSIONS:
            states.append("ready")
            lines.append(f"{name}: run {run.run_id} concluded {run.conclusion}, so the backend is live and its smoke passed.")
        else:
            states.append("failed")
            lines.append(f"{name}: run {run.run_id} concluded {run.conclusion or 'without a conclusion'} ({run.html_url}).")
    if "failed" in states:
        return Assessment("failed", tuple(lines))
    if "waiting" in states:
        return Assessment("waiting", tuple(lines))
    return Assessment("ready", tuple(lines))


def wait(
    fetch: Fetcher,
    settings: Settings,
    branch: str,
    own_run_id: int,
    *,
    clock: Clock = time.time,
    sleep: Sleeper = time.sleep,
    log: Logger = print,
) -> int:
    """Poll the runs on the commit until the backend deploys are done, one failed, or the wait runs out.

    Args:
        fetch: Reads the list-workflow-runs answer for the commit.
        settings: The wait settings.
        branch: The branch this SPA deploy runs on.
        own_run_id: This SPA deploy's own run.
        clock: Returns the current time in seconds since the epoch.
        sleep: Sleeps for the given seconds.
        log: Writes one line to the job log.

    Returns:
        0 when the SPA may deploy, 1 when it must not.
    """
    deadline = clock() + settings.wait_minutes * 60
    names = ", ".join(settings.workflows)
    log(f"Waiting up to {settings.wait_minutes} minutes for {names} on {branch}, reading every {settings.poll_seconds} seconds.")
    last: tuple[str, ...] = ()
    while True:
        try:
            assessment = assess(parse_runs(fetch()), settings, branch, own_run_id, clock())
        except FetchError as error:
            log(f"::error::{error} The SPA is not deployed.")
            return 1
        except TransientFetchError as error:
            assessment = Assessment("waiting", (f"the GitHub API, which answered {error}",))
        if assessment.lines != last:
            for line in assessment.lines:
                log(line)
            last = assessment.lines
        if assessment.state == "ready":
            log("The backend deploys for this commit are done, so the SPA deploys.")
            return 0
        if assessment.state == "failed":
            log(
                f"::error::A backend deploy for this commit did not pass, so the SPA is not deployed: it would call an API "
                f"that is not live. {' '.join(assessment.lines)} Fix and re-run the backend deploy, then re-run this one."
            )
            return 1
        if clock() + settings.poll_seconds > deadline:
            log(
                f"::error::Waited {settings.wait_minutes} minutes and the backend deploy for this commit is still not done, "
                f"so the SPA is not deployed. {' '.join(assessment.lines)} Re-run this workflow once it finishes."
            )
            return 1
        sleep(settings.poll_seconds)


def github_fetcher(api_url: str, repository: str, sha: str, token: str) -> Fetcher:
    """Build a fetcher for the workflow runs on one commit.

    Args:
        api_url: The REST API root, for example https://api.github.com.
        repository: owner/repo.
        sha: The commit.
        token: The job's GITHUB_TOKEN, which needs actions: read.

    Returns:
        A callable that reads and decodes the runs.
    """
    query = urllib.parse.urlencode({"head_sha": sha, "per_page": "100"})
    url = f"{api_url.rstrip('/')}/repos/{repository}/actions/runs?{query}"

    def fetch() -> Payload:
        """Read the runs once.

        Returns:
            The decoded JSON answer.

        Raises:
            FetchError: The token may not read the runs.
            TransientFetchError: The API failed or rate limited this read.
        """
        request = urllib.request.Request(  # noqa: S310
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": USER_AGENT,
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                decoded = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code in (401, 404) or (error.code == 403 and error.headers.get("x-ratelimit-remaining") != "0"):
                message = (
                    f"Reading the workflow runs of {repository} at {sha} answered HTTP {error.code}. The job that calls "
                    "spa-deploy.yml with backend-workflows must grant actions: read."
                )
                raise FetchError(message) from error
            message = f"HTTP {error.code}"
            raise TransientFetchError(message) from error
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            raise TransientFetchError(str(error)) from error
        if not isinstance(decoded, dict):
            message = "a body that is not a JSON object"
            raise TransientFetchError(message)
        return decoded

    return fetch


def main(argv: Sequence[str] | None = None) -> int:
    """Run the wait from the command line.

    Args:
        argv: The arguments, or None for sys.argv.

    Returns:
        The exit status.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--workflows", required=True)
    parser.add_argument("--wait-minutes", required=True)
    parser.add_argument("--poll-seconds", required=True)
    parser.add_argument("--grace-seconds", required=True)
    arguments = parser.parse_args(argv)
    try:
        settings = validate(arguments.workflows, arguments.wait_minutes, arguments.poll_seconds, arguments.grace_seconds)
    except ValueError as error:
        print(f"::error::{error}")
        return 1
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        print("::error::GH_TOKEN is empty, so the workflow runs cannot be read.")
        return 1
    fetch = github_fetcher(os.environ.get("GITHUB_API_URL", "https://api.github.com"), arguments.repository, arguments.sha, token)
    return wait(fetch, settings, arguments.branch, arguments.run_id)


if __name__ == "__main__":
    sys.exit(main())
