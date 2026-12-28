"""Behaviour of spa-deploy.yml's backend wait and tools/spa-deploy/backend_wait.py behind it (PLAT-737, PLAT-878)."""

from __future__ import annotations

import http.server
import json
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "spa-deploy.yml"
sys.path.insert(0, str(ROOT / "tools" / "spa-deploy"))

import backend_wait as subject  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterator

SHA = "a" * 40
NEWER = "b" * 40
UNRELATED = "c" * 40
OLDER = "e" * 40
OWN_RUN = 900
START = 1_800_000_000.0


def run_entry(
    run_id: int,
    *,
    name: str = "Deploy Backend",
    status: str = "completed",
    conclusion: str | None = "success",
    branch: str = "main",
    created: str = "2027-01-15T08:00:00Z",
    head_sha: str = SHA,
    event: str = "push",
    workflow_id: int = 7,
    head_repository: str = "o/r",
) -> dict[str, object]:
    """Build one workflow run as the list-workflow-runs API answers it.

    Args:
        run_id: The run id.
        name: The workflow name.
        status: The run status.
        conclusion: The run conclusion, None while it is not completed.
        branch: The head branch.
        created: The created_at timestamp.
        head_sha: The commit the run was triggered on.
        event: The triggering event.
        workflow_id: The workflow file's id.
        head_repository: The full name of the head repository.

    Returns:
        The run entry.
    """
    return {
        "event": event,
        "workflow_id": workflow_id,
        "head_repository": {"full_name": head_repository},
        "id": run_id,
        "name": name,
        "head_branch": branch,
        "head_sha": head_sha,
        "status": status,
        "conclusion": conclusion,
        "created_at": created,
        "html_url": f"https://github.com/o/r/actions/runs/{run_id}",
    }


def own_run(created: str = "2027-01-15T08:00:00Z") -> dict[str, object]:
    """Build the SPA deploy's own run.

    Args:
        created: The created_at timestamp.

    Returns:
        The run entry.
    """
    return run_entry(OWN_RUN, name="Deploy Frontend", status="in_progress", conclusion=None, created=created)


def settings(workflows: str = "Deploy Backend", grace: str = "60") -> subject.Settings:
    """Build validated settings with the default wait and poll.

    Args:
        workflows: The backend-workflows input.
        grace: The backend-grace-seconds input.

    Returns:
        The settings.
    """
    return subject.validate(workflows, "90", "120", grace)


class FakeClock:
    """A clock that only moves when the fake sleep is called."""

    def __init__(self, now: float) -> None:
        """Start the clock.

        Args:
            now: The starting time in seconds since the epoch.
        """
        self.now = now
        self.sleeps: list[float] = []

    def time(self) -> float:
        """Return the current fake time.

        Returns:
            Seconds since the epoch.
        """
        return self.now

    def sleep(self, seconds: float) -> None:
        """Advance the fake time.

        Args:
            seconds: How far to advance.
        """
        self.sleeps.append(seconds)
        self.now += seconds


def scripted(*answers: list[dict[str, object]]) -> subject.Fetcher:
    """Build a fetcher that answers each read with the next run list, repeating the last.

    Args:
        answers: The run lists, one per read.

    Returns:
        The fetcher.
    """
    remaining = list(answers)

    def fetch() -> subject.Payload:
        """Answer one read.

        Returns:
            The next payload.
        """
        runs = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return {"total_count": len(runs), "workflow_runs": runs}

    return fetch


class FakeBranch:
    """Answers the branch run reads and the compare reads, recording each."""

    def __init__(
        self,
        *answers: list[dict[str, object]],
        descendants: frozenset[str] = frozenset({SHA, NEWER}),
        ancestors: frozenset[str] = frozenset({OLDER}),
    ) -> None:
        """Script the branch answers.

        Args:
            answers: The run lists, one per read, repeating the last.
            descendants: The head commits that contain the SPA deploy's commit.
            ancestors: The head commits the SPA deploy's commit contains.
        """
        self.answers = list(answers)
        self.descendants = descendants
        self.ancestors = ancestors
        self.since: list[float] = []
        self.compared: list[str] = []

    def runs(self, since: float) -> subject.Payload:
        """Answer one branch read.

        Args:
            since: The earliest creation time asked for.

        Returns:
            The next payload.
        """
        self.since.append(since)
        runs = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return {"total_count": len(runs), "workflow_runs": runs}

    def history(self, name: str) -> subject.Payload:
        """Answer one read of a workflow's recent runs.

        Args:
            name: The workflow name.

        Returns:
            The next payload, with that workflow's runs only.
        """
        runs = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return {"workflow_runs": [run for run in runs if run["name"] == name]}

    def relate(self, head: str) -> subject.Relation:
        """Answer one compare read.

        Args:
            head: The head commit.

        Returns:
            How it relates to the SPA deploy's commit.
        """
        self.compared.append(head)
        if head in self.descendants:
            return "contains"
        return "contained" if head in self.ancestors else "unrelated"


def run_wait(
    fetch: subject.Fetcher,
    wait_settings: subject.Settings,
    now: float,
    branch: FakeBranch | None = None,
) -> tuple[int, FakeClock, list[str]]:
    """Run the wait against a fake clock.

    Args:
        fetch: The fetcher for the commit's runs.
        wait_settings: The settings.
        now: The starting time.
        branch: The fake branch and compare reads, or None to never look past the commit.

    Returns:
        The exit status, the clock and the log lines.
    """
    clock = FakeClock(now)
    lines: list[str] = []
    reader = subject.RunReader(
        commit=fetch,
        branch=branch.runs if branch is not None else None,
        relate=branch.relate if branch is not None else None,
        history=branch.history if branch is not None else None,
    )
    status = subject.wait(reader, wait_settings, "main", OWN_RUN, clock=clock.time, sleep=clock.sleep, log=lines.append)
    return status, clock, lines


LATE = subject.parse_timestamp("2027-01-15T08:10:00Z")


def test_a_passed_backend_run_lets_the_spa_deploy_at_once() -> None:
    """A completed, successful backend run on the commit means no sleep and exit 0."""
    status, clock, lines = run_wait(scripted([own_run(), run_entry(1)]), settings(), LATE)
    assert status == 0
    assert clock.sleeps == []
    assert any("concluded success" in line for line in lines)


def test_a_running_backend_run_is_waited_on_until_it_passes() -> None:
    """The incident: the backend is still waiting on its Terraform apply, so the SPA holds until it passes."""
    pending = [own_run(), run_entry(1, status="in_progress", conclusion=None)]
    done = [own_run(), run_entry(1)]
    status, clock, lines = run_wait(scripted(pending, pending, done), settings(), LATE)
    assert status == 0
    assert clock.sleeps == [120, 120]
    assert any("is in_progress" in line for line in lines)


def test_a_failed_backend_run_fails_the_spa_deploy() -> None:
    """A backend run whose smoke or apply failed stops the SPA with an error."""
    status, _, lines = run_wait(scripted([own_run(), run_entry(1, conclusion="failure")]), settings(), LATE)
    assert status == 1
    assert any(line.startswith("::error::") and "did not pass" in line for line in lines)


@pytest.mark.parametrize("conclusion", ["timed_out", "action_required", "startup_failure", ""])
def test_every_unpassed_conclusion_fails(conclusion: str) -> None:
    """Only success counts as passed."""
    status, _, _ = run_wait(scripted([own_run(), run_entry(1, conclusion=conclusion)]), settings(), LATE)
    assert status == 1


CANCELLED = run_entry(1, conclusion="cancelled")


def successor(  # noqa: PLR0913
    run_id: int,
    *,
    status: str = "completed",
    conclusion: str | None = "success",
    head_sha: str = NEWER,
    event: str = "push",
    workflow_id: int = 7,
    head_repository: str = "o/r",
) -> dict[str, object]:
    """Build a backend run on a newer push to the branch.

    Args:
        run_id: The run id.
        status: The run status.
        conclusion: The run conclusion.
        head_sha: The commit it was triggered on.
        event: The triggering event.
        workflow_id: The workflow file's id.
        head_repository: The full name of the head repository.

    Returns:
        The run entry.
    """
    return run_entry(
        run_id,
        status=status,
        conclusion=conclusion,
        created=f"2027-01-15T08:0{run_id}:00Z",
        head_sha=head_sha,
        event=event,
        workflow_id=workflow_id,
        head_repository=head_repository,
    )


def test_a_cancelled_run_superseded_by_a_passing_newer_run_lets_the_spa_deploy() -> None:
    """The incident: concurrency cancelled the backend run for a newer push, whose run then passed."""
    branch = FakeBranch([CANCELLED, successor(2)])
    status, clock, lines = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status == 0
    assert clock.sleeps == []
    assert branch.since == [subject.parse_timestamp("2027-01-15T08:00:00Z")]
    assert branch.compared == [NEWER]
    assert any("newer run 2" in line and "concluded success" in line for line in lines)


def test_a_newer_run_still_going_is_waited_on_until_it_passes() -> None:
    """The superseding run is followed through its own apply and smoke, asking the compare API once."""
    branch = FakeBranch(
        [CANCELLED, successor(2, status="in_progress", conclusion=None)],
        [CANCELLED, successor(2)],
    )
    status, clock, _ = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status == 0
    assert clock.sleeps == [120]
    assert branch.compared == [NEWER]


def test_a_cancelled_run_with_no_successor_fails_at_the_timeout() -> None:
    """A cancelled run alone never counts as a pass: with nothing newer the wait runs out and fails."""
    branch = FakeBranch([CANCELLED])
    wait_settings = subject.validate("Deploy Backend", "10", "120", "60")
    status, clock, lines = run_wait(scripted([own_run(), CANCELLED]), wait_settings, LATE, branch)
    assert status == 1
    assert clock.sleeps
    assert sum(clock.sleeps) <= 10 * 60
    assert any("Waited 10 minutes" in line and "was cancelled" in line for line in lines)


def test_a_cancelled_run_fails_at_the_timeout_without_a_branch_reader() -> None:
    """Without the branch read a cancelled run is still never a pass."""
    status, clock, _ = run_wait(scripted([own_run(), CANCELLED]), subject.validate("Deploy Backend", "10", "120", "60"), LATE)
    assert status == 1
    assert clock.sleeps


def test_a_newer_run_whose_head_lacks_the_commit_is_ignored() -> None:
    """A run on a head that does not contain this commit, such as after a force push, does not stand in for it."""
    branch = FakeBranch([CANCELLED, successor(2, head_sha=UNRELATED)])
    wait_settings = subject.validate("Deploy Backend", "10", "120", "60")
    status, clock, _ = run_wait(scripted([own_run(), CANCELLED]), wait_settings, LATE, branch)
    assert status == 1
    assert clock.sleeps
    assert branch.compared == [UNRELATED]


@pytest.mark.parametrize(
    "impostor",
    [
        successor(2, event="pull_request", head_repository="fork/r"),
        successor(2, event="pull_request"),
        successor(2, event="pull_request_target"),
        successor(2, head_repository="fork/r"),
        successor(2, head_repository=""),
        successor(2, workflow_id=8),
    ],
    ids=["fork-pull-request", "pull-request", "pull-request-target", "other-head-repository", "no-head-repository", "other-workflow"],
)
def test_a_run_that_only_looks_like_the_backend_never_stands_in(impostor: dict[str, object]) -> None:
    """A fork PR run named like the backend, on a branch named like this one, cannot fake a pass (SEC review of PLAT-878)."""
    branch = FakeBranch([CANCELLED, impostor])
    status, clock, _ = run_wait(scripted([own_run(), CANCELLED]), subject.validate("Deploy Backend", "10", "120", "60"), LATE, branch)
    assert status == 1
    assert clock.sleeps
    assert branch.compared == []


def test_a_dispatched_newer_run_may_stand_in() -> None:
    """A workflow_dispatch of the backend on a containing head counts like a push."""
    branch = FakeBranch([CANCELLED, successor(2, event="workflow_dispatch")])
    status, _, _ = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status == 0


def test_a_failing_newer_run_fails_the_spa_deploy() -> None:
    """The superseding run's failure means the API is not live, so the SPA does not deploy."""
    branch = FakeBranch([CANCELLED, successor(2, conclusion="failure")])
    status, clock, lines = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status == 1
    assert clock.sleeps == []
    assert any(line.startswith("::error::") and "newer run 2" in line and "concluded failure" in line for line in lines)


def test_a_chain_of_cancelled_runs_is_followed_to_the_newest() -> None:
    """When the successor was itself superseded, the newest containing run decides."""
    branch = FakeBranch([CANCELLED, successor(2, conclusion="cancelled"), successor(3, head_sha="d" * 40)])
    branch.descendants = frozenset({NEWER, "d" * 40})
    status, _, _ = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status == 0


@pytest.mark.parametrize("status", ["queued", "pending", "in_progress"])
def test_a_passed_successor_is_enough_while_newer_runs_queue_behind_it(status: str) -> None:
    """Steady merges keep a newer run going at all times, which must not hold an SPA whose backend is live."""
    branch = FakeBranch([CANCELLED, successor(2), successor(3, status=status, conclusion=None)])
    status_code, clock, lines = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status_code == 0
    assert clock.sleeps == []
    assert any("newer run 2" in line and "concluded success" in line for line in lines)


def test_a_passed_successor_counts_when_the_run_after_it_was_cancelled() -> None:
    """A cancelled run deployed nothing, so it does not undo the pass before it."""
    branch = FakeBranch([CANCELLED, successor(2), successor(3, conclusion="cancelled")])
    status, clock, _ = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status == 0
    assert clock.sleeps == []


def test_a_failed_successor_waits_for_the_newer_run_still_going() -> None:
    """A failure is not final while a newer containing run may still put the backend live."""
    branch = FakeBranch(
        [CANCELLED, successor(2, conclusion="failure"), successor(3, status="in_progress", conclusion=None)],
        [CANCELLED, successor(2, conclusion="failure"), successor(3)],
    )
    status, clock, _ = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status == 0
    assert clock.sleeps == [120]


def test_a_failure_after_a_pass_fails_the_spa_deploy() -> None:
    """The newest finished run decides, so an older pass does not hide a later failure."""
    branch = FakeBranch([CANCELLED, successor(2), successor(3, conclusion="failure")])
    status, _, lines = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status == 1
    assert any("newer run 3" in line and "concluded failure" in line for line in lines)


@pytest.mark.parametrize("idle", ["skipped", "neutral"])
def test_an_idle_successor_alone_is_never_a_pass(idle: str) -> None:
    """A skipped or neutral run deployed nothing, so the wait goes on and fails at the timeout."""
    branch = FakeBranch([CANCELLED, successor(2, conclusion=idle)])
    status, clock, _ = run_wait(scripted([own_run(), CANCELLED]), subject.validate("Deploy Backend", "10", "120", "60"), LATE, branch)
    assert status == 1
    assert clock.sleeps


@pytest.mark.parametrize("idle", ["skipped", "neutral"])
def test_an_idle_successor_does_not_hide_a_failure(idle: str) -> None:
    """The failure before a run that deployed nothing still decides."""
    branch = FakeBranch([CANCELLED, successor(2, conclusion="failure"), successor(3, conclusion=idle)])
    status, clock, lines = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status == 1
    assert clock.sleeps == []
    assert any("newer run 2" in line and "concluded failure" in line for line in lines)


@pytest.mark.parametrize("idle", ["skipped", "neutral"])
def test_an_idle_successor_waits_for_a_newer_run_still_going(idle: str) -> None:
    """A run that deployed nothing neither releases the SPA nor ends the wait for the next one."""
    branch = FakeBranch(
        [CANCELLED, successor(2, conclusion=idle), successor(3, status="in_progress", conclusion=None)],
        [CANCELLED, successor(2, conclusion=idle), successor(3, conclusion="failure")],
    )
    status, clock, _ = run_wait(scripted([own_run(), CANCELLED]), settings(), LATE, branch)
    assert status == 1
    assert clock.sleeps == [120]


def test_a_cancelled_successor_with_nothing_newer_keeps_waiting() -> None:
    """A successor that was cancelled too is not a pass either."""
    branch = FakeBranch([CANCELLED, successor(2, conclusion="cancelled")])
    status, clock, _ = run_wait(scripted([own_run(), CANCELLED]), subject.validate("Deploy Backend", "10", "120", "60"), LATE, branch)
    assert status == 1
    assert clock.sleeps


def test_an_older_branch_run_never_stands_in() -> None:
    """Only runs created after the cancelled one count, even on a containing head."""
    older = run_entry(0, created="2027-01-15T07:55:00Z", head_sha=NEWER)
    branch = FakeBranch([older, CANCELLED])
    status, _, _ = run_wait(scripted([own_run(), CANCELLED]), subject.validate("Deploy Backend", "10", "120", "60"), LATE, branch)
    assert status == 1
    assert branch.compared == []


def test_the_branch_is_not_read_when_nothing_was_cancelled() -> None:
    """The extra reads happen only while a backend run is cancelled, to keep within the REST budget."""
    branch = FakeBranch([successor(2)])
    status, _, _ = run_wait(scripted([own_run(), run_entry(1)]), settings(), LATE, branch)
    assert status == 0
    assert branch.since == []
    assert branch.compared == []


def earlier(run_id: int, *, status: str = "completed", conclusion: str | None = "success", head_sha: str = OLDER) -> dict[str, object]:
    """Build a backend run on an earlier commit the SPA deploy's commit contains.

    Args:
        run_id: The run id, which also orders it.
        status: The run status.
        conclusion: The run conclusion.
        head_sha: The commit it was triggered on.

    Returns:
        The run entry.
    """
    return run_entry(run_id, status=status, conclusion=conclusion, created=f"2027-01-15T07:0{run_id}:00Z", head_sha=head_sha)


SHORT = subject.validate("Deploy Backend", "10", "120", "60")


def test_a_frontend_only_commit_deploys_at_once_when_the_backend_it_contains_is_live() -> None:
    """A commit whose backend path filter matched nothing needs only the backend before it."""
    status, clock, lines = run_wait(scripted([own_run()]), settings(), LATE, FakeBranch([earlier(1, conclusion="failure"), earlier(2)]))
    assert status == 0
    assert clock.sleeps == []
    assert any("run 2" in line and "backend it needs is live" in line for line in lines)


@pytest.mark.parametrize("status", ["queued", "pending", "in_progress"])
def test_a_frontend_only_commit_waits_for_the_backend_it_contains(status: str) -> None:
    """An earlier pass does not release the SPA while a newer contained backend is still deploying."""
    branch = FakeBranch([earlier(1), earlier(2, status=status, conclusion=None)], [earlier(1), earlier(2)])
    status_code, clock, _ = run_wait(scripted([own_run()]), settings(), LATE, branch)
    assert status_code == 0
    assert clock.sleeps == [120]


def test_a_frontend_only_commit_fails_when_the_backend_it_contains_failed() -> None:
    """The SPA would call an API that never went live."""
    status, clock, lines = run_wait(scripted([own_run()]), settings(), LATE, FakeBranch([earlier(1), earlier(2, conclusion="failure")]))
    assert status == 1
    assert clock.sleeps == []
    assert any("run 2" in line and "concluded failure" in line for line in lines)


@pytest.mark.parametrize("conclusion", ["cancelled", "failure"])
def test_a_newer_backend_stands_in_for_the_contained_one(conclusion: str) -> None:
    """The live case: 5fea261 is frontend only and contains 8edc90e, whose backend run was cancelled."""
    going = successor(3, status="queued", conclusion=None)
    branch = FakeBranch([earlier(1), earlier(2, conclusion=conclusion), going], [earlier(1), earlier(2, conclusion=conclusion), successor(3)])
    status, clock, _ = run_wait(scripted([own_run()]), settings(), LATE, branch)
    assert status == 0
    assert clock.sleeps == [120]


def test_a_cancelled_contained_backend_with_no_successor_fails_at_the_timeout() -> None:
    """The pass before the cancelled run does not hold the cancelled run's code."""
    status, clock, _ = run_wait(scripted([own_run()]), SHORT, LATE, FakeBranch([earlier(1), earlier(2, conclusion="cancelled")]))
    assert status == 1
    assert clock.sleeps


@pytest.mark.parametrize("idle", ["skipped", "neutral"])
@pytest.mark.parametrize(("before", "expected"), [("success", 0), ("failure", 1)])
def test_an_idle_run_leaves_the_decision_to_the_deploy_before_it(idle: str, before: str, expected: int) -> None:
    """A skipped or neutral run, on an earlier commit or this one, is as if it did not exist."""
    history = [earlier(1, conclusion=before), earlier(2, conclusion=idle)]
    assert run_wait(scripted([own_run()]), settings(), LATE, FakeBranch(history))[0] == expected
    assert run_wait(scripted([own_run(), run_entry(1, conclusion=idle)]), settings(), LATE, FakeBranch(history))[0] == expected


@pytest.mark.parametrize(
    "history",
    [
        [],
        [earlier(1, head_sha=UNRELATED)],
        [successor(2)],
        [{**earlier(1), "event": "pull_request"}],
        [{**earlier(1), "head_repository": {"full_name": "fork/r"}}],
        [{**earlier(1), "head_repository": None}],
        [{**earlier(1), "head_branch": "other"}],
    ],
    ids=["none", "unrelated", "only-newer", "pull-request", "fork", "no-head-repository", "other-branch"],
)
def test_an_unknown_contained_backend_fails_closed(history: list[dict[str, object]]) -> None:
    """With no trusted backend run on a contained commit, nothing shows the API is live."""
    status, clock, lines = run_wait(scripted([own_run()]), settings(), LATE, FakeBranch(history))
    assert status == 1
    assert clock.sleeps == []
    assert any("nothing shows that the backend is live" in line for line in lines)


def test_a_stand_in_for_the_contained_backend_is_the_same_workflow() -> None:
    """A newer run of another workflow file with the same name does not release the SPA."""
    branch = FakeBranch([earlier(1, conclusion="failure"), successor(2, workflow_id=8)])
    assert run_wait(scripted([own_run()]), settings(), LATE, branch)[0] == 1


def test_an_answer_without_this_deploys_own_run_is_read_again() -> None:
    """An answer that lacks the run asking cannot show that the commit has no backend run."""
    branch = FakeBranch([earlier(1)])
    status, clock, _ = run_wait(scripted([], [own_run(), run_entry(1, conclusion="failure")]), settings(), LATE, branch)
    assert status == 1
    assert clock.sleeps == [120]
    assert branch.compared == []


def test_a_grace_that_ends_during_a_read_does_not_fail_the_deploy() -> None:
    """One poll uses one time, so a slow read cannot end the grace without reading the history."""
    clock = FakeClock(subject.parse_timestamp("2027-01-15T08:00:59Z") + 0.6)
    branch = FakeBranch([earlier(1)])

    def slow_read() -> subject.Payload:
        """Answer with this deploy's own run after 0.8 seconds.

        Returns:
            The payload.
        """
        clock.now += 0.8
        return {"total_count": 1, "workflow_runs": [own_run()]}

    reader = subject.RunReader(commit=slow_read, branch=branch.runs, relate=branch.relate, history=branch.history)
    assert subject.wait(reader, settings(), "main", OWN_RUN, clock=clock.time, sleep=clock.sleep, log=lambda _: None) == 0
    assert clock.sleeps == [120]


def test_no_backend_run_inside_the_grace_is_read_again() -> None:
    """Runs for one push appear seconds apart, so a missing run is read again before it counts as absent."""
    start = subject.parse_timestamp("2027-01-15T08:00:10Z")
    status, clock, _ = run_wait(scripted([own_run()], [own_run(), run_entry(1)]), settings(), start)
    assert status == 0
    assert clock.sleeps == [120]


def test_the_newest_run_of_a_workflow_decides() -> None:
    """A re-run that passed after a failed run lets the SPA deploy."""
    runs = [own_run(), run_entry(1, conclusion="failure"), run_entry(2, created="2027-01-15T08:05:00Z")]
    status, _, _ = run_wait(scripted(runs), settings(), LATE)
    assert status == 0


def test_runs_on_another_branch_never_count() -> None:
    """A staging run on the same sha neither satisfies nor blocks a production SPA deploy."""
    runs = [own_run(), run_entry(1, branch="staging", status="in_progress", conclusion=None)]
    status, clock, _ = run_wait(scripted(runs), settings(), LATE, FakeBranch([earlier(1)]))
    assert status == 0
    assert clock.sleeps == []


def test_every_named_workflow_is_waited_on() -> None:
    """With two backend workflows, a pending second one keeps the wait going."""
    pending = [own_run(), run_entry(1), run_entry(2, name="Deploy Worker", status="queued", conclusion=None)]
    done = [own_run(), run_entry(1), run_entry(2, name="Deploy Worker")]
    status, clock, _ = run_wait(scripted(pending, done), settings("Deploy Backend\nDeploy Worker\n"), LATE)
    assert status == 0
    assert clock.sleeps == [120]


def test_the_wait_is_bounded() -> None:
    """A backend run that never finishes fails the SPA deploy once backend-wait-minutes is spent."""
    pending = [own_run(), run_entry(1, status="in_progress", conclusion=None)]
    status, clock, lines = run_wait(scripted(pending), subject.validate("Deploy Backend", "10", "120", "60"), LATE)
    assert status == 1
    assert sum(clock.sleeps) <= 10 * 60
    assert all(seconds >= 120 for seconds in clock.sleeps)
    assert any("Waited 10 minutes" in line for line in lines)


def test_a_transient_api_error_is_retried() -> None:
    """A 5xx or rate limit answer is read again at the next poll."""
    answers: list[object] = [subject.TransientFetchError("HTTP 502"), [own_run(), run_entry(1)]]

    def fetch() -> subject.Payload:
        """Raise once, then answer.

        Returns:
            The payload.

        Raises:
            TransientFetchError: On the first read.
        """
        answer = answers.pop(0)
        if isinstance(answer, subject.TransientFetchError):
            raise answer
        assert isinstance(answer, list)
        return {"workflow_runs": answer}

    status, clock, _ = run_wait(fetch, settings(), LATE)
    assert status == 0
    assert clock.sleeps == [120]


def test_a_refused_read_fails_with_the_permission_to_grant() -> None:
    """A token without actions: read fails at once and names the grant."""

    def fetch() -> subject.Payload:
        """Refuse the read.

        Raises:
            FetchError: Always.
        """
        message = "HTTP 403. The job that calls spa-deploy.yml with backend-workflows must grant actions: read."
        raise subject.FetchError(message)

    status, clock, lines = run_wait(fetch, settings(), LATE)
    assert status == 1
    assert clock.sleeps == []
    assert any("actions: read" in line for line in lines)


@pytest.mark.parametrize(
    ("workflows", "wait_minutes", "poll_seconds", "grace"),
    [
        ("", "90", "120", "60"),
        ("Deploy Backend", "0", "120", "60"),
        ("Deploy Backend", "111", "120", "60"),
        ("Deploy Backend", "90", "119", "60"),
        ("Deploy Backend", "90", "120", "soon"),
    ],
)
def test_out_of_range_settings_are_refused(workflows: str, wait_minutes: str, poll_seconds: str, grace: str) -> None:
    """Polling faster than 120 s, a wait past the job timeout, or no workflow is refused."""
    with pytest.raises(ValueError, match=r"."):
        subject.validate(workflows, wait_minutes, poll_seconds, grace)


def test_main_refuses_a_fast_poll_without_calling_the_api(capsys: pytest.CaptureFixture[str]) -> None:
    """The command line validates before it reads anything."""
    arguments = ["--repository", "o/r", "--sha", SHA, "--branch", "main", "--run-id", "1", "--workflows", "Deploy Backend"]
    status = subject.main([*arguments, "--wait-minutes", "90", "--poll-seconds", "30", "--grace-seconds", "60"])
    assert status == 1
    assert "at least 120" in capsys.readouterr().out


class RunsHandler(http.server.BaseHTTPRequestHandler):
    """Answers the list-workflow-runs path with a canned status and body."""

    status = 200
    body: bytes = b"{}"
    paths: ClassVar[list[str]] = []
    authorizations: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        """Answer one GET."""
        type(self).paths.append(self.path)
        type(self).authorizations.append(self.headers.get("Authorization", ""))
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Keep the test output quiet.

        Args:
            format: The message format.
            args: Its arguments.
        """


@pytest.fixture
def api() -> Iterator[str]:
    """Serve a fake GitHub API on a free local port.

    Yields:
        The API root URL.
    """
    RunsHandler.paths = []
    RunsHandler.authorizations = []
    server = http.server.HTTPServer(("127.0.0.1", 0), RunsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_the_fetcher_reads_the_runs_on_the_commit(api: str) -> None:
    """The fetcher asks for the runs by head_sha with the job token."""
    RunsHandler.status = 200
    RunsHandler.body = json.dumps({"workflow_runs": [run_entry(1)]}).encode()
    payload = subject.github_fetcher(api, "o/r", SHA, "token-value")()
    assert subject.parse_runs(payload)[0].run_id == 1
    assert RunsHandler.paths == [f"/repos/o/r/actions/runs?head_sha={SHA}&per_page=100"]
    assert RunsHandler.authorizations == ["Bearer token-value"]


def test_the_fetcher_turns_a_403_into_a_permission_error(api: str) -> None:
    """A refused read is not retried for the whole wait."""
    RunsHandler.status = 403
    RunsHandler.body = b'{"message": "Resource not accessible by integration"}'
    with pytest.raises(subject.FetchError, match="actions: read"):
        subject.github_fetcher(api, "o/r", SHA, "token-value")()


def test_the_fetcher_retries_a_server_error(api: str) -> None:
    """A 5xx is transient."""
    RunsHandler.status = 502
    RunsHandler.body = b"{}"
    with pytest.raises(subject.TransientFetchError):
        subject.github_fetcher(api, "o/r", SHA, "token-value")()


def test_the_branch_fetcher_reads_runs_created_since_the_cancelled_run(api: str) -> None:
    """The branch read filters by branch and creation time with the job token."""
    RunsHandler.status = 200
    RunsHandler.body = json.dumps({"workflow_runs": [run_entry(2, head_sha=NEWER)]}).encode()
    fetch = subject.github_branch_fetcher(api, "o/r", "staging", "token-value")
    payload = fetch(subject.parse_timestamp("2027-01-15T08:00:00Z"))
    assert subject.parse_runs(payload)[0].head_sha == NEWER
    assert RunsHandler.paths == ["/repos/o/r/actions/runs?branch=staging&created=%3E%3D2027-01-15T08%3A00%3A00Z&per_page=100"]
    assert RunsHandler.authorizations == ["Bearer token-value"]


@pytest.mark.parametrize(("answer", "expected"), [("ahead", "contains"), ("identical", "contains"), ("behind", "contained"), ("diverged", "unrelated"), (None, "unrelated")])
def test_the_relation_reads_the_compare_status(api: str, answer: str | None, expected: str) -> None:
    """A head contains the commit when it is the commit or ahead of it, and is contained when behind."""
    RunsHandler.status = 200
    RunsHandler.body = json.dumps({"status": answer}).encode()
    assert subject.github_relation(api, "o/r", SHA, "token-value")(NEWER) == expected
    assert RunsHandler.paths == [f"/repos/o/r/compare/{SHA}...{NEWER}?per_page=1"]


def test_the_relation_treats_unrelated_history_as_not_contained(api: str) -> None:
    """GitHub answers 404 for commits that share no history."""
    RunsHandler.status = 404
    RunsHandler.body = b'{"message": "No common ancestor"}'
    assert subject.github_relation(api, "o/r", SHA, "token-value")(UNRELATED) == "unrelated"


def test_the_relation_names_the_permission_on_a_refusal(api: str) -> None:
    """A refused compare fails with the grant it needs."""
    RunsHandler.status = 403
    RunsHandler.body = b'{"message": "Resource not accessible by integration"}'
    with pytest.raises(subject.FetchError, match="contents: read"):
        subject.github_relation(api, "o/r", SHA, "token-value")(NEWER)


def test_the_history_reads_one_workflow_by_its_id(api: str) -> None:
    """The workflow is looked up by name once, then its own runs on the branch are read."""
    RunsHandler.status = 200
    RunsHandler.body = json.dumps({"workflows": [{"id": 7, "name": "Deploy Backend"}, {"id": 8, "name": "CI"}], "workflow_runs": [run_entry(1)]}).encode()
    fetch = subject.github_history_fetcher(api, "o/r", "staging", "token-value")
    assert subject.parse_runs(fetch("Deploy Backend"))[0].run_id == 1
    fetch("Deploy Backend")
    runs = "/repos/o/r/actions/workflows/7/runs?branch=staging&per_page=100"
    assert RunsHandler.paths == ["/repos/o/r/actions/workflows?per_page=100", runs, runs]


@pytest.mark.parametrize("listed", [[], [{"id": 7, "name": "Deploy Backend"}, {"id": 8, "name": "Deploy Backend"}]])
def test_an_unknown_or_ambiguous_workflow_name_fails(api: str, listed: list[dict[str, object]]) -> None:
    """A misspelled backend-workflows name must not read as a backend with nothing to deploy."""
    RunsHandler.status = 200
    RunsHandler.body = json.dumps({"workflows": listed}).encode()
    with pytest.raises(subject.FetchError, match="are named Deploy Backend"):
        subject.github_history_fetcher(api, "o/r", "staging", "token-value")("Deploy Backend")


def load_workflow() -> dict[object, object]:
    """Parse spa-deploy.yml.

    Returns:
        The parsed workflow document.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def jobs() -> dict[str, dict[str, object]]:
    """Return the workflow's jobs.

    Returns:
        Job id mapped to the job.
    """
    found = load_workflow()["jobs"]
    assert isinstance(found, dict)
    return found


def test_the_deploy_waits_on_the_backend_job_and_never_runs_after_it_fails() -> None:
    """The deploy needs the wait and runs only when it passed or was skipped for an empty input."""
    deploy = jobs()["deploy"]
    assert deploy["needs"] == ["wait-backend", "staging-turn"]
    condition = str(deploy["if"])
    assert "needs.wait-backend.result == 'success'" in condition
    assert "needs.wait-backend.result == 'skipped'" in condition
    assert "!= 'failure'" not in condition


def test_the_wait_runs_only_when_backend_workflows_is_set() -> None:
    """Callers that pass nothing keep deploying at once."""
    workflow = load_workflow()
    inputs = workflow[True]["workflow_call"]["inputs"]  # type: ignore[index]
    assert inputs["backend-workflows"]["default"] == ""
    assert inputs["backend-poll-seconds"]["default"] >= subject.MINIMUM_POLL_SECONDS
    assert inputs["backend-wait-minutes"]["default"] <= subject.MAXIMUM_WAIT_MINUTES
    assert jobs()["wait-backend"]["if"] == "inputs.backend-workflows != ''"


def test_the_wait_fits_inside_its_job_timeout() -> None:
    """The longest wait the script accepts ends before the job is killed."""
    timeout = jobs()["wait-backend"]["timeout-minutes"]
    assert isinstance(timeout, int)
    assert timeout > subject.MAXIMUM_WAIT_MINUTES + subject.MINIMUM_POLL_SECONDS / 60


def test_existing_callers_need_no_new_permission() -> None:
    """No permission is declared that a caller granting only contents and id-token would be refused.

    A declared actions: read fails every caller that does not grant it, even with the job
    skipped, so the wait job inherits the caller's grant and the deploy job keeps its own.
    """
    workflow = load_workflow()
    assert "permissions" not in workflow
    assert "permissions" not in jobs()["wait-backend"]
    assert jobs()["deploy"]["permissions"] == {"id-token": "write", "contents": "read"}


def test_the_wait_step_runs_the_checked_out_script_with_the_job_token() -> None:
    """The step passes the inputs through and reads with github.token."""
    steps = jobs()["wait-backend"]["steps"]
    assert isinstance(steps, list)
    checkout = next(step for step in steps if step.get("name") == "Check out the wait script")
    assert checkout["with"]["sparse-checkout"] == "tools/spa-deploy"
    wait_step = steps[-1]
    assert wait_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "tools/spa-deploy/backend_wait.py" in wait_step["run"]
    assert '--poll-seconds "$POLL_SECONDS"' in wait_step["run"]
