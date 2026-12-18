"""Behaviour of spa-deploy.yml's backend wait and tools/spa-deploy/backend_wait.py behind it (PLAT-737)."""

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
) -> dict[str, object]:
    """Build one workflow run as the list-workflow-runs API answers it.

    Args:
        run_id: The run id.
        name: The workflow name.
        status: The run status.
        conclusion: The run conclusion, None while it is not completed.
        branch: The head branch.
        created: The created_at timestamp.

    Returns:
        The run entry.
    """
    return {
        "id": run_id,
        "name": name,
        "head_branch": branch,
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


def run_wait(fetch: subject.Fetcher, wait_settings: subject.Settings, now: float) -> tuple[int, FakeClock, list[str]]:
    """Run the wait against a fake clock.

    Args:
        fetch: The fetcher.
        wait_settings: The settings.
        now: The starting time.

    Returns:
        The exit status, the clock and the log lines.
    """
    clock = FakeClock(now)
    lines: list[str] = []
    status = subject.wait(fetch, wait_settings, "main", OWN_RUN, clock=clock.time, sleep=clock.sleep, log=lines.append)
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


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out", "action_required", "startup_failure"])
def test_every_unpassed_conclusion_fails(conclusion: str) -> None:
    """Only success, skipped and neutral count as passed."""
    status, _, _ = run_wait(scripted([own_run(), run_entry(1, conclusion=conclusion)]), settings(), LATE)
    assert status == 1


def test_no_backend_run_after_the_grace_means_nothing_to_deploy() -> None:
    """A frontend only commit, whose backend path filter matched nothing, deploys without waiting."""
    status, clock, lines = run_wait(scripted([own_run()]), settings(), LATE)
    assert status == 0
    assert clock.sleeps == []
    assert any("nothing to deploy" in line for line in lines)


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
    status, clock, _ = run_wait(scripted(runs), settings(), LATE)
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
    assert deploy["needs"] == "wait-backend"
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
