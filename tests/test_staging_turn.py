"""Behaviour of actions/staging-turn and the workflows that run it (PLAT-1076)."""

from __future__ import annotations

import http.server
import json
import sys
import threading
from dataclasses import dataclass, field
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


@dataclass
class FakeReader:
    """Answers the judge from memory.

    Attributes:
        runs: The deploy runs on staging.
        suites: The suite checks by commit.
        error: The error the first read raises, if any.
    """

    runs: list[subject.DeployRun] = field(default_factory=list[subject.DeployRun])
    suites: dict[str, list[subject.SuiteCheck]] = field(default_factory=dict[str, list[subject.SuiteCheck]])
    error: Exception | None = None

    def ancestors(self) -> list[str]:
        """List the commits before the deployed one.

        Returns:
            Two older commits, newest first.
        """
        if self.error is not None:
            raise self.error
        return [OLDER, OLDEST]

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
        return self.suites.get(sha, [])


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
    return subject.judge(reader, OWN_RUN, NOW, last=last)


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
    hold = subject.find_hold(FakeReader(runs=[deploy(OLDER, status=status)]), OWN_RUN, NOW)
    assert "still deploying older commit" in hold


@pytest.mark.parametrize("run", [deploy(NEWER, status="in_progress"), deploy(SHA, status="in_progress"), deploy(OLDER, status="in_progress", run_id=OWN_RUN)])
def test_only_older_commits_are_waited_on(run: subject.DeployRun) -> None:
    """A newer commit's deploy, a sibling's and this very run never hold it, so waits cannot deadlock."""
    assert subject.find_hold(FakeReader(runs=[run]), OWN_RUN, NOW) == ""


def test_a_suite_about_to_start_is_waited_on() -> None:
    """A deploy that just landed gets the time its suite needs to open its check."""
    hold = subject.find_hold(FakeReader(runs=[deploy(OLDER, ago=30)]), OWN_RUN, NOW)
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
    assert subject.find_hold(FakeReader(runs=[run], suites={OLDER: checks}), OWN_RUN, NOW) == ""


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
    return subject.GitHubReader(api, "o/r", SHA, OWN_RUN, ["Deploy Backend"], "token")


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
        "/repos/o/r/actions/runs?": (200, {}, {"workflow_runs": [run, {**run, "id": 2, "name": "CI"}, {**run, "id": 3, "event": "pull_request"}]}),
        f"/repos/o/r/commits/{OLDER}/check-runs": (200, {}, {"check_runs": [check, {**check, "app": {"slug": "other"}}]}),
    }
    reader = github_reader(api)
    assert reader.ancestors() == [OLDER]
    assert reader.deploys() == [subject.DeployRun(1, "Deploy Backend", OLDER, "completed", "success", NOW)]
    assert reader.checks(OLDER) == [subject.SuiteCheck("completed", NOW, "https://example.test/run")]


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
