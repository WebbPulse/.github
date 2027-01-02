"""Behaviour of actions/last-passing-base (PLAT-1156)."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
ACTION = ROOT / "actions" / "last-passing-base"
SCRIPT = ACTION / "last_passing_base.py"
TOKEN = "a-token-that-must-not-be-printed"

if TYPE_CHECKING:
    from collections.abc import Iterator

HEAD = "a" * 40
FIRST_BACK = "b" * 40
SECOND_BACK = "c" * 40
THIRD_BACK = "d" * 40
ELSEWHERE = "e" * 40


def run(sha: str, conclusion: str | None = "success", event: str = "push", branch: str = "staging") -> dict[str, object]:
    """Build one workflow run as GitHub returns it."""
    return {"head_sha": sha, "conclusion": conclusion, "event": event, "head_branch": branch}


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    """Serves the commits and workflow runs, and records what was asked.

    Attributes:
        commits: The answer to the commits read.
        runs: The answer to the workflow runs read.
        status: The HTTP status of every answer.
        asked: Each request's path and query.
        authorizations: Each request's Authorization header.
    """

    commits: ClassVar[object] = []
    runs: ClassVar[object] = {}
    status: ClassVar[int] = 200
    asked: ClassVar[list[tuple[str, dict[str, list[str]]]]] = []
    authorizations: ClassVar[list[str | None]] = []

    def do_GET(self) -> None:
        """Answer one read."""
        url = urlparse(self.path)
        self.asked.append((url.path, parse_qs(url.query)))
        self.authorizations.append(self.headers.get("Authorization"))
        answer = json.dumps(self.commits if url.path.endswith("/commits") else self.runs).encode()
        self.send_response(self.status)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output quiet."""


@pytest.fixture
def github() -> Iterator[str]:
    """Serve a fake GitHub whose branch is HEAD and three earlier commits, and yield its address."""
    FakeGitHub.commits = [{"sha": sha} for sha in (HEAD, FIRST_BACK, SECOND_BACK, THIRD_BACK)]
    FakeGitHub.runs = {"workflow_runs": []}
    FakeGitHub.status = 200
    FakeGitHub.asked = []
    FakeGitHub.authorizations = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def outcome(tmp_path: Path, api: str, **changes: str) -> tuple[dict[str, str], str]:
    """Run the script as the action does and return its outputs and its log."""
    output = tmp_path / "output"
    output.touch()
    environment = {
        "PATH": os.environ["PATH"],
        "GITHUB_API_URL": api,
        "GITHUB_REPOSITORY": "WebbPulse/Example",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_SHA": HEAD,
        "GITHUB_REF_NAME": "staging",
        "GITHUB_REF_TYPE": "branch",
        "GITHUB_WORKFLOW_REF": "WebbPulse/Example/.github/workflows/ci.yml@refs/heads/staging",
        "GITHUB_OUTPUT": str(output),
        "GH_TOKEN": TOKEN,
        **changes,
    }
    done = subprocess.run([sys.executable, "-I", str(SCRIPT)], env=environment, capture_output=True, text=True, check=True)
    lines = output.read_text(encoding="utf-8").splitlines()
    log = done.stdout + done.stderr
    assert TOKEN not in log
    return dict(line.split("=", 1) for line in lines), log


def test_a_cancelled_push_is_checked_by_the_next_one(tmp_path: Path, github: str) -> None:
    """The base is the last commit that passed, so the cancelled commit between is compared too."""
    FakeGitHub.runs = {"workflow_runs": [run(SECOND_BACK), run(FIRST_BACK, "cancelled")]}
    outputs, log = outcome(tmp_path, github)
    assert outputs == {"base": SECOND_BACK, "run-all": "false"}
    assert "::warning::" not in log


def test_the_nearest_passing_commit_wins_whatever_order_the_runs_come_in(tmp_path: Path, github: str) -> None:
    """Commit order decides, because an old commit's run can be rerun later."""
    FakeGitHub.runs = {"workflow_runs": [run(THIRD_BACK), run(FIRST_BACK), run(SECOND_BACK)]}
    assert outcome(tmp_path, github)[0] == {"base": FIRST_BACK, "run-all": "false"}


@pytest.mark.parametrize(
    "other",
    [
        run(FIRST_BACK, "cancelled"),
        run(FIRST_BACK, "failure"),
        run(FIRST_BACK, None),
        run(FIRST_BACK, event="pull_request"),
        run(FIRST_BACK, branch="main"),
        run(ELSEWHERE),
        run(HEAD),
    ],
    ids=["cancelled", "failed", "running", "pull request", "another branch", "not an ancestor", "this commit"],
)
def test_a_run_that_proves_nothing_is_not_a_base(tmp_path: Path, github: str, other: dict[str, object]) -> None:
    """With only such a run, every job runs."""
    FakeGitHub.runs = {"workflow_runs": [other]}
    outputs, log = outcome(tmp_path, github)
    assert outputs == {"base": "", "run-all": "true"}
    assert "::warning::None of the last 3 commits has a passing run" in log


@pytest.mark.parametrize("status", [403, 404, 500])
def test_a_refused_read_runs_everything(tmp_path: Path, github: str, status: int) -> None:
    """GitHub not answering costs time, never a skipped check."""
    FakeGitHub.status = status
    outputs, log = outcome(tmp_path, github)
    assert outputs == {"base": "", "run-all": "true"}
    assert f"HTTP {status}" in log


@pytest.mark.parametrize(
    ("commits", "runs"),
    [
        ({}, {"workflow_runs": []}),
        ([{"sha": "main\nrun-all=false"}], {"workflow_runs": []}),
        ([], []),
        ([], {"workflow_runs": [run("short")]}),
    ],
    ids=["commits not a list", "a commit that is no sha", "runs not an object", "a run without a full sha"],
)
def test_a_malformed_answer_runs_everything(tmp_path: Path, github: str, commits: object, runs: object) -> None:
    """Nothing but a full commit sha ever reaches the outputs."""
    FakeGitHub.commits, FakeGitHub.runs = commits, runs
    assert outcome(tmp_path, github)[0] == {"base": "", "run-all": "true"}


def test_an_unreachable_github_runs_everything(tmp_path: Path) -> None:
    """A connection error is handled like a refusal."""
    assert outcome(tmp_path, "http://127.0.0.1:9")[0] == {"base": "", "run-all": "true"}


@pytest.mark.parametrize("event", ["pull_request", "merge_group", "workflow_dispatch"])
def test_other_events_keep_the_filters_own_base(tmp_path: Path, github: str, event: str) -> None:
    """Nothing is read, and the outputs change nothing."""
    assert outcome(tmp_path, github, GITHUB_EVENT_NAME=event)[0] == {"base": "", "run-all": "false"}
    assert FakeGitHub.asked == []


@pytest.mark.parametrize(
    "changes",
    [{"GITHUB_REF_TYPE": "tag"}, {"GITHUB_SHA": "HEAD"}, {"GITHUB_REF_NAME": ""}, {"GITHUB_WORKFLOW_REF": "ci.yml"}],
    ids=["tag", "no sha", "no branch", "no workflow"],
)
def test_a_push_that_cannot_be_looked_up_runs_everything(tmp_path: Path, github: str, changes: dict[str, str]) -> None:
    """Without a branch, a commit and a workflow there is nothing to ask GitHub."""
    assert outcome(tmp_path, github, **changes)[0] == {"base": "", "run-all": "true"}
    assert FakeGitHub.asked == []


def test_it_asks_for_this_workflows_passing_runs_on_this_branch(tmp_path: Path, github: str) -> None:
    """The reads name the running workflow, the branch and the pushed commit, and carry the token."""
    outcome(tmp_path, github)
    queries = dict(FakeGitHub.asked)
    asked_runs = queries["/repos/WebbPulse/Example/actions/workflows/ci.yml/runs"]
    assert asked_runs == {"branch": ["staging"], "event": ["push"], "status": ["success"], "per_page": ["100"]}
    assert queries["/repos/WebbPulse/Example/commits"] == {"sha": [HEAD], "per_page": ["100"]}
    assert set(FakeGitHub.authorizations) == {f"Bearer {TOKEN}"}


def test_the_action_passes_the_scripts_outputs_on() -> None:
    """Both outputs come from the step that runs the script in isolated mode."""
    action = yaml.safe_load((ACTION / "action.yml").read_text(encoding="utf-8"))
    (step,) = action["runs"]["steps"]
    assert {name: value["value"] for name, value in action["outputs"].items()} == {
        "base": "${{ steps.find.outputs.base }}",
        "run-all": "${{ steps.find.outputs.run-all }}",
    }
    assert step["id"] == "find"
    assert 'python3 -I "$ACTION_PATH/last_passing_base.py"' in step["run"]
