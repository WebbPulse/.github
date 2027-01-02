"""Behaviour of actions/staging-turn and the workflows that run it (PLAT-1076)."""

from __future__ import annotations

import http.server
import json
import sys
import threading
from dataclasses import dataclass, field, replace
from itertools import pairwise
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
OWN = subject.OwnDeploy(OWN_RUN, "Deploy Backend", SHA)


@dataclass
class FakeReader:
    """Answers the judge from memory.

    Attributes:
        runs: The deploy runs on staging.
        suites: The suite checks by commit.
        error: The error the first read raises, if any.
        queued_suite: When the one unfinished e2e run was created, if there is one.
        backend_waiters: The SPA deploy runs holding for a backend deploy.
        older: The commits before the deployed one, newest first.
        checked: The commits whose suite checks were read.
    """

    runs: list[subject.DeployRun] = field(default_factory=list[subject.DeployRun])
    suites: dict[str, list[subject.SuiteCheck]] = field(default_factory=dict[str, list[subject.SuiteCheck]])
    error: Exception | None = None
    queued_suite: float | None = None
    backend_waiters: frozenset[int] = frozenset()
    older: list[str] = field(default_factory=lambda: [OLDER, OLDEST])
    checked: list[str] = field(default_factory=list[str])

    def ancestors(self) -> list[str]:
        """List the commits before the deployed one.

        Returns:
            The configured commits, newest first.
        """
        if self.error is not None:
            raise self.error
        return self.older

    def deploys(self) -> list[subject.DeployRun]:
        """List the deploy runs.

        Returns:
            The configured runs.
        """
        return self.runs

    def checks(self, sha: str) -> list[subject.SuiteCheck]:
        """List the suite checks on a commit.

        Args:
            sha: The commit.

        Returns:
            The configured checks.
        """
        self.checked.append(sha)
        return self.suites.get(sha, [])

    def suite_starting(self, since: float) -> bool:
        """Tell whether the configured e2e run started since a time.

        Args:
            since: The earliest creation time.

        Returns:
            Whether it did.
        """
        return self.queued_suite is not None and self.queued_suite >= since

    def waits_for_backend(self, run_id: int) -> bool:
        """Tell whether a run is configured as holding for a backend deploy.

        Args:
            run_id: The run.

        Returns:
            Whether it is.
        """
        return run_id in self.backend_waiters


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


def suite(status: str, *, ago: float = 0) -> subject.SuiteCheck:
    """Build one suite check.

    Args:
        status: The check status.
        ago: How long ago it last changed, in seconds.

    Returns:
        The check.
    """
    return subject.SuiteCheck(status, NOW - ago, "https://example.test/run")


def judge(reader: FakeReader, *, last: bool = False) -> tuple[bool, str]:
    """Judge one turn at NOW.

    Args:
        reader: The answers.
        last: Whether no later check follows.

    Returns:
        Whether to hold, and the log line.
    """
    return subject.judge(reader, OWN, NOW, last=last)


def test_a_quiet_staging_is_free_at_once() -> None:
    """A deploy with nothing older in flight is not held."""
    held, _ = judge(FakeReader(runs=[deploy(OLDER)], suites={OLDER: [suite("completed", ago=60)]}))
    assert not held


@pytest.mark.parametrize("sha", [OLDER, OLDEST])
def test_the_suite_on_an_older_commit_finishes_first(sha: str) -> None:
    """An unfinished suite on any recent ancestor holds the deploy."""
    held, line = judge(FakeReader(suites={sha: [suite("in_progress")]}))
    assert held
    assert f"verifying older commit {sha[:7]}" in line


@pytest.mark.parametrize("status", ["queued", "pending", "waiting", "in_progress"])
def test_an_older_deploy_goes_first(status: str) -> None:
    """An unfinished deploy of an older commit is waited on."""
    hold = subject.find_hold(FakeReader(runs=[deploy(OLDER, status=status)]), OWN, NOW)
    assert "still deploying older commit" in hold


@pytest.mark.parametrize("run", [deploy(NEWER, status="in_progress"), deploy(SHA, status="in_progress"), deploy(OLDER, status="in_progress", run_id=OWN_RUN)])
def test_only_older_commits_are_waited_on(run: subject.DeployRun) -> None:
    """A newer commit's deploy, a sibling's and this very run never hold it, so waits cannot deadlock."""
    assert subject.find_hold(FakeReader(runs=[run]), OWN, NOW) == ""


def test_a_suite_about_to_start_is_waited_on() -> None:
    """A deploy that just landed gets the time its suite needs to open its check."""
    hold = subject.find_hold(FakeReader(runs=[deploy(OLDER, ago=30)]), OWN, NOW)
    assert "has not started yet" in hold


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
    assert subject.find_hold(FakeReader(runs=[run], suites={OLDER: checks}), OWN, NOW) == ""


def test_a_suite_still_queued_for_a_runner_is_waited_on() -> None:
    """A landed deploy's suite run counts before it has a runner to open its check, however long that takes."""
    landed = subject.SUITE_START_SECONDS * 3
    waiting = FakeReader(runs=[deploy(OLDER, ago=landed)], queued_suite=NOW - landed + 5)
    assert "has not started yet" in subject.find_hold(waiting, OWN, NOW)
    unrelated = FakeReader(runs=[deploy(OLDER, ago=landed)], queued_suite=NOW - landed * 2)
    assert subject.find_hold(unrelated, OWN, NOW) == ""


def test_a_commit_already_partly_live_is_not_held() -> None:
    """Once one deploy of this commit landed, the older commit is gone and the rest go straight on."""
    own = deploy(SHA, status="in_progress", run_id=OWN_RUN)
    reader = FakeReader(runs=[own, deploy(SHA, run_id=901), deploy(OLDER, ago=30)], suites={OLDER: [suite("in_progress")]})
    assert subject.find_hold(reader, OWN, NOW) == ""


@pytest.mark.parametrize(
    ("own_on_older", "waiting", "held"),
    [("cancelled", True, False), ("failure", True, False), ("cancelled", False, True), ("success", True, True), (None, True, True)],
)
def test_an_older_spa_waiting_for_this_backend_does_not_hold_it(own_on_older: str | None, waiting: bool, held: bool) -> None:  # noqa: FBT001
    """Only an SPA deploy whose backend never went live is let past, or each would wait for the other."""
    spa = replace(deploy(OLDER, status="in_progress", run_id=5), name="Frontend Deploy")
    runs = [deploy(SHA, status="in_progress", run_id=OWN_RUN), spa]
    if own_on_older is not None:
        runs.append(deploy(OLDER, conclusion=own_on_older, run_id=4))
    reader = FakeReader(runs=runs, backend_waiters=frozenset({5}) if waiting else frozenset())
    assert bool(subject.find_hold(reader, OWN, NOW)) is held


@pytest.mark.parametrize(("conclusion", "held"), [("cancelled", False), ("success", True)])
def test_a_frontend_only_commit_waits_for_the_backend_before_it(conclusion: str, held: bool) -> None:  # noqa: FBT001
    """An SPA deploy with no backend run on its commit depends on the nearest one before it."""
    spa = replace(deploy(OLDER, status="in_progress", run_id=5), name="Frontend Deploy")
    runs = [deploy(SHA, status="in_progress", run_id=OWN_RUN), spa, deploy(OLDEST, conclusion=conclusion, run_id=4)]
    assert bool(subject.find_hold(FakeReader(runs=runs, backend_waiters=frozenset({5})), OWN, NOW)) is held


def test_a_burst_of_merges_does_not_hide_the_suite_it_would_spoil() -> None:
    """The commit on staging is found however many held or cancelled deploys came after it."""
    missed = [f"{number:040x}" for number in range(60)]
    runs = [deploy(sha, conclusion="cancelled", run_id=100 + number) for number, sha in enumerate(missed)]
    reader = FakeReader(runs=[*runs, deploy(OLDER)], suites={OLDER: [suite("in_progress")]}, older=[*missed, OLDER, OLDEST])
    assert "verifying older commit bbbbbbb" in subject.find_hold(reader, OWN, NOW)
    assert reader.checked == [OLDER]


def test_the_check_reads_are_bounded_and_keep_the_live_commit() -> None:
    """Commits that deploy nothing are read up to a limit, and the one on staging is always read."""
    quiet = [f"{number:040x}" for number in range(60)]
    reader = FakeReader(runs=[deploy(OLDER)], older=[*quiet, OLDER, OLDEST])
    assert subject.find_hold(reader, OWN, NOW) == ""
    assert reader.checked == [*quiet[: subject.MAX_CHECK_READS - 1], OLDER]


def test_an_spa_waiting_for_this_backend_is_let_past_when_this_run_is_not_listed() -> None:
    """The exception does not depend on GitHub listing the run that asks."""
    spa = replace(deploy(OLDER, status="in_progress", run_id=5), name="Frontend Deploy")
    reader = FakeReader(runs=[spa, deploy(OLDER, conclusion="cancelled", run_id=4)], backend_waiters=frozenset({5}))
    assert subject.find_hold(reader, OWN, NOW) == ""


def test_the_last_check_deploys_with_a_warning() -> None:
    """A suite that never ends delays the deploy, never blocks it."""
    held, line = judge(FakeReader(suites={OLDER: [suite("in_progress")]}), last=True)
    assert not held
    assert line.startswith("::warning::")


def test_an_outage_holds_until_the_next_check() -> None:
    """A read GitHub may answer later is asked again."""
    held, _ = judge(FakeReader(error=subject.ReadError("HTTP 502")))
    assert held


def test_a_refused_read_deploys_at_once() -> None:
    """A token that may not read never will, so the deploy is not held for it."""
    held, line = judge(FakeReader(error=subject.RefusedError("HTTP 403")))
    assert not held
    assert line.startswith("::warning::")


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
    return subject.GitHubReader(api, "o/r", SHA, ["Deploy Backend"], "token")


def test_the_reader_parses_what_github_answers(api: str) -> None:
    """Commits, deploys, checks and jobs come back typed and filtered."""
    run = {"id": 1, "name": "Deploy Backend", "head_sha": OLDER, "status": "completed", "conclusion": "success", "updated_at": "2027-01-15T08:00:00Z"}
    check = {
        "status": "completed",
        "started_at": "2027-01-15T07:00:00Z",
        "completed_at": "2027-01-15T08:00:00Z",
        "details_url": "https://example.test/run",
        "app": {"slug": "github-actions"},
    }
    ApiHandler.answers = {
        "/repos/o/r/commits?": (200, {}, [{"sha": SHA}, {"sha": OLDER}]),
        "/repos/o/r/actions/workflows?": (200, {}, {"workflows": [{"id": 7, "name": "Deploy Backend"}, {"id": 8, "name": "CI"}]}),
        "/repos/o/r/actions/workflows/7/runs?": (200, {}, {"workflow_runs": [run, {**run, "id": 3, "event": "pull_request"}]}),
        f"/repos/o/r/commits/{OLDER}/check-runs": (200, {}, {"check_runs": [check, {**check, "app": {"slug": "other"}}]}),
    }
    reader = github_reader(api)
    assert reader.ancestors() == [OLDER]
    assert reader.deploys() == [subject.DeployRun(1, "Deploy Backend", OLDER, "completed", "success", NOW)]
    assert "/repos/o/r/commits?sha=" + SHA + "&per_page=100" in ApiHandler.requested
    assert not any(path.startswith("/repos/o/r/actions/runs?") for path in ApiHandler.requested)
    assert reader.checks(OLDER) == [subject.SuiteCheck("completed", NOW, "https://example.test/run")]


@pytest.mark.parametrize(
    ("event", "status", "created", "starting"),
    [
        ("workflow_dispatch", "queued", "2027-01-15T08:00:00Z", True),
        ("workflow_run", "in_progress", "2027-01-15T08:00:00Z", True),
        ("push", "queued", "2027-01-15T08:00:00Z", False),
        ("workflow_dispatch", "completed", "2027-01-15T08:00:00Z", False),
        ("workflow_dispatch", "queued", "2027-01-15T07:00:00Z", False),
    ],
)
def test_the_reader_finds_a_suite_that_is_starting(api: str, event: str, status: str, created: str, starting: bool) -> None:  # noqa: FBT001
    """Only an unfinished dispatcher or dispatched suite created since the deploy landed counts."""
    ApiHandler.answers = {
        "/repos/o/r/actions/workflows/e2e.yml/runs?": (200, {}, {"workflow_runs": [{"event": event, "status": status, "created_at": created}]})
    }
    assert github_reader(api).suite_starting(NOW - 60) is starting


@pytest.mark.parametrize(
    ("name", "status", "waits"),
    [
        ("deploy / Wait for the backend deploy", "in_progress", True),
        ("deploy / Wait for the backend deploy", "completed", False),
        ("deploy / Build", "in_progress", False),
    ],
)
def test_the_reader_finds_an_spa_holding_for_its_backend(api: str, name: str, status: str, waits: bool) -> None:  # noqa: FBT001
    """The wait is read from the job spa-deploy.yml runs it in."""
    ApiHandler.answers = {"/repos/o/r/actions/runs/5/jobs?": (200, {}, {"jobs": [{"name": name, "status": status}]})}
    assert github_reader(api).waits_for_backend(5) is waits


def test_the_backend_wait_job_keeps_its_name() -> None:
    """The judge recognises the wait by the job name in spa-deploy.yml."""
    assert subject.BACKEND_WAIT_JOB in {job.get("name") for job in workflow_jobs("spa-deploy.yml").values()}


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
    """Only an answer that will not change ends the turn early."""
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


@pytest.mark.parametrize(("status", "last", "held"), [("in_progress", [], "true"), ("in_progress", ["--last"], "false"), ("completed", [], "false")])
def test_the_command_writes_its_verdict(  # noqa: PLR0913, PLR0917
    api: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, last: list[str], held: str
) -> None:
    """The step output tells the workflow whether to check again."""
    check = {"status": status, "started_at": "2027-01-15T07:00:00Z", "app": {"slug": "github-actions"}}
    ApiHandler.answers = {
        "/repos/o/r/commits?": (200, {}, [{"sha": SHA}, {"sha": OLDER}]),
        f"/repos/o/r/commits/{OLDER}/check-runs": (200, {}, {"check_runs": [check]}),
    }
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_API_URL", api)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert subject.main(["--repository", "o/r", "--sha", SHA, "--run-id", "1", "--workflows", "[]", *last]) == 0
    assert output.read_text(encoding="utf-8") == f"held={held}\n"


def test_each_check_follows_a_held_one_and_only_the_last_gives_up() -> None:
    """The first check needs no timer, later ones run only while held, and the last never holds."""
    jobs = workflow_jobs("staging-turn.yml")
    names = [f"check-{index}" for index in range(len(jobs))]
    assert list(jobs) == names
    assert jobs["check-0"]["with"] == {"timer": False}
    for before, name in pairwise(names):
        assert jobs[name]["needs"] == before
        assert jobs[name]["if"] == f"needs.{before}.outputs.held == 'true'"
        assert jobs[name].get("with") == ({"last": True} if name == names[-1] else None)
    assert {str(job["uses"]) for job in jobs.values()} == {"./.github/workflows/staging-turn-check.yml"}


def test_a_check_holds_no_role_and_never_fails_the_deploy() -> None:
    """The check reads only, binds the timer alone and keeps the name the e2e supersede step skips."""
    check = workflow_jobs("staging-turn-check.yml")["check"]
    assert check["permissions"] == {"contents": "read"}
    assert check["continue-on-error"] is True
    assert check["environment"] == "${{ inputs.timer && 'staging-turn' || '' }}"
    script = (WORKFLOWS / "e2e.yml").read_text(encoding="utf-8")
    assert f'endswith(" / {check["name"]}")' in script


def test_only_a_push_to_staging_is_judged() -> None:
    """Elsewhere the check job still succeeds, so jobs that need it are not skipped."""
    steps = workflow_jobs("staging-turn-check.yml")["check"]["steps"]
    assert isinstance(steps, list)
    turn = next(step for step in steps if step.get("id") == "turn")
    assert turn["if"] == "github.event_name == 'push' && github.ref_name == 'staging'"
    assert steps[0]["if"] == "github.event_name != 'push' || github.ref_name != 'staging'"
