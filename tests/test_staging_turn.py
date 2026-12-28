"""Behaviour of actions/staging-turn and the deploy jobs that wait on it (PLAT-1076)."""

from __future__ import annotations

import http.server
import json
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
ACTION = ROOT / "actions" / "staging-turn"
sys.path.insert(0, str(ACTION))

import staging_turn as subject  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterator

SHA = "a" * 40
OLDER = "b" * 40
OLDEST = "c" * 40
NEWER = "d" * 40
OWN_RUN = 900
NOW = 1_800_000_000.0
DEPLOY_JOBS = {
    "lambda-api-deploy.yml": "deploy",
    "spa-deploy.yml": "deploy",
    "lambda-domains-deploy.yml": "deploy-images",
}


@dataclass
class Clock:
    """A clock that only moves when the wait sleeps.

    Attributes:
        now: The current time.
        sleeps: Every sleep asked for.
    """

    now: float = NOW
    sleeps: list[float] = field(default_factory=list[float])

    def read(self) -> float:
        """Return the current time.

        Returns:
            Seconds since the epoch.
        """
        return self.now

    def sleep(self, seconds: float) -> None:
        """Move the clock on.

        Args:
            seconds: How far.
        """
        self.sleeps.append(seconds)
        self.now += seconds


@dataclass
class FakeReader:
    """Answers the wait from memory.

    Attributes:
        runs: The deploy runs on staging.
        suites: The suite checks by commit.
        taken: Whether an earlier job of this run took the turn.
        finishes_after: How many single-check reads say unfinished before one says finished.
        errors: Errors to raise from the first reads, in turn.
        listings: How many times the deploys were listed.
    """

    runs: list[subject.DeployRun] = field(default_factory=list[subject.DeployRun])
    suites: dict[str, list[subject.SuiteCheck]] = field(default_factory=dict[str, list[subject.SuiteCheck]])
    taken: bool = False
    finishes_after: int = 0
    errors: list[Exception] = field(default_factory=list[Exception])
    listings: int = 0

    def ancestors(self) -> list[str]:
        """List the commits before the deployed one.

        Returns:
            Two older commits, newest first.
        """
        if self.errors:
            raise self.errors.pop(0)
        return [OLDER, OLDEST]

    def turn_taken(self) -> bool:
        """Tell whether the turn was taken.

        Returns:
            The configured answer.
        """
        return self.taken

    def deploys(self) -> list[subject.DeployRun]:
        """List the deploy runs.

        Returns:
            The configured runs.
        """
        self.listings += 1
        return self.runs

    def checks(self, sha: str) -> list[subject.SuiteCheck]:
        """List the suite checks on a commit.

        Args:
            sha: The commit.

        Returns:
            The configured checks.
        """
        return self.suites.get(sha, [])

    def check_finished(self, check_id: int) -> bool:
        """Tell whether a check has finished, completing it once it has.

        Args:
            check_id: The check.

        Returns:
            True after finishes_after reads.
        """
        if self.finishes_after > 0:
            self.finishes_after -= 1
            return False
        for sha, checks in self.suites.items():
            self.suites[sha] = [suite("completed", check_id=check.check_id) if check.check_id == check_id else check for check in checks]
        return True


def deploy(sha: str, *, status: str = "completed", conclusion: str = "success", ago: float = 3600, run_id: int = 1) -> subject.DeployRun:
    """Build one deploy run.

    Args:
        sha: The commit it deploys.
        status: The run status.
        conclusion: The run conclusion.
        ago: How long ago it last changed, in seconds.
        run_id: The run id.

    Returns:
        The run.
    """
    return subject.DeployRun(run_id, "Deploy Backend", sha, status, conclusion if status == "completed" else "", NOW - ago)


def suite(status: str, *, ago: float = 0, check_id: int = 5) -> subject.SuiteCheck:
    """Build one suite check.

    Args:
        status: The check status.
        ago: How long ago it last changed, in seconds.
        check_id: The check id.

    Returns:
        The check.
    """
    return subject.SuiteCheck(check_id, status, NOW - ago, "https://example.test/run")


def run_wait(reader: FakeReader) -> tuple[bool, Clock, str]:
    """Run the wait on a fake clock.

    Args:
        reader: The answers.

    Returns:
        Whether staging was free, the clock and the log.
    """
    clock = Clock()
    lines: list[str] = []
    free = subject.wait(reader, OWN_RUN, clock=clock.read, sleep=clock.sleep, log=lines.append)
    return free, clock, "\n".join(lines)


def test_a_quiet_staging_is_free_at_once() -> None:
    """A deploy with nothing older in flight waits for nothing."""
    free, clock, _ = run_wait(FakeReader(runs=[deploy(OLDER)], suites={OLDER: [suite("completed", ago=60)]}))
    assert free
    assert clock.sleeps == []


@pytest.mark.parametrize("sha", [OLDER, OLDEST])
def test_the_suite_on_an_older_commit_finishes_first(sha: str) -> None:
    """The deploy waits out the suite, reading only that check while it runs."""
    reader = FakeReader(suites={sha: [suite("in_progress")]}, finishes_after=3)
    free, clock, log = run_wait(reader)
    assert free
    assert clock.sleeps == [subject.POLL_SECONDS] * 4
    assert reader.listings == 2
    assert f"verifying older commit {sha[:7]}" in log


@pytest.mark.parametrize("status", ["queued", "pending", "in_progress"])
def test_an_older_deploy_goes_first(status: str) -> None:
    """An unfinished deploy of an older commit is waited on."""
    hold = subject.find_hold(FakeReader(runs=[deploy(OLDER, status=status)]), OWN_RUN, NOW)
    assert hold is not None
    assert "still deploying older commit" in hold.reason


@pytest.mark.parametrize("run", [deploy(NEWER, status="in_progress"), deploy(SHA, status="in_progress"), deploy(OLDER, status="in_progress", run_id=OWN_RUN)])
def test_only_older_commits_are_waited_on(run: subject.DeployRun) -> None:
    """A newer commit's deploy, a sibling's and this very run never hold it, so waits cannot deadlock."""
    assert subject.find_hold(FakeReader(runs=[run]), OWN_RUN, NOW) is None


def test_a_suite_about_to_start_is_waited_on() -> None:
    """A deploy that just landed gets the time its suite needs to open its check."""
    hold = subject.find_hold(FakeReader(runs=[deploy(OLDER, ago=30)]), OWN_RUN, NOW)
    assert hold is not None
    assert "has not started yet" in hold.reason


@pytest.mark.parametrize(
    ("run", "checks"),
    [
        (deploy(OLDER, ago=subject.SUITE_START_SECONDS + 1), []),
        (deploy(OLDER, ago=30, conclusion="failure"), []),
        (deploy(OLDER, ago=30, conclusion="cancelled"), []),
        (deploy(OLDER, ago=120), [suite("completed", ago=20)]),
    ],
)
def test_no_suite_is_expected(run: subject.DeployRun, checks: list[subject.SuiteCheck]) -> None:
    """A deploy that landed long ago, did not land or already has its verdict holds nothing."""
    assert subject.find_hold(FakeReader(runs=[run], suites={OLDER: checks}), OWN_RUN, NOW) is None


def test_a_second_deploy_job_of_the_same_run_goes_straight_on() -> None:
    """One run takes one turn, however many deploy jobs it has."""
    reader = FakeReader(suites={OLDER: [suite("in_progress")]}, taken=True)
    free, clock, _ = run_wait(reader)
    assert free
    assert clock.sleeps == []


def test_the_wait_runs_out_and_deploys_with_a_warning() -> None:
    """A suite that never ends delays the deploy, never blocks it."""
    free, clock, log = run_wait(FakeReader(suites={OLDER: [suite("in_progress")]}, finishes_after=10_000))
    assert not free
    assert sum(clock.sleeps) <= subject.WAIT_SECONDS
    assert "::warning::" in log


def test_a_failed_read_is_tried_again() -> None:
    """An outage is waited through."""
    free, clock, _ = run_wait(FakeReader(errors=[subject.ReadError("HTTP 502")]))
    assert free
    assert clock.sleeps == [subject.POLL_SECONDS]


def test_a_refused_read_deploys_at_once() -> None:
    """A token that may not read never will, so the wait does not burn its whole time."""
    free, clock, log = run_wait(FakeReader(errors=[subject.RefusedError("HTTP 403")]))
    assert not free
    assert clock.sleeps == []
    assert "::warning::" in log


class ApiHandler(http.server.BaseHTTPRequestHandler):
    """Serves canned REST answers.

    Attributes:
        answers: The status, headers and body by path prefix.
        requested: Every path asked for.
    """

    answers: ClassVar[dict[str, tuple[int, dict[str, str], object]]] = {}
    requested: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        """Answer one read."""
        self.requested.append(self.path)
        status, headers, body = next(
            (answer for prefix, answer in self.answers.items() if self.path.startswith(prefix)),
            (404, {}, {"message": "Not Found"}),
        )
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Stay quiet.

        Args:
            format: Unused.
            *args: Unused.
        """


@pytest.fixture
def api() -> Iterator[str]:
    """Serve the canned answers on a local port.

    Yields:
        The API root.
    """
    ApiHandler.answers = {}
    ApiHandler.requested = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ApiHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def github_reader(api: str) -> subject.GitHubReader:
    """Build a reader on the local API.

    Args:
        api: The API root.

    Returns:
        The reader.
    """
    return subject.GitHubReader(api, "o/r", SHA, OWN_RUN, ["Deploy Backend"], "token")


def test_the_reader_parses_what_github_answers(api: str) -> None:
    """Commits, deploys, checks and jobs come back typed and filtered."""
    run = {"id": 1, "name": "Deploy Backend", "head_sha": OLDER, "status": "completed", "conclusion": "success", "updated_at": "2027-01-15T08:00:00Z"}
    check = {
        "id": 5,
        "status": "completed",
        "started_at": "2027-01-15T07:00:00Z",
        "completed_at": "2027-01-15T08:00:00Z",
        "details_url": "https://example.test/run",
        "app": {"slug": "github-actions"},
    }
    ApiHandler.answers = {
        "/repos/o/r/commits?": (200, {}, [{"sha": SHA}, {"sha": OLDER}]),
        "/repos/o/r/actions/runs?": (200, {}, {"workflow_runs": [run, {**run, "id": 2, "name": "CI"}]}),
        f"/repos/o/r/commits/{OLDER}/check-runs": (200, {}, {"check_runs": [check, {**check, "id": 6, "app": {"slug": "other"}}]}),
        "/repos/o/r/check-runs/5": (200, {}, check),
        f"/repos/o/r/actions/runs/{OWN_RUN}/jobs": (200, {}, {"jobs": [{"name": f"Deploy / {subject.TURN_JOB}", "conclusion": "success"}]}),
    }
    reader = github_reader(api)
    assert reader.ancestors() == [OLDER]
    assert reader.deploys() == [subject.DeployRun(1, "Deploy Backend", OLDER, "completed", "success", NOW)]
    assert reader.checks(OLDER) == [subject.SuiteCheck(5, "completed", NOW, "https://example.test/run")]
    assert reader.check_finished(5)
    assert reader.turn_taken()


@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (403, {}, subject.RefusedError),
        (404, {}, subject.RefusedError),
        (403, {"x-ratelimit-remaining": "0"}, subject.ReadError),
        (403, {"retry-after": "60"}, subject.ReadError),
        (502, {}, subject.ReadError),
    ],
)
def test_refusals_are_told_apart_from_outages(api: str, status: int, headers: dict[str, str], error: type[Exception]) -> None:
    """Only an answer that will not change ends the wait early."""
    ApiHandler.answers = {"/repos/o/r/commits": (status, headers, {})}
    with pytest.raises(error):
        github_reader(api).ancestors()


@pytest.mark.parametrize(
    ("text", "names"),
    [('["Deploy Backend", "Frontend Deploy"]', ("Deploy Backend", "Frontend Deploy")), ("[]", ()), ("", ()), ("nope", ()), ("{}", ())],
)
def test_the_workflow_names_are_parsed(text: str, names: tuple[str, ...]) -> None:
    """Anything but a list of names means none are known."""
    assert subject.parse_workflows(text) == names


def test_a_short_sha_is_refused() -> None:
    """Only a full commit sha reaches an API path."""
    assert subject.main(["--repository", "o/r", "--sha", "abc", "--run-id", "1", "--workflows", "[]"]) == 1


def workflow_jobs(name: str) -> dict[str, dict[str, object]]:
    """Load one workflow's jobs.

    Args:
        name: The file name.

    Returns:
        The jobs by id.
    """
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]


@pytest.mark.parametrize(("name", "job"), DEPLOY_JOBS.items())
def test_every_shared_deploy_takes_a_turn_first(name: str, job: str) -> None:
    """The deploy job hangs off the turn, runs whatever the turn said and the turn never fails the run."""
    jobs = workflow_jobs(name)
    turn = jobs["staging-turn"]
    needs = jobs[job]["needs"]
    assert needs == "staging-turn" or (isinstance(needs, list) and "staging-turn" in needs)
    assert "!cancelled()" in str(jobs[job]["if"])
    assert "staging-turn" not in str(jobs[job]["if"])
    assert turn["name"] == subject.TURN_JOB
    assert turn["continue-on-error"] is True
    assert turn["permissions"] == {"contents": "read"}
    assert isinstance(turn["timeout-minutes"], int)
    assert turn["timeout-minutes"] * 60 > subject.WAIT_SECONDS + subject.POLL_SECONDS


@pytest.mark.parametrize("name", DEPLOY_JOBS)
def test_only_a_push_to_staging_waits(name: str) -> None:
    """Production and hand-dispatched deploys never wait."""
    condition = str(workflow_jobs(name)["staging-turn"]["if"])
    assert "github.event_name == 'push' && github.ref_name == 'staging'" in condition


def test_the_e2e_step_knows_the_deploy_jobs_by_name() -> None:
    """The supersede step matches the names the shared deploy jobs really have."""
    script = (WORKFLOWS / "e2e.yml").read_text(encoding="utf-8")
    for name, job in DEPLOY_JOBS.items():
        title = str(workflow_jobs(name)[job]["name"]).replace("${{ inputs.environment }}", "staging")
        assert title in script
        assert name.removesuffix(".yml") in script
