"""Hold a deploy or an e2e suite until the Terraform runs on the same commit have finished.

The WebbPulse Terraform control plane reports every run it starts for a push through its GitHub
App: a `webbpulse-terraform` aggregate check run on each commit it ingests, and one
`webbpulse-terraform/<workspace>` check run for each workspace that ran. Reading those needs only
the job's own token, never a control plane credential.

A suite and a deploy differ in one place. A suite must not test an environment it knows nothing
about, so it keeps waiting while the plane has not reported on the commit. A deploy treats a
commit the plane stayed silent on as one without a Terraform change, so it is held up for seconds.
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
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Literal, cast, get_args

PLANE_CHECK = "webbpulse-terraform"
PASSING_CONCLUSIONS = frozenset({"success", "neutral"})
HELD_CONCLUSION = "action_required"
UNCHANGED_TITLES = frozenset({"Planned and finished", "Run discarded"})
PERMISSION_STATUSES = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND})
REFUSALS_BEFORE_GIVING_UP = 3
HISTORY_COMMITS = 10
GRACE_POLL_SECONDS = 5
MAXIMUM_DEPLOY_WAIT_MINUTES = 60
REQUEST_TIMEOUT_SECONDS = 30
USER_AGENT = "webbpulse-terraform-wait"

Waiter = Literal["deploy", "suite"]
Result = Literal["skipped", "unchanged", "applied", "failed", "held", "timeout", "unreadable"]
History = Literal["seen", "unseen", "unknown"]
Fetcher = Callable[[str], object]
Clock = Callable[[], float]
Sleeper = Callable[[float], None]

PROBE_RESULTS: frozenset[Result] = frozenset({"applied", "failed", "timeout", "unreadable"})


class ReadError(Exception):
    """GitHub did not answer a read.

    Attributes:
        status: The HTTP status, or 0 when there was no answer at all.
    """

    def __init__(self, status: int) -> None:
        """Record the status of the refused read.

        Args:
            status: The HTTP status, or 0 when there was no answer at all.
        """
        super().__init__(f"HTTP {status}" if status else "no answer")
        self.status = status


@dataclass(frozen=True)
class Settings:
    """The validated inputs of one wait.

    Attributes:
        repository: The owner/name repository holding the commit.
        sha: The commit whose runs are waited on.
        workspaces: The workspace names, in the order given.
        waiter: Whether a deploy or a suite is held back.
        enforce: Whether a run that did not apply fails the step.
        settle_seconds: Seconds that must pass after the newest apply finished.
        timeout_minutes: How long the wait may take.
        poll_seconds: Seconds between reads.
        grace_seconds: How long the plane has to report on the commit.
    """

    repository: str
    sha: str
    workspaces: tuple[str, ...]
    waiter: Waiter
    enforce: bool
    settle_seconds: int
    timeout_minutes: int
    poll_seconds: int
    grace_seconds: int

    @property
    def names(self) -> str:
        """Return the workspace names for a message.

        Returns:
            The names, separated by spaces.
        """
        return " ".join(self.workspaces)


@dataclass(frozen=True)
class CheckRun:
    """The newest check run of one name on the commit.

    Attributes:
        status: The check run status.
        conclusion: The conclusion once completed, otherwise empty.
        completed_at: When it completed, in seconds since the epoch, otherwise 0.
        title: The title the plane wrote, such as Applied.
        url: The run's page on the control plane, or empty.
    """

    status: str
    conclusion: str
    completed_at: float
    title: str
    url: str

    @property
    def link(self) -> str:
        """Return the sentence that names the run.

        Returns:
            The sentence with a leading space, or empty without a URL.
        """
        return f" Run: {self.url}." if self.url else ""


@dataclass(frozen=True)
class Observation:
    """What one read of the commit's check runs found.

    Attributes:
        waiting: What the wait is still waiting on, or empty when nothing is active.
        link: The sentence naming the run it waits on, or empty.
        missing: Whether the plane has not reported on the commit.
        refused: The HTTP status of a refused read, or None when every read was answered.
        held: The message for a run held for confirmation, or empty.
        report: One line for each finished workspace.
        failures: One message for each run that did not apply.
        latest_done: When the newest finished run completed, or 0 when none ran.
        applied: Whether a run changed the environment.
    """

    waiting: str = ""
    link: str = ""
    missing: bool = False
    refused: int | None = None
    held: str = ""
    report: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    latest_done: float = 0.0
    applied: bool = False


def flat(value: object) -> str:
    """Return API text on one line, so it can never start a workflow command of its own.

    Args:
        value: A value from an API answer.

    Returns:
        The text with every run of whitespace collapsed, or empty when it is not text.
    """
    return " ".join(value.split()) if isinstance(value, str) else ""


def annotate(level: Literal["error", "warning", "notice"], message: str) -> None:
    """Print a workflow annotation.

    Args:
        level: The annotation level.
        message: The message.
    """
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level}::{escaped}", flush=True)


def parse_timestamp(value: object) -> float:
    """Read a GitHub ISO 8601 timestamp.

    Args:
        value: The timestamp, for example 2026-12-17T10:09:00Z.

    Returns:
        Seconds since the epoch, or 0 when the value is missing or malformed.
    """
    if not isinstance(value, str):
        return 0.0
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return 0.0
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


def parse_workspaces(text: str) -> tuple[str, ...]:
    """Split the terraform-workspaces input into names.

    Args:
        text: Names separated by commas or newlines.

    Returns:
        The stripped, non empty names, in the order given.
    """
    return tuple(name for name in (part.strip() for part in text.replace("\n", ",").split(",")) if name)


def plane_runs(payload: object) -> list[dict[str, object]]:
    """Keep the check runs the plane's own App published.

    Args:
        payload: A check runs listing.

    Returns:
        The check runs whose app is the plane, oldest first.
    """
    entries = payload.get("check_runs") if isinstance(payload, dict) else None
    runs: list[dict[str, object]] = []
    for entry in entries if isinstance(entries, list) else []:
        app = entry.get("app") if isinstance(entry, dict) else None
        if isinstance(app, dict) and app.get("slug") == PLANE_CHECK:
            runs.append(cast("dict[str, object]", entry))

    def age(run: dict[str, object]) -> tuple[str, int]:
        """Return the key that orders check runs by start, then id."""
        identifier = run.get("id")
        return flat(run.get("started_at")), identifier if isinstance(identifier, int) else 0

    return sorted(runs, key=age)


def checks_path(repository: str, sha: str, name: str) -> str:
    """Return the API path listing one check name's runs on a commit.

    Args:
        repository: The owner/name repository.
        sha: The commit.
        name: The check run name.

    Returns:
        The path with its query string.
    """
    encoded = urllib.parse.quote(name, safe="")
    return f"repos/{repository}/commits/{sha}/check-runs?check_name={encoded}&filter=all&per_page=100"


def newest_check(settings: Settings, name: str, fetch: Fetcher) -> CheckRun | None:
    """Read the newest check run of one name on the commit.

    Args:
        settings: The wait settings.
        name: The check run name.
        fetch: Reads an API path.

    Returns:
        The check run, or None when the plane published none of that name.

    Raises:
        ReadError: GitHub did not answer.
    """
    runs = plane_runs(fetch(checks_path(settings.repository, settings.sha, name)))
    if not runs:
        return None
    newest = runs[-1]
    output = newest.get("output")
    return CheckRun(
        status=flat(newest.get("status")),
        conclusion=flat(newest.get("conclusion")),
        completed_at=parse_timestamp(newest.get("completed_at")),
        title=flat(output.get("title")) if isinstance(output, dict) else "",
        url=flat(newest.get("details_url")),
    )


def plane_history(settings: Settings, fetch: Fetcher) -> History:
    """Tell whether the plane ever reported on the commits before this one.

    Args:
        settings: The wait settings.
        fetch: Reads an API path.

    Returns:
        seen or unseen, or unknown when there is no earlier commit or a read was refused.
    """
    try:
        path = f"repos/{settings.repository}/commits?sha={settings.sha}&per_page={HISTORY_COMMITS + 1}"
        listing = fetch(path)
        parents = [flat(entry.get("sha")) for entry in listing[1:]] if isinstance(listing, list) else []
        for parent in parents:
            if plane_runs(fetch(checks_path(settings.repository, parent, PLANE_CHECK))):
                return "seen"
    except ReadError:
        return "unknown"
    return "unseen" if parents else "unknown"


def observe(settings: Settings, fetch: Fetcher) -> Observation:
    """Read the state of every named workspace on the commit once.

    Args:
        settings: The wait settings.
        fetch: Reads an API path.

    Returns:
        What the read found. It stops at the first workspace still active or held.
    """
    name = PLANE_CHECK
    report: list[str] = []
    failures: list[str] = []
    latest_done = 0.0
    applied = False
    try:
        if newest_check(settings, PLANE_CHECK, fetch) is None:
            return Observation(
                waiting=f"the plane to report on this commit: there is no {PLANE_CHECK} check run on it yet",
                missing=True,
            )
        for workspace in settings.workspaces:
            name = f"{PLANE_CHECK}/{workspace}"
            run = newest_check(settings, name, fetch)
            if run is None:
                report.append(f"{workspace}: no run on this commit.")
                continue
            if run.status != "completed":
                return Observation(waiting=f"{workspace}, whose run is {run.status} ({run.title})", link=run.link)
            if run.conclusion == HELD_CONCLUSION:
                return Observation(
                    held=f"The run on {workspace} at {settings.sha} is held for confirmation ({run.title}). Every"
                    " WebbPulse Terraform workspace auto-applies and the plan on the pull request is the only gate, so"
                    f" a held run means {workspace} is not set to auto-apply. Set auto-apply on it in"
                    f" WebbPulse-Platform, discard the held run, then re-run this job.{run.link}"
                )
            latest_done = max(latest_done, run.completed_at)
            report.append(f"{workspace}: {run.conclusion} ({run.title}).")
            if run.conclusion not in PASSING_CONCLUSIONS:
                failures.append(
                    f"The run on {workspace} ended {run.conclusion} ({run.title}) at {settings.sha}, so the"
                    f" environment does not hold this commit.{run.link}"
                )
            elif run.title not in UNCHANGED_TITLES:
                applied = True
    except ReadError as error:
        return Observation(
            waiting=f"the GitHub API, which refused the {name} check run read ({error})", refused=error.status
        )
    return Observation(report=tuple(report), failures=tuple(failures), latest_done=latest_done, applied=applied)


def fall_short(settings: Settings, messages: Sequence[str], result: Result) -> tuple[int, Result]:
    """Report a wait that did not end with the commit applied.

    Args:
        settings: The wait settings.
        messages: What went wrong, one annotation each.
        result: The result to report.

    Returns:
        The exit code, 1 only when the wait is enforced, and the result.
    """
    for message in messages:
        if settings.enforce:
            annotate("error", f"{message} The {settings.waiter} did not start.")
        else:
            annotate("warning", f"{message} The {settings.waiter} continues, because this wait is report-only.")
    return (1 if settings.enforce else 0), result


def settle(settings: Settings, latest_done: float, clock: Clock, sleeper: Sleeper) -> None:
    """Wait out what is left of the settle window after the newest run.

    Args:
        settings: The wait settings.
        latest_done: When the newest run completed.
        clock: Returns the time in seconds since the epoch.
        sleeper: Waits a number of seconds.
    """
    remaining = min(settings.settle_seconds, int(settings.settle_seconds - (clock() - latest_done)))
    if remaining > 0:
        print(
            f"The newest run finished {settings.settle_seconds - remaining} seconds ago; settling for"
            f" {remaining} more seconds.",
            flush=True,
        )
        sleeper(remaining)
        return
    print(
        f"The newest run finished over {settings.settle_seconds} seconds ago, so the settle window has already passed."
    )


def finish(settings: Settings, seen: Observation, clock: Clock, sleeper: Sleeper) -> tuple[int, Result]:
    """Judge the runs once none is active.

    Args:
        settings: The wait settings.
        seen: The last read.
        clock: Returns the time in seconds since the epoch.
        sleeper: Waits a number of seconds.

    Returns:
        The exit code and the result.
    """
    for line in seen.report:
        print(line)
    if seen.failures:
        return fall_short(settings, seen.failures, "failed")
    if not seen.latest_done:
        print("No named workspace ran on this commit, so no settle window applies.")
        return 0, "unchanged"
    if settings.waiter == "deploy" and not seen.applied:
        print("No run changed the environment, so no settle window applies.")
        return 0, "unchanged"
    settle(settings, seen.latest_done, clock, sleeper)
    return 0, "applied" if seen.applied else "unchanged"


def wait(settings: Settings, fetch: Fetcher, clock: Clock, sleeper: Sleeper) -> tuple[int, Result]:
    """Wait for the named workspaces' runs on the commit.

    Args:
        settings: The wait settings.
        fetch: Reads an API path.
        clock: Returns the time in seconds since the epoch.
        sleeper: Waits a number of seconds.

    Returns:
        The exit code and the result.
    """
    if not settings.workspaces:
        print("terraform-workspaces names no workspace, so there is nothing to wait for.")
        return 0, "skipped"
    if settings.workspaces == ("none",):
        annotate(
            "notice",
            f"terraform-workspaces is none: the caller declares that {settings.repository} has no control-plane"
            f" workspace for this environment yet, so the {settings.waiter} starts without waiting on the plane.",
        )
        return 0, "skipped"

    print(
        f"Waiting for runs on {settings.names} at {settings.sha}, for up to {settings.timeout_minutes} minutes.",
        flush=True,
    )
    started = clock()
    deadline = started + settings.timeout_minutes * 60
    last_waiting = ""
    history: History | None = None
    refusals = 0
    while True:
        seen = observe(settings, fetch)
        if seen.held:
            return fall_short(settings, [seen.held], "held")
        if not seen.waiting:
            return finish(settings, seen, clock, sleeper)

        pause = float(settings.poll_seconds)
        if seen.missing and settings.waiter == "deploy":
            grace_left = settings.grace_seconds - (clock() - started)
            if grace_left <= 0:
                annotate(
                    "notice",
                    f"The control plane reported nothing on {settings.sha} within {settings.grace_seconds} seconds, so"
                    f" this commit is taken to have no Terraform change on {settings.names}.",
                )
                return 0, "unchanged"
            pause = min(pause, GRACE_POLL_SECONDS, grace_left)
        elif seen.missing:
            history = history or plane_history(settings, fetch)
            if history == "unseen" and clock() - started >= settings.grace_seconds:
                annotate(
                    "error",
                    f"No control-plane workspace is wired for {settings.repository} ({settings.names}): the plane has"
                    f" not reported on {settings.sha} or on any of the {HISTORY_COMMITS} commits before it."
                    " WebbPulse-Platform declares the workspaces; wire one there, or pass terraform-workspaces: none"
                    f" until it exists. The {settings.waiter} did not start.",
                )
                return 1, "unreadable"

        refusals = refusals + 1 if seen.refused in PERMISSION_STATUSES else 0
        if settings.waiter == "deploy" and refusals >= REFUSALS_BEFORE_GIVING_UP:
            message = (
                f"GitHub refused to list the check runs on {settings.sha} (HTTP {seen.refused}), so the runs on"
                f" {settings.names} are unknown. In a private repository the calling job must grant checks: read."
            )
            return fall_short(settings, [message], "unreadable")

        if clock() >= deadline:
            message = (
                f"Waited {settings.timeout_minutes} minutes for the Terraform runs of {settings.names} on"
                f" {settings.sha} and was still waiting on {seen.waiting}. Finish or discard that run, then re-run"
                f" this job.{seen.link}"
            )
            return fall_short(settings, [message], "timeout")

        if seen.waiting != last_waiting:
            print(f"Waiting on {seen.waiting}.", flush=True)
            last_waiting = seen.waiting
        sleeper(pause)


def github_fetcher(api_url: str, token: str) -> Fetcher:
    """Build the reader of GitHub API paths.

    Args:
        api_url: The API root, such as https://api.github.com.
        token: The job's token.

    Returns:
        A function that returns the decoded JSON of a path, or raises ReadError.
    """

    def fetch(path: str) -> object:
        """Read one API path."""
        request = urllib.request.Request(  # noqa: S310
            f"{api_url}/{path}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": USER_AGENT,
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:  # noqa: S310
                payload: object = json.load(response)
        except urllib.error.HTTPError as error:
            raise ReadError(error.code) from error
        except (OSError, ValueError) as error:
            raise ReadError(0) from error
        return payload

    return fetch


def parse_settings(argv: Sequence[str]) -> Settings:
    """Read and check the command line.

    Args:
        argv: Arguments after the program name.

    Returns:
        The settings.

    Raises:
        ValueError: An input is malformed.
    """
    parser = argparse.ArgumentParser(description="Wait for the Terraform runs on a commit.")
    for option in ("repository", "sha", "workspaces", "waiter", "enforce"):
        parser.add_argument(f"--{option}", required=True)
    for option in ("settle-seconds", "timeout-minutes", "poll-seconds", "grace-seconds"):
        parser.add_argument(f"--{option}", required=True)
    args = parser.parse_args(argv)

    settle_seconds, timeout_minutes = str(args.settle_seconds), str(args.timeout_minutes)
    for value in (settle_seconds, timeout_minutes):
        if not (value.isascii() and value.isdigit()):
            message = f"terraform-settle-seconds and terraform-timeout-minutes must be whole numbers, got '{value}'."
            raise ValueError(message)
    for value in (str(args.poll_seconds), str(args.grace_seconds)):
        if not (value.isascii() and value.isdigit()):
            message = f"poll-seconds and report-grace-seconds must be whole numbers, got '{value}'."
            raise ValueError(message)
    if args.waiter not in get_args(Waiter):
        message = f"waiter must be deploy or suite, got '{args.waiter}'."
        raise ValueError(message)
    if args.enforce not in {"true", "false"}:
        message = f"enforce must be true or false, got '{args.enforce}'."
        raise ValueError(message)
    if args.waiter == "deploy" and int(timeout_minutes) > MAXIMUM_DEPLOY_WAIT_MINUTES:
        message = (
            f"terraform-timeout-minutes must be at most {MAXIMUM_DEPLOY_WAIT_MINUTES}, inside the wait job's timeout."
        )
        raise ValueError(message)
    return Settings(
        repository=str(args.repository),
        sha=str(args.sha),
        workspaces=parse_workspaces(str(args.workspaces)),
        waiter=cast("Waiter", args.waiter),
        enforce=args.enforce == "true",
        settle_seconds=int(settle_seconds),
        timeout_minutes=int(timeout_minutes),
        poll_seconds=max(1, int(args.poll_seconds)),
        grace_seconds=int(args.grace_seconds),
    )


def main(
    argv: Sequence[str],
    fetch: Fetcher | None = None,
    clock: Clock = time.time,
    sleeper: Sleeper = time.sleep,
) -> int:
    """Wait for the runs and write the step outputs.

    Args:
        argv: Arguments after the program name.
        fetch: Reads an API path. None reads GitHub with the job's token.
        clock: Returns the time in seconds since the epoch.
        sleeper: Waits a number of seconds.

    Returns:
        The process exit code.
    """
    try:
        settings = parse_settings(argv)
    except ValueError as error:
        annotate("error", str(error))
        return 1
    reader = fetch or github_fetcher(
        os.environ.get("GITHUB_API_URL", "https://api.github.com"), os.environ.get("GH_TOKEN", "")
    )
    code, result = wait(settings, reader, clock, sleeper)
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(f"result={result}\nprobe={'true' if result in PROBE_RESULTS else 'false'}\n")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
