"""Hold spa-deploy.yml until the backend deploy runs on the same commit and branch have finished.

The SPA must never go live ahead of the API it calls. Each named backend workflow is looked up
among the workflow runs for this commit on this branch. Its newest run must conclude success,
which means its own jobs, the Terraform wait and the /health smoke among them, all passed. A run
that concluded skipped or neutral deployed nothing and is treated as if it did not exist.

A workflow with no run for the commit had nothing of its own to deploy, because its push path
filter did not match. The commit still contains the backend changes before it, so once the grace
period after this run's creation has passed, the newest backend run on a commit it contains
decides, or a newer one that contains this commit. With no such run to be found the deploy fails.

A newest run that was cancelled is usually one that concurrency superseded with a run for a
newer push. The wait then follows the later runs of that workflow on the same branch whose heads
contain this commit. The newest one to finish decides: its success lets the SPA deploy, even with
newer runs queued behind it, and its failure fails the deploy once nothing newer is still going.
Until one finishes the wait goes on, so a cancelled run with no successor fails at the timeout and
never counts as a pass on its own.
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
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Literal

MINIMUM_POLL_SECONDS = 120
MAXIMUM_WAIT_MINUTES = 110
PASSING_CONCLUSION = "success"
IDLE_CONCLUSIONS = frozenset({"skipped", "neutral"})
SUPERSEDED_CONCLUSION = "cancelled"
STAND_IN_EVENTS = frozenset({"push", "workflow_dispatch"})
USER_AGENT = "webbpulse-spa-deploy-backend-wait"

State = Literal["ready", "waiting", "failed"]
Relation = Literal["contains", "contained", "unrelated"]
RELATIONS: Mapping[str, Relation] = {"ahead": "contains", "identical": "contains", "behind": "contained"}
Payload = Mapping[str, object]
Fetcher = Callable[[], Payload]
BranchFetcher = Callable[[float], Payload]
HistoryFetcher = Callable[[str], Payload]
AncestryCheck = Callable[[str], bool]
RelationCheck = Callable[[str], Relation]
Clock = Callable[[], float]
Sleeper = Callable[[float], None]
Logger = Callable[[str], None]


class FetchError(Exception):
    """The workflow runs could not be read and waiting longer will not fix it."""


class MissingError(FetchError):
    """The API answered 404 for what was asked."""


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
        head_sha: The commit the run was triggered on.
        event: The event that triggered the run, such as push.
        workflow_id: The id of the workflow file the run belongs to.
        head_repository: The full name of the repository the run's head came from.
    """

    run_id: int
    name: str
    head_branch: str
    status: str
    conclusion: str
    created_at: float
    html_url: str
    head_sha: str = ""
    event: str = ""
    workflow_id: int = 0
    head_repository: str = ""

    @property
    def deployed_nothing(self) -> bool:
        """Whether the run finished without deploying, which neither passes nor fails."""
        return self.status == "completed" and self.conclusion in IDLE_CONCLUSIONS

    def may_stand_in_for(self, cancelled: Run) -> bool:
        """Tell whether this run is the same workflow, from the same repository, on a trusted event as a cancelled run.

        Args:
            cancelled: The cancelled run it would stand in for.

        Returns:
            True when the workflow id and head repository match the cancelled run's, both are known,
            and this run was triggered by a push or a workflow_dispatch, never a pull request from a fork.
        """
        return (
            self.event in STAND_IN_EVENTS
            and self.workflow_id != 0
            and self.workflow_id == cancelled.workflow_id
            and self.head_repository != ""
            and self.head_repository == cancelled.head_repository
        )

    def is_newer_than(self, other: Run) -> bool:
        """Tell whether this run was created after another.

        Args:
            other: The run to compare with.

        Returns:
            True when this run is newer, ties broken by run id.
        """
        return (self.created_at, self.run_id) > (other.created_at, other.run_id)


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


def head_repository_name(value: object) -> str:
    """Read the full name out of a run's head_repository.

    Args:
        value: The head_repository object of a run entry.

    Returns:
        Its full_name, or empty when it is missing.
    """
    if not isinstance(value, dict):
        return ""
    name = value.get("full_name")
    return name if isinstance(name, str) else ""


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
        workflow_id = entry.get("workflow_id")
        runs.append(
            Run(
                run_id=run_id,
                name=name,
                head_branch=str(entry.get("head_branch") or ""),
                status=str(entry.get("status") or ""),
                conclusion=str(entry.get("conclusion") or ""),
                created_at=parse_timestamp(entry.get("created_at")),
                html_url=str(entry.get("html_url") or ""),
                head_sha=str(entry.get("head_sha") or ""),
                event=str(entry.get("event") or ""),
                workflow_id=workflow_id if isinstance(workflow_id, int) else 0,
                head_repository=head_repository_name(entry.get("head_repository")),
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
        Each workflow name that has a run, mapped to its newest run. A skipped or neutral run
        deployed nothing and is left out.
    """
    newest: dict[str, Run] = {}
    for run in runs:
        if run.run_id == own_run_id or run.name not in workflows or run.head_branch != branch or run.deployed_nothing:
            continue
        current = newest.get(run.name)
        if current is None or run.is_newer_than(current):
            newest[run.name] = run
    return newest


def cancelled_runs(runs: Sequence[Run], workflows: Sequence[str], branch: str, own_run_id: int) -> list[Run]:
    """Find the backend workflows whose newest run on the commit was cancelled.

    Args:
        runs: Every run on the commit.
        workflows: The backend workflow names.
        branch: The branch this SPA deploy runs on.
        own_run_id: This SPA deploy's own run.

    Returns:
        The newest run of each such workflow.
    """
    newest = newest_runs(runs, workflows, branch, own_run_id)
    return [run for run in newest.values() if run.status == "completed" and run.conclusion == SUPERSEDED_CONCLUSION]


def superseding_runs(
    branch_runs: Sequence[Run],
    cancelled: Sequence[Run],
    branch: str,
    own_run_id: int,
    contains: AncestryCheck,
) -> list[Run]:
    """Keep the branch runs that may stand in for a cancelled run on the commit.

    Args:
        branch_runs: Runs on the branch created since the oldest cancelled run.
        cancelled: The cancelled newest run of each backend workflow on the commit.
        branch: The branch this SPA deploy runs on.
        own_run_id: This SPA deploy's own run.
        contains: Tells whether a commit has this SPA deploy's commit in its history.

    Returns:
        The runs of a cancelled workflow on the branch, newer than its cancelled run, of the same
        workflow file and head repository on a push or workflow_dispatch, whose head contains this
        commit. The compare is asked only for runs that pass every other check.
    """
    by_name = {run.name: run for run in cancelled}
    kept: list[Run] = []
    for run in branch_runs:
        original = by_name.get(run.name)
        if original is None or run.run_id == own_run_id or run.head_branch != branch:
            continue
        if not run.is_newer_than(original) or not run.may_stand_in_for(original) or not run.head_sha:
            continue
        if contains(run.head_sha):
            kept.append(run)
    return kept


def newest_first(runs: Sequence[Run]) -> list[Run]:
    """Order runs from the newest to the oldest.

    Args:
        runs: The runs.

    Returns:
        The runs, newest first, ties broken by run id.
    """
    return sorted(runs, key=lambda run: (run.created_at, run.run_id), reverse=True)


def judge_chain(runs: Sequence[Run]) -> tuple[State, Run | None]:
    """Judge runs that each deploy the backend code this commit needs, by the newest that finished.

    Any of them that passed put that code live whatever is queued behind it. Waiting for the newest
    run instead would let steady merges hold the SPA deploy for as long as they continue.

    Args:
        runs: The runs, in any order.

    Returns:
        The state and the run that decided it: ready when the newest finished run concluded
        success, failed when it did not and nothing newer may still change that, waiting otherwise.
        A run that was cancelled, skipped or neutral deployed nothing, so it decides nothing.
    """
    ordered = [run for run in newest_first(runs) if not run.deployed_nothing]
    if not ordered:
        return "waiting", None
    finished = next((run for run in ordered if run.status == "completed" and run.conclusion != SUPERSEDED_CONCLUSION), None)
    if finished is not None and finished.conclusion == PASSING_CONCLUSION:
        return "ready", finished
    going = next((run for run in ordered if run.status != "completed"), None)
    if going is not None:
        return "waiting", going
    if finished is None or ordered[0].conclusion == SUPERSEDED_CONCLUSION:
        return "waiting", ordered[0]
    return "failed", finished


def describe(run: Run) -> str:
    """Describe a run and where it stands.

    Args:
        run: The run.

    Returns:
        Its id, short head, state and page.
    """
    state = f"is {run.status}" if run.status != "completed" else f"concluded {run.conclusion or 'without a conclusion'}"
    return f"run {run.run_id} on {run.head_sha[:7]} {state} ({run.html_url})"


def assess_superseded(cancelled: Run, successors: Sequence[Run], branch: str) -> tuple[State, str]:
    """Judge a cancelled backend run by the newest finished run that superseded it.

    Args:
        cancelled: The cancelled newest run of the workflow on the commit.
        successors: Runs on the branch that may stand in for it, from superseding_runs.
        branch: The branch this SPA deploy runs on.

    Returns:
        The state, as judge_chain gives it, and the log line.
    """
    prefix = f"{cancelled.name}: run {cancelled.run_id} was cancelled"
    state, run = judge_chain([run for run in successors if run.name == cancelled.name])
    if run is None:
        return state, f"{prefix}; waiting for a newer run on {branch} whose head contains this commit."
    if state == "ready":
        return state, f"{prefix}; newer {describe(run)} and contains this commit, so the backend is live and its smoke passed."
    if run.conclusion == SUPERSEDED_CONCLUSION:
        return state, f"{prefix}; newer run {run.run_id} was cancelled too, waiting for the run that superseded it."
    return state, f"{prefix}; newer {describe(run)}."


@dataclass(frozen=True)
class Baseline:
    """The backend deploys a commit with no backend run of its own depends on.

    Attributes:
        newest: The newest run on a commit this one contains. None when the history shows none.
        successors: Newer runs of the same workflow whose heads contain this commit.
    """

    newest: Run | None
    successors: tuple[Run, ...] = ()


def find_baseline(history: Sequence[Run], own: Run, branch: str, relate: RelationCheck) -> Baseline:
    """Find the newest backend run on a commit this one contains, and the runs that may stand in for it.

    Args:
        history: The recent runs of one backend workflow.
        own: This SPA deploy's own run.
        branch: The branch this SPA deploy runs on.
        relate: Tells how a commit relates to this SPA deploy's commit.

    Returns:
        The baseline. Only runs on the branch, from this SPA deploy's own head repository, on a push
        or workflow_dispatch count, so a pull request from a fork never does. A skipped or neutral
        run deployed nothing, so the run before it is looked at instead.
    """
    newer: list[Run] = []
    for run in newest_first(history):
        trusted = run.event in STAND_IN_EVENTS and run.head_repository != "" and run.head_repository == own.head_repository
        if not trusted or run.head_branch != branch or run.deployed_nothing or not run.head_sha:
            continue
        relation = relate(run.head_sha)
        if relation == "contained":
            return Baseline(run, tuple(other for other in newer if other.may_stand_in_for(run)))
        if relation == "contains":
            newer.append(run)
    return Baseline(None)


def assess_baseline(name: str, baseline: Baseline, branch: str) -> tuple[State, str]:
    """Judge a commit with no backend run of its own by the backend it was built on.

    Args:
        name: The backend workflow name.
        baseline: What find_baseline found.
        branch: The branch this SPA deploy runs on.

    Returns:
        The state, as judge_chain gives it, and the log line. Failed when no run is known, since
        nothing then shows that the backend this commit contains is live.
    """
    prefix = f"{name}: no deploy on {branch} for this commit"
    if baseline.newest is None:
        return "failed", (
            f"{prefix}, and its recent runs show none on an earlier commit it contains, so nothing shows that the backend is "
            f"live. Dispatch {name} on {branch}."
        )
    state, run = judge_chain([baseline.newest, *baseline.successors])
    decider = run or baseline.newest
    if state == "ready":
        return state, f"{prefix}; {describe(decider)}, so the backend it needs is live and its smoke passed."
    return state, f"{prefix}; the backend it contains is not live yet: {describe(decider)}."


def find_own(runs: Sequence[Run], own_run_id: int) -> Run | None:
    """Find this SPA deploy's own run among the runs on the commit.

    Args:
        runs: Every run on the commit.
        own_run_id: This SPA deploy's own run.

    Returns:
        The run, or None when the answer does not list it and so cannot be complete.
    """
    return next((run for run in runs if run.run_id == own_run_id), None)


def in_grace(own: Run, settings: Settings, now: float) -> bool:
    """Tell whether a missing backend run may still appear.

    Args:
        own: This SPA deploy's own run.
        settings: The wait settings.
        now: The current time, in seconds since the epoch.

    Returns:
        Whether the grace period after the own run's creation is still going.
    """
    return own.created_at > 0 and now - own.created_at < settings.grace_seconds


@dataclass(frozen=True)
class Observation:
    """The runs one read found.

    Attributes:
        runs: Every run on the commit.
        successors: Runs on the branch that may stand in for a cancelled run, from superseding_runs.
        baselines: What each backend workflow with no deploy on the commit depends on, by name.
    """

    runs: tuple[Run, ...]
    successors: tuple[Run, ...] = ()
    baselines: Mapping[str, Baseline] = field(default_factory=dict[str, Baseline])


@dataclass
class RunReader:
    """Reads the runs the wait judges, looking past the commit only while it has no backend deploy to judge.

    Attributes:
        commit: Reads the list-workflow-runs answer for the commit.
        branch: Reads the runs on the branch created since a time. None never looks past the commit.
        relate: Tells how a commit relates to this commit.
        history: Reads the recent runs of one workflow on the branch, by workflow name.
        known: The relations read so far, kept for the rest of the wait.
    """

    commit: Fetcher
    branch: BranchFetcher | None = None
    relate: RelationCheck | None = None
    history: HistoryFetcher | None = None
    known: dict[str, Relation] = field(default_factory=dict[str, Relation])

    def relation(self, sha: str) -> Relation:
        """Tell how a commit relates to this one, asking the API once per commit.

        Args:
            sha: The head commit to check.

        Returns:
            The relation; unrelated when no check was given.
        """
        if sha not in self.known and self.relate is not None:
            self.known[sha] = self.relate(sha)
        return self.known.get(sha, "unrelated")

    def contains_commit(self, sha: str) -> bool:
        """Tell whether a commit has this one in its history.

        Args:
            sha: The head commit to check.

        Returns:
            Whether it does.
        """
        return self.relation(sha) == "contains"

    def baselines(self, runs: Sequence[Run], settings: Settings, branch: str, own_run_id: int, now: float) -> dict[str, Baseline]:
        """Find what each backend workflow with no deploy on the commit depends on.

        Args:
            runs: Every run on the commit.
            settings: The wait settings.
            branch: The branch this SPA deploy runs on.
            own_run_id: This SPA deploy's own run.
            now: The current time, in seconds since the epoch.

        Returns:
            The baselines by workflow name; empty while a run on the commit may still appear.
        """
        own = find_own(runs, own_run_id)
        if own is None or in_grace(own, settings, now) or self.history is None:
            return {}
        present = newest_runs(runs, settings.workflows, branch, own_run_id)
        return {
            name: find_baseline(parse_runs(self.history(name)), own, branch, self.relation)
            for name in settings.workflows
            if name not in present
        }

    def observe(self, settings: Settings, branch: str, own_run_id: int, now: float) -> Observation:
        """Read the runs on the commit, and those beyond it that decide for it.

        Args:
            settings: The wait settings.
            branch: The branch this SPA deploy runs on.
            own_run_id: This SPA deploy's own run.
            now: The current time, in seconds since the epoch.

        Returns:
            What the read found.
        """
        runs = parse_runs(self.commit())
        baselines = self.baselines(runs, settings, branch, own_run_id, now)
        cancelled = cancelled_runs(runs, settings.workflows, branch, own_run_id)
        if not cancelled or self.branch is None:
            return Observation(tuple(runs), baselines=baselines)
        since = min(run.created_at for run in cancelled)
        branch_runs = parse_runs(self.branch(since))
        successors = superseding_runs(branch_runs, cancelled, branch, own_run_id, self.contains_commit)
        return Observation(tuple(runs), tuple(successors), baselines)


def assess(observed: Observation, settings: Settings, branch: str, own_run_id: int, now: float) -> Assessment:
    """Decide whether the SPA may deploy, must keep waiting, or must fail.

    Args:
        observed: The runs one read found.
        settings: The wait settings.
        branch: The branch this SPA deploy runs on.
        own_run_id: This SPA deploy's own run.
        now: The current time, in seconds since the epoch.

    Returns:
        The assessment, failed when any backend run did not pass, else waiting when any is still
        going or may yet appear, else ready. A cancelled run is judged by its newest finished
        successor, and a workflow with no deploy on the commit by the backend the commit contains.
    """
    own = find_own(observed.runs, own_run_id)
    newest = newest_runs(observed.runs, settings.workflows, branch, own_run_id)
    states: list[State] = []
    lines: list[str] = []
    for name in settings.workflows:
        run = newest.get(name)
        if run is None and own is None:
            states.append("waiting")
            lines.append(f"{name}: the answer does not list this deploy's own run {own_run_id}, so it is not complete; reading again.")
        elif run is None and own is not None and in_grace(own, settings, now):
            states.append("waiting")
            lines.append(f"{name}: no run on {branch} for this commit yet; waiting out the grace period for it to appear.")
        elif run is None:
            state, line = assess_baseline(name, observed.baselines.get(name, Baseline(None)), branch)
            states.append(state)
            lines.append(line)
        elif run.status != "completed":
            states.append("waiting")
            lines.append(f"{name}: run {run.run_id} is {run.status} ({run.html_url}).")
        elif run.conclusion == PASSING_CONCLUSION:
            states.append("ready")
            lines.append(f"{name}: run {run.run_id} concluded {run.conclusion}, so the backend is live and its smoke passed.")
        elif run.conclusion == SUPERSEDED_CONCLUSION:
            state, line = assess_superseded(run, observed.successors, branch)
            states.append(state)
            lines.append(line)
        else:
            states.append("failed")
            lines.append(f"{name}: run {run.run_id} concluded {run.conclusion or 'without a conclusion'} ({run.html_url}).")
    if "failed" in states:
        return Assessment("failed", tuple(lines))
    if "waiting" in states:
        return Assessment("waiting", tuple(lines))
    return Assessment("ready", tuple(lines))


def wait(
    reader: RunReader,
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
        reader: Reads the runs on the commit and those beyond it that decide for it.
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
            now = clock()
            assessment = assess(reader.observe(settings, branch, own_run_id, now), settings, branch, own_run_id, now)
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


def read_json(url: str, token: str, refusal: str) -> Payload:
    """Read one GitHub REST answer.

    Args:
        url: The full URL to read.
        token: The job's GITHUB_TOKEN.
        refusal: What to say when the token may not read it.

    Returns:
        The decoded JSON object.

    Raises:
        MissingError: The API answered 404.
        FetchError: The token may not read it.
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
        if error.code == HTTPStatus.NOT_FOUND:
            message = f"{refusal} (HTTP 404)"
            raise MissingError(message) from error
        refused = error.code == HTTPStatus.FORBIDDEN and error.headers.get("x-ratelimit-remaining") != "0"
        if error.code == HTTPStatus.UNAUTHORIZED or refused:
            message = f"HTTP {error.code}. {refusal}"
            raise FetchError(message) from error
        message = f"HTTP {error.code}"
        raise TransientFetchError(message) from error
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise TransientFetchError(str(error)) from error
    if not isinstance(decoded, dict):
        message = "a body that is not a JSON object"
        raise TransientFetchError(message)
    return decoded


def runs_refusal(repository: str, sha: str) -> str:
    """Say what the job must grant to read the workflow runs.

    Args:
        repository: owner/repo.
        sha: The commit.

    Returns:
        The message.
    """
    return (
        f"Reading the workflow runs of {repository} at {sha} was refused. The job that calls "
        "spa-deploy.yml with backend-workflows must grant actions: read."
    )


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
        """
        return read_json(url, token, runs_refusal(repository, sha))

    return fetch


def github_branch_fetcher(api_url: str, repository: str, branch: str, token: str) -> BranchFetcher:
    """Build a fetcher for the workflow runs on a branch created since a time.

    Args:
        api_url: The REST API root, for example https://api.github.com.
        repository: owner/repo.
        branch: The branch.
        token: The job's GITHUB_TOKEN, which needs actions: read.

    Returns:
        A callable that takes seconds since the epoch and reads and decodes the runs created since.
    """
    root = f"{api_url.rstrip('/')}/repos/{repository}/actions/runs"

    def fetch(since: float) -> Payload:
        """Read the runs on the branch once.

        Args:
            since: The earliest creation time to list, in seconds since the epoch.

        Returns:
            The decoded JSON answer.
        """
        moment = datetime.fromtimestamp(since, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        query = urllib.parse.urlencode({"branch": branch, "created": f">={moment}", "per_page": "100"})
        return read_json(f"{root}?{query}", token, runs_refusal(repository, branch))

    return fetch


def github_history_fetcher(api_url: str, repository: str, branch: str, token: str) -> HistoryFetcher:
    """Build a fetcher for the recent runs of one workflow on a branch.

    Reading by workflow keeps the runs of every other workflow from crowding an older backend run
    off the page.

    Args:
        api_url: The REST API root, for example https://api.github.com.
        repository: owner/repo.
        branch: The branch.
        token: The job's GITHUB_TOKEN, which needs actions: read.

    Returns:
        A callable that takes a workflow name and reads and decodes its newest 100 runs.
    """
    root = f"{api_url.rstrip('/')}/repos/{repository}/actions/workflows"
    known: dict[str, int] = {}

    def workflow_id(name: str) -> int:
        """Look up a workflow's id, once per name.

        Args:
            name: The workflow name.

        Returns:
            The id.

        Raises:
            FetchError: Not exactly one workflow has the name.
        """
        if name not in known:
            listed = read_json(f"{root}?per_page=100", token, runs_refusal(repository, branch)).get("workflows")
            entries = listed if isinstance(listed, list) else []
            found = [entry["id"] for entry in entries if isinstance(entry, dict) and entry.get("name") == name and isinstance(entry.get("id"), int)]
            if len(found) != 1:
                message = f"{len(found)} workflows of {repository} are named {name}, so its deploys cannot be read."
                raise FetchError(message)
            known[name] = found[0]
        return known[name]

    def fetch(name: str) -> Payload:
        """Read the recent runs of one workflow once.

        Args:
            name: The workflow name.

        Returns:
            The decoded JSON answer.
        """
        query = urllib.parse.urlencode({"branch": branch, "per_page": "100"})
        return read_json(f"{root}/{workflow_id(name)}/runs?{query}", token, runs_refusal(repository, branch))

    return fetch


def github_relation(api_url: str, repository: str, sha: str, token: str) -> RelationCheck:
    """Build a check of how a commit relates to the given commit.

    Args:
        api_url: The REST API root, for example https://api.github.com.
        repository: owner/repo.
        sha: The commit to relate to.
        token: The job's GITHUB_TOKEN, which needs contents: read.

    Returns:
        A callable that takes a head commit and tells how it relates to sha.
    """
    root = f"{api_url.rstrip('/')}/repos/{repository}/compare"
    refusal = (
        f"Comparing commits of {repository} was refused. The job that calls spa-deploy.yml with "
        "backend-workflows must grant contents: read."
    )

    def relate(head: str) -> Relation:
        """Compare sha with one head.

        Args:
            head: The head commit.

        Returns:
            contains when head is sha or a descendant of it, contained when it is an ancestor, and
            unrelated when the two diverged or share no history.
        """
        try:
            answer = read_json(f"{root}/{sha}...{head}?per_page=1", token, refusal)
        except MissingError:
            return "unrelated"
        return RELATIONS.get(str(answer.get("status")), "unrelated")

    return relate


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
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    reader = RunReader(
        commit=github_fetcher(api_url, arguments.repository, arguments.sha, token),
        branch=github_branch_fetcher(api_url, arguments.repository, arguments.branch, token),
        relate=github_relation(api_url, arguments.repository, arguments.sha, token),
        history=github_history_fetcher(api_url, arguments.repository, arguments.branch, token),
    )
    return wait(reader, settings, arguments.branch, arguments.run_id)


if __name__ == "__main__":
    sys.exit(main())
