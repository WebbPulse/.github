"""Behaviour of the steps that wait on WebbPulse Terraform runs now that every workspace auto-applies."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
README = ROOT / "README.md"
WORKFLOWS_README = WORKFLOWS / "README.md"
SHA = "d" * 40
REPOSITORY = "WebbPulse/Example"
PLANE = "webbpulse-terraform"
WORKSPACE = "Example"
AGGREGATE = f"repos/{REPOSITORY}/commits/{SHA}/check-runs?check_name={PLANE}&"
PER_WORKSPACE = f"repos/{REPOSITORY}/commits/{SHA}/check-runs?check_name={PLANE}%2F{WORKSPACE}&"

GH_STUB = """\
import json
import os
import subprocess
import sys

state_path = os.environ["GH_STATE"]
with open(os.environ["GH_FIXTURE"], encoding="utf-8") as handle:
    fixture = json.load(handle)
with open(state_path, encoding="utf-8") as handle:
    state = json.load(handle)
arguments = sys.argv[1:]
url = arguments[1]
state["calls"].append(url)
for prefix, responses in fixture:
    if url.startswith(prefix):
        index = state["served"].get(prefix, 0)
        state["served"][prefix] = index + 1
        response = responses[min(index, len(responses) - 1)]
        break
else:
    response = None
with open(state_path, "w", encoding="utf-8") as handle:
    json.dump(state, handle)
if response is None:
    sys.stderr.write("HTTP 404: " + url + "\\n")
    sys.exit(1)
body = json.dumps(response)
if "--jq" in arguments:
    query = arguments[arguments.index("--jq") + 1]
    result = subprocess.run(["jq", "-c", query], input=body, capture_output=True, text=True, check=True)
    body = result.stdout
sys.stdout.write(body)
"""

DATE_STUB = """\
import datetime
import os
import sys

arguments = sys.argv[1:]
if "-d" in arguments:
    value = arguments[arguments.index("-d") + 1]
    print(int(datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()))
    sys.exit(0)
clock = os.environ["CLOCK_STATE"]
with open(clock, encoding="utf-8") as handle:
    now = int(handle.read())
with open(clock, "w", encoding="utf-8") as handle:
    handle.write(str(now + 600))
print(now)
"""


def check_run(status: str, conclusion: str | None, title: str, *, run_id: int = 1) -> dict[str, object]:
    """Build one check run as the plane's GitHub App publishes it.

    Args:
        status: The check run status.
        conclusion: The conclusion once completed, otherwise None.
        title: The output title the plane writes.
        run_id: The check run id, which orders runs that started together.

    Returns:
        The check run mapping.
    """
    return {
        "id": run_id,
        "app": {"slug": PLANE},
        "status": status,
        "conclusion": conclusion,
        "started_at": "2026-12-09T10:00:00Z",
        "completed_at": "2026-12-09T10:05:00Z" if status == "completed" else None,
        "output": {"title": title},
    }


def listing(*runs: dict[str, object]) -> dict[str, object]:
    """Wrap check runs in a check runs listing.

    Args:
        *runs: The check runs.

    Returns:
        The listing body.
    """
    return {"check_runs": list(runs)}


AUTO_APPLYING = listing(check_run("in_progress", None, "Planned, auto-applying"))
HELD = listing(check_run("completed", "action_required", "Run pending confirmation"))
APPLIED = listing(check_run("completed", "success", "Applied"))


@dataclass
class Wait:
    """The finished wait script and what it did.

    Attributes:
        process: The finished bash process.
        calls: The API paths it requested, in order.
    """

    process: subprocess.CompletedProcess[str]
    calls: list[str]

    @property
    def log(self) -> str:
        """Return stdout and stderr together.

        Returns:
            The combined output.
        """
        return self.process.stdout + self.process.stderr


def find_step(workflow: str, job: str, name: str) -> dict[str, object]:
    """Return one named step of a job in a shared workflow.

    Args:
        workflow: The workflow file name.
        job: The job id.
        name: The step name.

    Returns:
        The step mapping.
    """
    document = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    jobs = document["jobs"]
    assert isinstance(jobs, dict)
    steps = jobs[job]["steps"]
    assert isinstance(steps, list)
    return next(step for step in steps if isinstance(step, dict) and step.get("name") == name)


def run_wait(
    tmp_path: Path,
    step: dict[str, object],
    fixture: list[tuple[str, list[object]]],
    env: dict[str, str],
) -> Wait:
    """Run a wait step's script against stubbed gh, date and sleep.

    The date stub advances its clock ten minutes on every read, so a step that keeps
    waiting reaches its deadline within a few polls instead of hanging the test.

    Args:
        tmp_path: A scratch directory.
        step: The workflow step whose script runs.
        fixture: API path prefixes, in match order, with the responses served in turn; the last repeats.
        env: Step environment variables the workflow sets through expressions.

    Returns:
        The finished wait.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, body in {"gh": GH_STUB, "date": DATE_STUB}.items():
        script = tools / f"{name}.py"
        script.write_text(body, encoding="utf-8")
        wrapper = tools / name
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    sleeper = tools / "sleep"
    sleeper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleeper.chmod(0o755)
    for binary in ("jq", "bash", "grep", "sed", "tr"):
        found = shutil.which(binary)
        assert found, f"{binary} is required to run the wait"
        (tools / binary).symlink_to(found)

    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"calls": [], "served": {}}), encoding="utf-8")
    clock_path = tmp_path / "clock"
    clock_path.write_text("1800000000", encoding="utf-8")

    declared = step["env"]
    assert isinstance(declared, dict)
    base = {name: str(value) for name, value in declared.items() if "${{" not in str(value)}
    environment = {
        **base,
        "PATH": str(tools),
        "GH_TOKEN": "token",
        "REPOSITORY": REPOSITORY,
        "GH_FIXTURE": str(fixture_path),
        "GH_STATE": str(state_path),
        "CLOCK_STATE": str(clock_path),
        **env,
    }
    assert set(declared) <= set(environment)
    script = step["run"]
    assert isinstance(script, str)
    process = subprocess.run(  # noqa: S603
        [str(tools / "bash"), "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))
    return Wait(process=process, calls=list(state["calls"]))


def run_e2e_wait(tmp_path: Path, workspace_runs: list[object]) -> Wait:
    """Run e2e.yml's Terraform wait on one workspace.

    Args:
        tmp_path: A scratch directory.
        workspace_runs: The workspace check run listings served in turn.

    Returns:
        The finished wait.
    """
    step = find_step("e2e.yml", "e2e", "Wait for the Terraform runs on the deployed commit")
    return run_wait(
        tmp_path,
        step,
        [(AGGREGATE, [APPLIED]), (PER_WORKSPACE, workspace_runs)],
        {
            "TARGET_SHA": SHA,
            "WORKSPACES": WORKSPACE,
            "SETTLE_SECONDS": "0",
            "TIMEOUT_MINUTES": "45",
        },
    )


def run_domains_wait(tmp_path: Path, workspace_runs: list[object]) -> Wait:
    """Run lambda-domains-deploy.yml's plane wait on production.

    Args:
        tmp_path: A scratch directory.
        workspace_runs: The workspace check run listings served in turn.

    Returns:
        The finished wait.
    """
    step = find_step("lambda-domains-deploy.yml", "new-functions", "Wait for the plane run on this commit")
    return run_wait(
        tmp_path,
        step,
        [(AGGREGATE, [APPLIED]), (PER_WORKSPACE, workspace_runs)],
        {
            "GITHUB_SHA": SHA,
            "PLANE_CHECK": PLANE,
            "WORKSPACE": WORKSPACE,
            "IS_PRODUCTION": "true",
            "WAIT_MINUTES_PRODUCTION": "45",
            "WAIT_MINUTES_STAGING": "20",
            "POLL_SECONDS": "20",
        },
    )


Runner = Callable[[Path, list[object]], Wait]
RUNNERS = pytest.mark.parametrize("runner", [run_e2e_wait, run_domains_wait], ids=["e2e", "lambda-domains-deploy"])


@RUNNERS
def test_a_run_held_for_confirmation_fails_at_once(tmp_path: Path, runner: Runner) -> None:
    wait = runner(tmp_path, [HELD])
    assert wait.process.returncode == 1, wait.log
    assert "::error::" in wait.log
    assert "auto-apply" in wait.log
    assert WORKSPACE in wait.log
    assert "Waited" not in wait.log
    assert len([call for call in wait.calls if call.startswith(PER_WORKSPACE)]) == 1


@RUNNERS
def test_an_auto_apply_run_is_waited_through_and_a_later_hold_still_fails(tmp_path: Path, runner: Runner) -> None:
    wait = runner(tmp_path, [AUTO_APPLYING, HELD])
    assert wait.process.returncode == 1, wait.log
    assert "Planned, auto-applying" in wait.log
    assert "auto-apply" in wait.log.split("Planned, auto-applying", 1)[1]
    assert "Waited" not in wait.log


@pytest.mark.parametrize(("conclusion", "title"), [("failure", "Run errored"), ("cancelled", "Run cancelled")])
def test_e2e_fails_when_a_workspace_run_did_not_apply(tmp_path: Path, conclusion: str, title: str) -> None:
    """A workspace run that errored or was cancelled fails the check instead of testing a stale environment."""
    wait = run_e2e_wait(tmp_path, [listing(check_run("completed", conclusion, title))])
    assert wait.process.returncode == 1, wait.log
    assert f"::error::The run on {WORKSPACE} ended {conclusion} ({title})" in wait.log
    assert "Waited" not in wait.log


def test_e2e_proceeds_when_a_workspace_run_was_discarded(tmp_path: Path) -> None:
    """A discarded run reports neutral, which leaves the environment as it was and does not fail."""
    wait = run_e2e_wait(tmp_path, [listing(check_run("completed", "neutral", "Run discarded"))])
    assert wait.process.returncode == 0, wait.log
    assert "::error::" not in wait.log


def test_readme_gates_production_on_the_pull_request_plan() -> None:
    readme = README.read_text(encoding="utf-8")
    flowed = " ".join(readme.split())
    assert "Read the speculative plan on the PR before merging; it is the only gate." in flowed
    assert "the production workspace applies automatically, and the production smoke test runs after the apply" in flowed
    for text in (readme, WORKFLOWS_README.read_text(encoding="utf-8")):
        assert "confirm or discard" not in text
        assert "confirms it" not in text
