"""Behaviour of e2e.yml's gate on push events and of the product caller template."""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "e2e.yml"
README = ROOT / ".github" / "workflows" / "README.md"
TEMPLATE = ROOT / "templates" / "e2e.yml"
SHA = "c" * 40
BEFORE = "b" * 40
OTHER_SHA = "a" * 40
NAMES = "Deploy Backend, Frontend Deploy"

BACKEND = """\
name: Deploy Backend
on:
  workflow_dispatch:
  push:
    branches: [main, staging]
    paths:
      - "backend/**"
      - "!backend/tests/**"
      - "!backend/README.md"
      - ".github/workflows/deploy-backend.yml"
"""

FRONTEND = """\
name: Frontend Deploy
on:
  push:
    branches: [main, staging]
    paths: ["frontend/**", ".github/workflows/frontend-deploy.yml"]
"""

GH_STUB = """\
import json
import os
import sys

state_path = os.environ["GH_STATE"]
with open(os.environ["GH_FIXTURE"], encoding="utf-8") as handle:
    fixture = json.load(handle)
with open(state_path, encoding="utf-8") as handle:
    state = json.load(handle)
url = sys.argv[2]
state["calls"].append(url)
for prefix, responses in fixture.items():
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
sys.stdout.write(json.dumps(response))
"""

YQ_STUB = """\
import json
import sys

import yaml

with open(sys.argv[-1], encoding="utf-8") as handle:
    document = yaml.safe_load(handle)
if isinstance(document, dict) and True in document:
    document["on"] = document.pop(True)
sys.stdout.write(json.dumps(document))
"""


def load_workflow() -> dict[str, object]:
    """Parse e2e.yml.

    Returns:
        The parsed workflow document.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def gate_steps() -> list[dict[str, object]]:
    """Return the gate job's steps.

    Returns:
        The step mappings in order.
    """
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    gate = jobs["gate"]
    assert isinstance(gate, dict)
    steps = gate["steps"]
    assert isinstance(steps, list)
    return [step for step in steps if isinstance(step, dict)]


def decide_step() -> dict[str, object]:
    """Return the step that decides whether the run owns the suite.

    Returns:
        The step whose id is decide.
    """
    return next(step for step in gate_steps() if step.get("id") == "decide")


def run(workflow_run: dict[str, object] | None = None, *, sha: str = SHA) -> dict[str, object]:
    """Build one entry of a workflow runs listing.

    Args:
        workflow_run: Fields that override the defaults.
        sha: The run's head commit.

    Returns:
        The run mapping.
    """
    return {"id": 1, "name": "Deploy Backend", "head_sha": sha, "status": "queued", "conclusion": None} | (
        workflow_run or {}
    )


def runs(*entries: dict[str, object]) -> dict[str, object]:
    """Wrap runs in a workflow runs listing.

    Args:
        *entries: The runs.

    Returns:
        The listing body.
    """
    return {"workflow_runs": list(entries)}


def compare(*files: str) -> dict[str, object]:
    """Build a compare response that changed the given files.

    Args:
        *files: The changed paths.

    Returns:
        The compare body.
    """
    return {"files": [{"filename": name} for name in files]}


@dataclass
class Gate:
    """The finished gate script and what it did.

    Attributes:
        process: The finished bash process.
        outputs: The step outputs it wrote.
        calls: The API paths it requested, in order.
        sleeps: The seconds of every sleep it took, in order.
    """

    process: subprocess.CompletedProcess[str]
    outputs: dict[str, str]
    calls: list[str]
    sleeps: list[int] = field(default_factory=list)

    @property
    def log(self) -> str:
        """Return stdout and stderr together.

        Returns:
            The combined output.
        """
        return self.process.stdout + self.process.stderr


def run_gate(
    tmp_path: Path,
    fixture: dict[str, list[object]],
    *,
    workflows: dict[str, str] | None = None,
    with_yq: bool = True,
    **env: str,
) -> Gate:
    """Run the decide step's script for a push to staging with stubbed tools.

    Args:
        tmp_path: A scratch directory.
        fixture: API path prefixes mapped to the responses served in turn; the last repeats.
        workflows: Workflow file names mapped to their source, the caller's checkout.
        with_yq: Whether a yq executable is on the PATH.
        **env: Step environment variables to override.

    Returns:
        The finished gate.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    stubs = {"gh": GH_STUB, **({"yq": YQ_STUB} if with_yq else {})}
    for name, body in stubs.items():
        script = tools / f"{name}.py"
        script.write_text(body, encoding="utf-8")
        wrapper = tools / name
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    sleep_log = tmp_path / "sleeps"
    sleep_log.write_text("", encoding="utf-8")
    sleeper = tools / "sleep"
    sleeper.write_text(f'#!/bin/sh\necho "$1" >> "{sleep_log}"\nexit 0\n', encoding="utf-8")
    sleeper.chmod(0o755)
    for binary in ("jq", "bash", "cat", "grep", "sed", "seq", "tr"):
        found = shutil.which(binary)
        assert found, f"{binary} is required to run the gate"
        (tools / binary).symlink_to(found)

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    for name, source in (workflows if workflows is not None else {"deploy-backend.yml": BACKEND, "frontend-deploy.yml": FRONTEND}).items():
        (checkout / name).write_text(source, encoding="utf-8")

    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"calls": [], "served": {}}), encoding="utf-8")
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")

    declared = decide_step()["env"]
    assert isinstance(declared, dict)
    base = {name: str(value) for name, value in declared.items() if "${{" not in str(value)}
    environment = {
        **base,
        "PATH": str(tools),
        "GH_TOKEN": "token",
        "REPOSITORY": "WebbPulse/Example",
        "EVENT_NAME": "push",
        "BEFORE_SHA": BEFORE,
        "WORKFLOWS_DIR": str(checkout),
        "HEAD_SHA": "",
        "HEAD_BRANCH": "",
        "CONCLUSION": "",
        "THIS_WORKFLOW": "",
        "THIS_RUN_ID": "",
        "THIS_RUN_ATTEMPT": "",
        "DEPLOY_WORKFLOWS": NAMES,
        "NEWEST_COMMIT_ONLY": "false",
        "STAGING_TURNS": "false",
        "PRODUCTION_BRANCH": "main",
        "INPUT_ENVIRONMENT": "",
        "INPUT_SHA": "",
        "INPUT_CHECK_NAME": "",
        "FALLBACK_BRANCH": "staging",
        "READ_ONLY_ENVIRONMENTS": "production",
        "GITHUB_SHA": SHA,
        "GITHUB_OUTPUT": str(output),
        "GH_FIXTURE": str(fixture_path),
        "GH_STATE": str(state_path),
        **env,
    }
    assert set(declared) <= set(environment)
    script = decide_step()["run"]
    assert isinstance(script, str)
    process = subprocess.run(  # noqa: S603
        [str(tools / "bash"), "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if "=" in line)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    sleeps = [int(line) for line in sleep_log.read_text(encoding="utf-8").split()]
    return Gate(process=process, outputs=outputs, calls=list(state["calls"]), sleeps=sleeps)


ON_COMMIT = f"repos/WebbPulse/Example/actions/runs?head_sha={SHA}"
ON_BRANCH = "repos/WebbPulse/Example/actions/runs?branch=staging"
COMPARE = f"repos/WebbPulse/Example/compare/{BEFORE}...{SHA}"


def test_push_yields_when_a_deploy_already_runs_on_the_commit(tmp_path: Path) -> None:
    """A deploy run on the pushed commit owns the suite, so the push run yields at once."""
    gate = run_gate(tmp_path, {ON_COMMIT: [runs(run())]})
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert gate.outputs["sha"] == SHA
    assert "Deploy Backend has a run" in gate.log
    assert not any(call.startswith("repos/WebbPulse/Example/compare") for call in gate.calls)


@pytest.mark.parametrize(
    "files",
    [
        ("README.md",),
        ("docs/guide.md", ".github/workflows/ci.yml"),
        ("backend/tests/test_api.py", "backend/README.md"),
        ("terraform/main.tf",),
    ],
)
def test_push_owns_the_suite_when_no_deploy_filter_matches(tmp_path: Path, files: tuple[str, ...]) -> None:
    """A commit no deploy's push filters match runs the suite against what is deployed."""
    gate = run_gate(tmp_path, {ON_COMMIT: [runs()], COMPARE: [compare(*files)], ON_BRANCH: [runs()]})
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert gate.outputs["sha"] == SHA
    assert gate.outputs["environment"] == "staging"
    assert "nothing deploys this commit" in gate.log
    assert "::warning::" not in gate.log
    assert gate.calls.count(ON_COMMIT + "&per_page=100") == 2


@pytest.mark.parametrize(
    "files",
    [
        ("backend/app/main.py",),
        ("frontend/src/App.tsx",),
        (".github/workflows/deploy-backend.yml",),
        ("README.md", "backend/pyproject.toml"),
    ],
)
def test_push_waits_for_a_matching_deploy_to_start_and_yields(tmp_path: Path, files: tuple[str, ...]) -> None:
    """A commit a deploy's filters match waits for that deploy's run rather than racing it."""
    gate = run_gate(
        tmp_path,
        {ON_COMMIT: [runs(), runs(), runs(run({"name": "Frontend Deploy"}))], COMPARE: [compare(*files)]},
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert "Frontend Deploy has a run" in gate.log
    assert gate.calls.count(ON_COMMIT + "&per_page=100") == 3
    assert ON_BRANCH + "&per_page=100" not in gate.calls


def test_push_owns_the_suite_with_a_warning_when_an_expected_deploy_never_starts(tmp_path: Path) -> None:
    """A predicted deploy that never starts still leaves the commit with a suite run."""
    gate = run_gate(tmp_path, {ON_COMMIT: [runs()], COMPARE: [compare("backend/app/main.py")], ON_BRANCH: [runs()]})
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert "::warning::No run of Deploy Backend started" in gate.log
    env = decide_step()["env"]
    assert isinstance(env, dict)
    assert gate.calls.count(ON_COMMIT + "&per_page=100") == int(env["START_ATTEMPTS"]) + 1


@pytest.mark.parametrize(
    ("overrides", "fixture_compare", "with_yq", "workflows"),
    [
        ({"BEFORE_SHA": "0" * 40}, None, True, None),
        ({}, None, True, None),
        ({}, {"files": [{"filename": f"docs/{index}.md"} for index in range(300)]}, True, None),
        ({}, compare("README.md"), False, None),
        ({}, compare("README.md"), True, {}),
        ({}, compare("README.md"), True, {"deploy-backend.yml": "name: Deploy Backend\non: [push\n"}),
    ],
    ids=["new-branch", "compare-refused", "too-many-files", "no-yq", "no-definitions", "unparseable"],
)
def test_push_treats_an_unknown_answer_as_an_expected_deploy(
    tmp_path: Path,
    overrides: dict[str, str],
    fixture_compare: dict[str, object] | None,
    with_yq: bool,  # noqa: FBT001
    workflows: dict[str, str] | None,
) -> None:
    """When the filters cannot be evaluated the gate waits for a deploy before owning the suite."""
    fixture: dict[str, list[object]] = {ON_COMMIT: [runs()], ON_BRANCH: [runs()]}
    if fixture_compare is not None:
        fixture[COMPARE] = [fixture_compare]
    gate = run_gate(tmp_path, fixture, workflows=workflows, with_yq=with_yq, **overrides)
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert "could not be evaluated" in gate.log
    assert "::warning::No run of" in gate.log


@pytest.mark.parametrize(
    ("trigger", "expected"),
    [
        ("push:\n    branches: [main]\n    paths: ['backend/**']", "do not match"),
        ("push:\n    branches-ignore: ['stag*']", "do not match"),
        ("push:\n    tags: ['v*']", "do not match"),
        ("push:\n    branches: ['**']", "match this commit"),
        ("push:\n    paths-ignore: ['**/*.md']", "do not match"),
        ("push:\n    paths-ignore: ['docs/**']", "match this commit"),
        ("[push, workflow_dispatch]", "match this commit"),
        ("workflow_dispatch:", "do not match"),
        ("workflow_run:\n    workflows: [CI]", "could not be evaluated"),
    ],
)
def test_push_evaluates_each_trigger_shape(tmp_path: Path, trigger: str, expected: str) -> None:
    """Branch, tag and path filters follow GitHub's push filter rules."""
    separator = " " if trigger.startswith("[") else "\n  "
    source = f"name: Deploy Backend\non:{separator}{trigger}\n"
    gate = run_gate(
        tmp_path,
        {ON_COMMIT: [runs()], COMPARE: [compare("README.md", "backend/README.md")], ON_BRANCH: [runs()]},
        workflows={"deploy-backend.yml": source, "frontend-deploy.yml": FRONTEND},
        DEPLOY_WORKFLOWS="Deploy Backend",
    )
    assert gate.process.returncode == 0, gate.log
    assert f"Deploy Backend: its push filters {expected}" in gate.log


def test_push_waits_for_a_deploy_of_an_earlier_commit_to_finish(tmp_path: Path) -> None:
    """The suite verifies a settled environment, not one an earlier commit is still deploying."""
    earlier = run({"id": 7, "status": "in_progress"}, sha=OTHER_SHA)
    unrelated = run({"id": 8, "name": "CI", "status": "in_progress"}, sha=OTHER_SHA)
    gate = run_gate(
        tmp_path,
        {
            ON_COMMIT: [runs()],
            COMPARE: [compare("README.md")],
            ON_BRANCH: [runs(earlier, unrelated), runs(earlier, unrelated), runs(unrelated)],
        },
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert gate.log.count("Waiting for Deploy Backend run 7 on aaaaaaa to finish") == 2
    assert "CI run 8" not in gate.log
    assert "::warning::" not in gate.log


def test_push_does_not_wait_for_a_deploy_of_a_newer_commit(tmp_path: Path) -> None:
    """A newer deploy may itself be holding for this suite, so waiting on it would hold both (PLAT-1076)."""
    newer = run({"id": 7, "status": "waiting"}, sha=OTHER_SHA)
    gate = run_gate(
        tmp_path,
        {
            ON_COMMIT: [runs()],
            COMPARE: [compare("README.md")],
            ON_BRANCH: [runs(newer)],
            f"repos/WebbPulse/Example/commits?sha={SHA}": [[{"sha": SHA}, {"sha": BEFORE}]],
        },
        STAGING_TURNS="true",
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert "to finish, so the suite verifies" not in gate.log


@pytest.mark.parametrize("status", ["waiting", "queued", "pending", "in_progress"])
def test_with_turns_on_a_push_yields_while_an_older_deploy_is_unfinished(tmp_path: Path, status: str) -> None:
    """A commit that deploys nothing must not pass while staging lacks an older commit it contains."""
    older = run({"id": 7, "status": status}, sha=BEFORE)
    gate = run_gate(
        tmp_path,
        {
            ON_COMMIT: [runs()],
            COMPARE: [compare("README.md")],
            ON_BRANCH: [runs(older)],
            f"repos/WebbPulse/Example/commits?sha={SHA}": [[{"sha": SHA}, {"sha": BEFORE}]],
        },
        STAGING_TURNS="true",
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert gate.outputs["failed"] == ""
    assert "yields without a check run" in gate.log


def test_with_turns_on_a_held_older_deploy_off_the_first_page_is_found(tmp_path: Path) -> None:
    """An hour of other runs can push a held deploy off the newest hundred, so held runs are listed on their own."""
    older = run({"id": 7, "status": "waiting"}, sha=BEFORE)
    gate = run_gate(
        tmp_path,
        {
            ON_COMMIT: [runs()],
            COMPARE: [compare("README.md")],
            f"{ON_BRANCH}&status=waiting": [runs(older)],
            ON_BRANCH: [runs()],
            f"repos/WebbPulse/Example/commits?sha={SHA}": [[{"sha": SHA}, {"sha": BEFORE}]],
        },
        STAGING_TURNS="true",
    )
    assert gate.outputs["run"] == "false", gate.log


def test_with_turns_on_a_push_never_runs_the_suite_when_the_deploys_cannot_be_listed(tmp_path: Path) -> None:
    """An unreadable runs list may hide a held older deploy, so the push run ends without a verdict."""
    gate = run_gate(tmp_path, {ON_COMMIT: [runs()], COMPARE: [compare("README.md")]}, STAGING_TURNS="true")
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert "::warning::GitHub refused the runs list" in gate.log


def test_push_waits_for_any_deploy_when_turns_are_off(tmp_path: Path) -> None:
    """A caller that never opted in still waits for every deploy on the branch and reads no history."""
    newer = run({"id": 7, "status": "waiting"}, sha=OTHER_SHA)
    gate = run_gate(tmp_path, {ON_COMMIT: [runs()], COMPARE: [compare("README.md")], ON_BRANCH: [runs(newer), runs()]})
    assert gate.process.returncode == 0, gate.log
    assert "Deploy" in gate.log
    assert len([call for call in gate.calls if call.startswith(ON_BRANCH)]) > 1
    assert not any("/commits?sha=" in call for call in gate.calls)


def test_push_runs_the_suite_with_a_warning_when_an_earlier_deploy_never_settles(tmp_path: Path) -> None:
    """A deploy stuck in flight bounds the wait, and the commit still gets its check."""
    earlier = run({"id": 7, "status": "in_progress"}, sha=OTHER_SHA)
    gate = run_gate(tmp_path, {ON_COMMIT: [runs()], COMPARE: [compare("README.md")], ON_BRANCH: [runs(earlier)]})
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert "::warning::Still waiting on Deploy Backend run 7" in gate.log


def branch_deploy(conclusion: str | None, *, run_id: int, created: str, name: str = "Deploy Backend") -> dict[str, object]:
    """Build a deploy run of an earlier commit as the branch's runs listing returns it.

    Args:
        conclusion: The run's conclusion, or None while it is still running.
        run_id: The run's id.
        created: The run's created_at timestamp.
        name: The deploy workflow's name.

    Returns:
        The run mapping.
    """
    return run(
        {
            "id": run_id,
            "name": name,
            "run_attempt": 1,
            "status": "in_progress" if conclusion is None else "completed",
            "conclusion": conclusion,
            "created_at": created,
        },
        sha=OTHER_SHA,
    )


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_push_that_deploys_nothing_fails_when_the_latest_deploy_on_the_branch_did_not_succeed(
    tmp_path: Path, conclusion: str
) -> None:
    """A commit with no deploy of its own inherits the environment, so a failed latest deploy fails its check."""
    green = branch_deploy("success", run_id=6, created="2026-12-09T09:00:00Z")
    red = branch_deploy(conclusion, run_id=7, created="2026-12-09T10:00:00Z")
    gate = run_gate(tmp_path, {ON_COMMIT: [runs()], COMPARE: [compare("README.md")], ON_BRANCH: [runs(red, green)]})
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert gate.outputs["sha"] == SHA
    assert gate.outputs["failed"] == f"Deploy Backend run 7 attempt 1 on aaaaaaa concluded {conclusion}"
    assert "::error::Deploy Backend run 7" in gate.log


def test_push_that_deploys_nothing_owns_the_suite_when_a_later_deploy_replaced_a_failure(tmp_path: Path) -> None:
    """A failure that a later green run of the same deploy replaced no longer describes the environment."""
    red = branch_deploy("failure", run_id=6, created="2026-12-09T09:00:00Z")
    green = branch_deploy("success", run_id=7, created="2026-12-09T10:00:00Z")
    other = branch_deploy("skipped", run_id=8, created="2026-12-09T08:00:00Z", name="Frontend Deploy")
    gate = run_gate(tmp_path, {ON_COMMIT: [runs()], COMPARE: [compare("README.md")], ON_BRANCH: [runs(green, red, other)]})
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert gate.outputs["failed"] == ""


def test_push_that_deploys_nothing_judges_only_finished_deploys(tmp_path: Path) -> None:
    """A deploy still running past the settle budget is not a failure, so the last finished run decides."""
    green = branch_deploy("success", run_id=6, created="2026-12-09T09:00:00Z")
    running = branch_deploy(None, run_id=7, created="2026-12-09T10:00:00Z")
    gate = run_gate(tmp_path, {ON_COMMIT: [runs()], COMPARE: [compare("README.md")], ON_BRANCH: [runs(running, green)]})
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert gate.outputs["failed"] == ""
    assert "::warning::Still waiting on Deploy Backend run 7" in gate.log


def test_push_whose_expected_deploy_never_starts_fails_on_a_failed_latest_deploy(tmp_path: Path) -> None:
    """An expected deploy that never started leaves the branch's last deploy in place, failure included."""
    red = branch_deploy("failure", run_id=7, created="2026-12-09T10:00:00Z")
    gate = run_gate(tmp_path, {ON_COMMIT: [runs()], COMPARE: [compare("backend/app/main.py")], ON_BRANCH: [runs(red)]})
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert gate.outputs["failed"] == "Deploy Backend run 7 attempt 1 on aaaaaaa concluded failure"


def test_push_production_fails_when_the_latest_deploy_on_main_did_not_succeed(tmp_path: Path) -> None:
    """Production gets the same check, against the deploys on main."""
    red = branch_deploy("failure", run_id=7, created="2026-12-09T10:00:00Z")
    on_main = "repos/WebbPulse/Example/actions/runs?branch=main"
    gate = run_gate(
        tmp_path,
        {ON_COMMIT: [runs()], COMPARE: [compare("README.md")], on_main: [runs(red)]},
        FALLBACK_BRANCH="main",
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert gate.outputs["environment"] == "production"
    assert gate.outputs["failed"] == "Deploy Backend run 7 attempt 1 on aaaaaaa concluded failure"


def test_push_owns_the_suite_with_a_warning_when_the_branch_deploys_are_refused(tmp_path: Path) -> None:
    """A refused branch listing does not withhold the check; the push run owns the suite and says why."""
    gate = run_gate(tmp_path, {ON_COMMIT: [runs()], COMPARE: [compare("README.md")], ON_BRANCH: [runs(), None]})
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert "::warning::GitHub did not list the deploy runs on staging" in gate.log


def test_push_production_targets_production_read_only(tmp_path: Path) -> None:
    """A push to the production branch verifies production, read only."""
    on_main = "repos/WebbPulse/Example/actions/runs?branch=main"
    gate = run_gate(
        tmp_path,
        {ON_COMMIT: [runs()], COMPARE: [compare("docs/x.md")], on_main: [runs()]},
        FALLBACK_BRANCH="main",
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert gate.outputs["environment"] == "production"
    assert gate.outputs["read-only"] == "true"


@pytest.mark.parametrize("deploy_workflows", [NAMES, ""])
def test_dispatch_warns_that_its_check_may_not_satisfy_the_ruleset(tmp_path: Path, deploy_workflows: str) -> None:
    """A dispatched run owns the suite and says in the job summary how to get a counted check."""
    summary = tmp_path / "summary.md"
    gate = run_gate(
        tmp_path,
        {**SETTLED, ON_COMMIT: [runs()]},
        EVENT_NAME="workflow_dispatch",
        DEPLOY_WORKFLOWS=deploy_workflows,
        GITHUB_STEP_SUMMARY=str(summary),
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert bool(gate.calls) is bool(deploy_workflows)
    assert "::warning::A dispatched run" in gate.log
    written = summary.read_text(encoding="utf-8")
    assert "push or pull_request" in written
    assert "gh run rerun" in written
    assert "never merge it by API" in written


STAGING_CHECK = f"repos/WebbPulse/Example/commits/{SHA}/check-runs?check_name=e2e%20%28staging%29"
DEPLOYED_AT = "2027-01-01T06:36:51Z"
HISTORY = f"repos/WebbPulse/Example/commits?sha={SHA}"
SETTLED: dict[str, list[object]] = {
    HISTORY: [[{"sha": SHA}, {"sha": BEFORE}]],
    ON_BRANCH: [{"workflow_runs": []}],
}


def finished(name: str, run_id: int, conclusion: str = "success") -> dict[str, object]:
    """Build a finished deploy run on the dispatched commit.

    Args:
        name: The deploy workflow's name.
        run_id: The run id.
        conclusion: The run's conclusion.

    Returns:
        The run mapping.
    """
    return run(
        {
            "id": run_id,
            "name": name,
            "status": "completed",
            "conclusion": conclusion,
            "run_attempt": 1,
            "created_at": "2027-01-01T06:30:00Z",
            "updated_at": DEPLOYED_AT,
        }
    )


def check_opened(started_at: str, app: str = "github-actions") -> dict[str, object]:
    """List one e2e check run on the dispatched commit.

    Args:
        started_at: When the check run started.
        app: The slug of the App that published it.

    Returns:
        The listing mapping.
    """
    return {"check_runs": [{"app": {"slug": app}, "started_at": started_at, "status": "in_progress"}]}


@pytest.mark.parametrize("status", ["queued", "waiting", "in_progress"])
def test_a_dispatched_run_waits_for_every_listed_deploy(tmp_path: Path, status: str) -> None:
    """The frontend's dispatch must not test the old backend while its deploy is still moving."""
    frontend = finished("Frontend Deploy", 2)
    moving = run({"id": 1, "status": status})
    gate = run_gate(
        tmp_path,
        {
            **SETTLED,
            ON_COMMIT: [runs(frontend, moving), runs(frontend, moving), runs(frontend, finished("Deploy Backend", 1))],
            STAGING_CHECK: [{"check_runs": []}],
        },
        EVENT_NAME="workflow_dispatch",
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert gate.sleeps == [120]


def test_a_dispatched_run_never_passes_a_deploy_that_outlasts_the_wait(tmp_path: Path) -> None:
    """Running out of time fails the run and leaves the commit without a check."""
    gate = run_gate(tmp_path, {ON_COMMIT: [runs(run())]}, EVENT_NAME="workflow_dispatch", DEPLOY_ATTEMPTS="3")
    assert gate.process.returncode == 1
    assert gate.outputs == {}
    assert "did not finish within 6 minutes" in gate.log


@pytest.mark.parametrize("status", ["queued", "waiting", "in_progress"])
def test_a_deploy_that_never_finishes_ends_the_dispatched_run_in_half_an_hour(tmp_path: Path, status: str) -> None:
    """With the shipped limits the run stops by itself, inside the job's timeout, and says what to do."""
    gate = run_gate(tmp_path, {ON_COMMIT: [runs(run({"id": 1, "status": status}))]}, EVENT_NAME="workflow_dispatch")
    job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["gate"]
    assert gate.process.returncode == 1
    assert gate.outputs == {}
    assert gate.sleeps == [120] * 15
    assert sum(gate.sleeps) < job["timeout-minutes"] * 60
    assert f"::error::Deploy Backend on {SHA} did not finish within 30 minutes" in gate.log
    assert "The suite did not run and no check run was published." in gate.log
    assert "Dispatch it again once that deploy has finished." in gate.log


def test_a_waiting_gate_holds_no_lock_and_starts_no_suite() -> None:
    """Only the suite job queues, and it needs the gate's go-ahead, so a wait blocks no other run."""
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert "concurrency" not in document
    assert "concurrency" not in document["jobs"]["gate"]
    assert document["jobs"]["e2e"]["needs"] == "gate"
    assert document["jobs"]["e2e"]["if"] == "needs.gate.outputs.run == 'true'"


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_a_dispatched_run_publishes_a_failed_deploy(tmp_path: Path, conclusion: str) -> None:
    """A commit whose deploy did not succeed is not on staging, so the suite never runs there."""
    gate = run_gate(
        tmp_path,
        {ON_COMMIT: [runs(finished("Frontend Deploy", 2), finished("Deploy Backend", 1, conclusion))]},
        EVENT_NAME="workflow_dispatch",
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert gate.outputs["failed"] == f"Deploy Backend run 1 attempt 1 concluded {conclusion}"


@pytest.mark.parametrize(
    ("check", "owns"),
    [
        (check_opened("2027-01-01T06:37:10Z"), False),
        (check_opened("2027-01-01T06:33:44Z"), True),
        (check_opened("2027-01-01T06:37:10Z", app="another-app"), True),
        ({"check_runs": []}, True),
    ],
)
def test_a_dispatched_run_that_waited_yields_to_the_one_that_did_not(
    tmp_path: Path,
    check: dict[str, object],
    owns: bool,  # noqa: FBT001
) -> None:
    """The last deploy dispatches a run too, so the one that waited must not test the commit twice."""
    settled = runs(finished("Frontend Deploy", 2), finished("Deploy Backend", 1))
    gate = run_gate(
        tmp_path,
        {**SETTLED, ON_COMMIT: [runs(run()), runs(run()), settled], STAGING_CHECK: [check]},
        EVENT_NAME="workflow_dispatch",
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == str(owns).lower()
    assert gate.outputs["failed"] == ""


def test_a_dispatched_run_on_a_settled_commit_repeats_the_suite(tmp_path: Path) -> None:
    """Asking again for a commit that is already deployed always runs the suite."""
    gate = run_gate(
        tmp_path,
        {
            **SETTLED,
            ON_COMMIT: [runs(finished("Frontend Deploy", 2), finished("Deploy Backend", 1))],
            STAGING_CHECK: [check_opened("2027-01-01T06:37:10Z")],
        },
        EVENT_NAME="workflow_dispatch",
    )
    assert gate.outputs["run"] == "true", gate.log
    assert gate.sleeps == []


@pytest.mark.parametrize(
    ("branch", "code"),
    [([runs(run({"id": 7, "status": "waiting"}, sha=BEFORE))], 1), ([runs()], 0), (None, 1)],
    ids=["older-held", "settled", "refused"],
)
def test_with_turns_on_a_dispatched_run_needs_older_deploys_finished(
    tmp_path: Path, branch: list[object] | None, code: int
) -> None:
    """A commit that deploys nothing cannot pass by hand while an older one is still held."""
    fixture: dict[str, list[object]] = {
        ON_COMMIT: [runs()],
        HISTORY: [[{"sha": SHA}, {"sha": BEFORE}]],
    }
    if branch is not None:
        fixture[ON_BRANCH] = branch
    gate = run_gate(tmp_path, fixture, EVENT_NAME="workflow_dispatch", STAGING_TURNS="true")
    assert gate.process.returncode == code, gate.log
    assert gate.outputs.get("run") == ("true" if code == 0 else None)


def older_deploy(run_id: int, conclusion: str, *, sha: str = BEFORE, name: str = "Frontend Deploy") -> dict[str, object]:
    """Build a finished deploy of another commit on the branch; a higher id was created later.

    Args:
        run_id: The run id, also the minute it was created.
        conclusion: The run's conclusion.
        sha: The commit it deployed.
        name: The deploy workflow's name.

    Returns:
        The run mapping.
    """
    return run(
        {
            "id": run_id,
            "name": name,
            "status": "completed",
            "conclusion": conclusion,
            "run_attempt": 1,
            "created_at": f"2027-01-01T05:{run_id:02d}:00Z",
        },
        sha=sha,
    )


@pytest.mark.parametrize("turns", ["true", "false"])
@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
@pytest.mark.parametrize("own", [(), (finished("Deploy Backend", 30),)], ids=["deploys-nothing", "deploys-the-other"])
def test_a_dispatched_run_fails_when_an_older_deploy_did_not_succeed(
    tmp_path: Path, own: tuple[dict[str, object], ...], conclusion: str, turns: str
) -> None:
    """The target contains the older commit, so staging without that deploy does not hold the target."""
    gate = run_gate(
        tmp_path,
        {
            **SETTLED,
            ON_COMMIT: [runs(*own)],
            ON_BRANCH: [runs(*own, older_deploy(7, conclusion), older_deploy(3, "success"))],
        },
        EVENT_NAME="workflow_dispatch",
        STAGING_TURNS=turns,
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert gate.outputs["failed"] == f"Frontend Deploy run 7 attempt 1 on {BEFORE[:7]} concluded {conclusion}"


@pytest.mark.parametrize("turns", ["true", "false"])
@pytest.mark.parametrize(
    "others",
    [
        (older_deploy(7, "failure"), older_deploy(9, "success")),
        (older_deploy(7, "success"), older_deploy(9, "failure", sha=OTHER_SHA)),
    ],
    ids=["later-success", "newer-commit-failed"],
)
def test_a_dispatched_run_ignores_a_cleared_failure_and_a_newer_commits(
    tmp_path: Path, others: tuple[dict[str, object], ...], turns: str
) -> None:
    """A later green run deployed the older commit's work, and a newer commit is not part of the target."""
    gate = run_gate(
        tmp_path,
        {**SETTLED, ON_COMMIT: [runs()], ON_BRANCH: [runs(*others)]},
        EVENT_NAME="workflow_dispatch",
        STAGING_TURNS=turns,
    )
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "true"
    assert gate.outputs["failed"] == ""


@pytest.mark.parametrize("missing", [HISTORY, ON_BRANCH])
def test_a_dispatched_run_never_runs_the_suite_when_older_deploys_cannot_be_read(tmp_path: Path, missing: str) -> None:
    """Without GitHub's answer an older failure could be hidden, so the run fails and publishes nothing."""
    fixture = {path: answers for path, answers in SETTLED.items() if path != missing}
    gate = run_gate(tmp_path, {**fixture, ON_COMMIT: [runs()]}, EVENT_NAME="workflow_dispatch")
    assert gate.process.returncode == 1
    assert gate.outputs == {}
    assert "no check run was published" in gate.log


@pytest.mark.parametrize("event", ["push", "workflow_run"])
def test_only_a_dispatch_warns_about_the_ruleset(tmp_path: Path, event: str) -> None:
    """Push and workflow_run runs publish into their own event's suite, so they do not warn."""
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    gate = run_gate(tmp_path, {}, EVENT_NAME=event, DEPLOY_WORKFLOWS="", GITHUB_STEP_SUMMARY=str(summary))
    assert gate.process.returncode == 0, gate.log
    assert "A dispatched run" not in gate.log
    assert summary.read_text(encoding="utf-8") == ""


def test_gate_checks_out_only_the_pushed_commits_workflows() -> None:
    """The checkout that feeds the filter evaluation is sparse, credential free and push only."""
    checkout = next(step for step in gate_steps() if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", str(checkout["uses"]))
    assert checkout["if"] == "github.event_name == 'push' && inputs.deploy-workflows != ''"
    options = checkout["with"]
    assert isinstance(options, dict)
    assert options["sparse-checkout"] == ".github/workflows"
    assert options["persist-credentials"] is False
    assert options["path"] == ".e2e-gate"
    env = decide_step()["env"]
    assert isinstance(env, dict)
    assert env["WORKFLOWS_DIR"] == "${{ github.workspace }}/.e2e-gate/.github/workflows"


def sha_guard_step() -> dict[str, object]:
    """Return the step that checks a set sha input is on the dispatched branch.

    Returns:
        The step whose id is verify-sha.
    """
    return next(step for step in gate_steps() if step.get("id") == "verify-sha")


def run_sha_guard(tmp_path: Path, fixture: dict[str, list[object]], **env: str) -> Gate:
    """Run the sha guard step's script with a stubbed gh.

    Args:
        tmp_path: A scratch directory.
        fixture: API path prefixes mapped to the responses served in turn; the last repeats.
        **env: Step environment variables to override.

    Returns:
        The finished guard.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    script_path = tools / "gh.py"
    script_path.write_text(GH_STUB, encoding="utf-8")
    wrapper = tools / "gh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script_path}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    for binary in ("jq", "bash"):
        found = shutil.which(binary)
        assert found, f"{binary} is required to run the guard"
        (tools / binary).symlink_to(found)
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"calls": [], "served": {}}), encoding="utf-8")
    declared = sha_guard_step()["env"]
    assert isinstance(declared, dict)
    environment = {
        "PATH": str(tools),
        "GH_TOKEN": "token",
        "REPOSITORY": "WebbPulse/Example",
        "INPUT_SHA": SHA,
        "BRANCH": "staging",
        "GH_FIXTURE": str(fixture_path),
        "GH_STATE": str(state_path),
        **env,
    }
    assert set(declared) <= set(environment)
    script = sha_guard_step()["run"]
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
    return Gate(process=process, outputs={}, calls=list(state["calls"]))


ON_STAGING = f"repos/WebbPulse/Example/compare/staging...{SHA}"


def test_sha_guard_runs_first_and_only_for_a_set_sha() -> None:
    """The guard precedes the checkout and the decide step, so nothing touches an unverified sha."""
    steps = gate_steps()
    assert steps[0].get("id") == "verify-sha"
    assert steps[0]["if"] == "inputs.sha != ''"
    ids = [step.get("id") for step in steps]
    checkout = next(index for index, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert ids.index("verify-sha") < checkout < ids.index("decide")


def test_sha_guard_interpolates_only_through_env() -> None:
    """Every expression reaches the script as an environment variable, never inline in run."""
    step = sha_guard_step()
    script = step["run"]
    assert isinstance(script, str)
    assert "${{" not in script
    assert step["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "REPOSITORY": "${{ github.repository }}",
        "INPUT_SHA": "${{ inputs.sha }}",
        "BRANCH": "${{ github.event.workflow_run.head_branch || github.ref_name }}",
    }


def test_gate_token_stays_read_only_on_contents() -> None:
    """The compare call needs only contents read, which the gate already holds and does not widen."""
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    gate = jobs["gate"]
    assert isinstance(gate, dict)
    assert gate["permissions"] == {"contents": "read", "actions": "read", "checks": "write"}


@pytest.mark.parametrize("relation", ["identical", "behind"])
def test_sha_guard_accepts_a_commit_on_the_branch(tmp_path: Path, relation: str) -> None:
    """A sha the branch already carries passes after one compare against that branch."""
    guard = run_sha_guard(tmp_path, {ON_STAGING: [{"status": relation}]})
    assert guard.process.returncode == 0, guard.log
    assert guard.calls == [ON_STAGING]


@pytest.mark.parametrize("relation", ["ahead", "diverged"])
def test_sha_guard_rejects_a_commit_off_the_branch(tmp_path: Path, relation: str) -> None:
    """A sha from a fork or an unmerged branch fails the gate."""
    guard = run_sha_guard(tmp_path, {ON_STAGING: [{"status": relation}]})
    assert guard.process.returncode == 1
    assert f"::error::{SHA} is not on staging (compare status '{relation}')" in guard.log


def test_sha_guard_fails_when_the_compare_fails(tmp_path: Path) -> None:
    """A sha GitHub cannot compare against the branch fails closed."""
    guard = run_sha_guard(tmp_path, {})
    assert guard.process.returncode != 0
    assert guard.calls == [ON_STAGING]


@pytest.mark.parametrize("sha", ["staging", "c" * 7, "C" * 40, "c" * 41, f"{'c' * 39}/", f"{'c' * 40}\n"])
def test_sha_guard_rejects_anything_but_a_full_sha_before_calling_github(tmp_path: Path, sha: str) -> None:
    """A branch name, short sha or path never reaches the compare URL."""
    guard = run_sha_guard(tmp_path, {}, INPUT_SHA=sha)
    assert guard.process.returncode == 1
    assert "sha must be a full 40 character lowercase commit sha" in guard.log
    assert guard.calls == []


def test_sha_guard_compares_against_the_run_branch(tmp_path: Path) -> None:
    """A production run checks the sha against main."""
    on_main = f"repos/WebbPulse/Example/compare/main...{SHA}"
    guard = run_sha_guard(tmp_path, {on_main: [{"status": "identical"}]}, BRANCH="main")
    assert guard.process.returncode == 0, guard.log
    assert guard.calls == [on_main]


def test_gate_budget_fits_inside_its_timeout() -> None:
    """The longest push wait, start plus settle, stays inside the gate job's timeout."""
    env = decide_step()["env"]
    assert isinstance(env, dict)
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    gate = jobs["gate"]
    assert isinstance(gate, dict)
    longest_push = (
        int(env["START_POLL_SECONDS"]) * int(env["START_ATTEMPTS"])
        + int(env["GRACE_SECONDS"])
        + int(env["SETTLE_POLL_SECONDS"]) * int(env["SETTLE_ATTEMPTS"])
    )
    longest_deploy = int(env["DEPLOY_POLL_SECONDS"]) * int(env["DEPLOY_ATTEMPTS"])
    assert max(longest_push, longest_deploy) < int(gate["timeout-minutes"]) * 60 - 300


def test_gate_polls_deploy_runs_no_more_than_every_two_minutes() -> None:
    """Every loop that lists deploy runs sleeps at least two minutes, sparing the shared REST budget."""
    env = decide_step()["env"]
    assert isinstance(env, dict)
    for name in ("START_POLL_SECONDS", "SETTLE_POLL_SECONDS", "DEPLOY_POLL_SECONDS"):
        assert int(env[name]) >= 120, name


def deployed(name: str, conclusion: str | None, *, run_id: int, finished: str, attempt: int = 1) -> dict[str, object]:
    """Build a deploy run on the verified commit.

    Args:
        name: The deploy workflow's name.
        conclusion: The run's conclusion, or None while it is still running.
        run_id: The run's id.
        finished: The run's updated_at timestamp.
        attempt: The run's attempt number.

    Returns:
        The run mapping.
    """
    return run(
        {
            "id": run_id,
            "name": name,
            "run_attempt": attempt,
            "status": "in_progress" if conclusion is None else "completed",
            "conclusion": conclusion,
            "updated_at": finished,
        }
    )


def run_deploy_gate(tmp_path: Path, listings: list[object], *, run_id: int, attempt: int = 1) -> Gate:
    """Run the gate for a workflow_run event a staging deploy triggered.

    Args:
        tmp_path: A scratch directory.
        listings: The runs listings on the deployed commit, served in turn.
        run_id: The triggering deploy run's id.
        attempt: The triggering deploy run's attempt.

    Returns:
        The finished gate.
    """
    return run_gate(
        tmp_path,
        {ON_COMMIT: listings},
        EVENT_NAME="workflow_run",
        HEAD_SHA=SHA,
        HEAD_BRANCH="staging",
        THIS_RUN_ID=str(run_id),
        THIS_RUN_ATTEMPT=str(attempt),
        FALLBACK_BRANCH="main",
        GITHUB_SHA=OTHER_SHA,
    )


def test_deploy_trigger_waits_for_its_sibling_then_the_last_green_owns_the_suite(tmp_path: Path) -> None:
    """The check waits for every deploy on the staging commit and lands on that commit, not main's head."""
    backend_running = deployed("Deploy Backend", None, run_id=1, finished="2026-12-09T10:00:00Z")
    backend_green = deployed("Deploy Backend", "success", run_id=1, finished="2026-12-09T10:20:00Z")
    frontend_green = deployed("Frontend Deploy", "success", run_id=2, finished="2026-12-09T10:05:00Z")
    listings: list[object] = [runs(backend_running, frontend_green), runs(backend_green, frontend_green)]
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend").mkdir()
    owner = run_deploy_gate(tmp_path / "backend", listings, run_id=1)
    assert owner.process.returncode == 0, owner.log
    assert "Waiting for Deploy Backend" in owner.log
    assert owner.outputs == {"run": "true", "sha": SHA, "environment": "staging", "read-only": "false", "failed": ""}
    sibling = run_deploy_gate(tmp_path / "frontend", listings, run_id=2)
    assert sibling.outputs["run"] == "false"
    assert sibling.outputs["failed"] == ""


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_a_deploy_that_did_not_succeed_fails_the_check_on_its_commit(tmp_path: Path, conclusion: str) -> None:
    """A failed deploy publishes a failed check on the deployed commit instead of none at all."""
    failed = deployed("Deploy Backend", conclusion, run_id=1, finished="2026-12-09T10:20:00Z")
    gate = run_deploy_gate(tmp_path, [runs(failed)], run_id=1)
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert gate.outputs["sha"] == SHA
    assert gate.outputs["environment"] == "staging"
    assert gate.outputs["failed"] == f"Deploy Backend run 1 attempt 1 concluded {conclusion}"
    assert "::error::Deploy Backend run 1" in gate.log


def test_a_failed_sibling_fails_the_check_without_waiting_on_a_running_one(tmp_path: Path) -> None:
    """Any failed deploy settles the commit as failed, even while another deploy is still running."""
    backend_running = deployed("Deploy Backend", None, run_id=1, finished="2026-12-09T10:00:00Z")
    frontend_failed = deployed("Frontend Deploy", "failure", run_id=2, finished="2026-12-09T10:05:00Z")
    gate = run_deploy_gate(tmp_path, [runs(backend_running, frontend_failed)], run_id=1)
    assert gate.outputs["failed"] == "Frontend Deploy run 2 attempt 1 concluded failure"
    assert "Waiting for" not in gate.log
    assert len(gate.calls) == 2


def test_a_deploy_re_run_to_green_owns_the_suite(tmp_path: Path) -> None:
    """The re-run attempt that turned green runs the suite, replacing the failed check."""
    backend = deployed("Deploy Backend", "success", run_id=1, finished="2026-12-09T10:40:00Z", attempt=2)
    frontend = deployed("Frontend Deploy", "success", run_id=2, finished="2026-12-09T10:05:00Z")
    gate = run_deploy_gate(tmp_path, [runs(backend, frontend)], run_id=1, attempt=2)
    assert gate.outputs["run"] == "true"
    assert gate.outputs["failed"] == ""


def test_a_skipped_deploy_counts_as_green(tmp_path: Path) -> None:
    """A deploy whose jobs all skipped deployed nothing wrong, so it does not fail the commit."""
    skipped = deployed("Deploy Backend", "skipped", run_id=1, finished="2026-12-09T10:20:00Z")
    gate = run_deploy_gate(tmp_path, [runs(skipped)], run_id=1)
    assert gate.outputs["run"] == "true"
    assert gate.outputs["failed"] == ""


def test_deploys_still_running_after_the_budget_yield_with_a_warning(tmp_path: Path) -> None:
    """A gate that runs out of polls leaves the check to the run the last deploy triggers."""
    running = deployed("Deploy Backend", None, run_id=1, finished="2026-12-09T10:00:00Z")
    gate = run_deploy_gate(tmp_path, [runs(running)], run_id=2)
    assert gate.outputs["run"] == "false"
    assert gate.outputs["failed"] == ""
    assert "::warning::The deploy workflows on" in gate.log


def test_gate_publishes_the_failed_deploy_on_the_deployed_commit() -> None:
    """The failure check carries the suite's check name and lands on the gate's commit."""
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    gate = jobs["gate"]
    assert isinstance(gate, dict)
    assert gate["permissions"] == {"contents": "read", "actions": "read", "checks": "write"}
    outputs = gate["outputs"]
    assert isinstance(outputs, dict)
    assert outputs["failed"] == "${{ steps.decide.outputs.failed }}"
    step = next(step for step in gate_steps() if step.get("name") == "Publish the failed deploy as the check run")
    assert step["if"] == "steps.decide.outputs.failed != ''"
    assert re.fullmatch(r"actions/github-script@[0-9a-f]{40}", str(step["uses"]))
    env = step["env"]
    assert isinstance(env, dict)
    assert env["TARGET_SHA"] == "${{ steps.decide.outputs.sha }}"
    assert "format('e2e ({0})', steps.decide.outputs.environment)" in str(env["CHECK_NAME"])
    script = step["with"]["script"]
    assert 'conclusion: "failure"' in script
    assert "head_sha: process.env.TARGET_SHA" in script


HEAD_OF_STAGING = "e" * 40
BRANCH_HEAD = "repos/WebbPulse/Example/branches/staging"
TO_NEWER = f"repos/WebbPulse/Example/compare/{SHA}...{HEAD_OF_STAGING}"


def on_branch(  # noqa: PLR0913
    name: str,
    conclusion: str | None,
    *,
    run_id: int,
    sha: str = SHA,
    created: str = "2026-12-09T10:00:00Z",
    finished: str = "2026-12-09T10:10:00Z",
    attempt: int = 1,
) -> dict[str, object]:
    """Build a deploy run as the branch's runs listing returns it.

    Args:
        name: The deploy workflow's name.
        conclusion: The run's conclusion, or None while it is still running.
        run_id: The run's id.
        sha: The commit the run deploys.
        created: The run's created_at timestamp.
        finished: The run's updated_at timestamp.
        attempt: The run's attempt number.

    Returns:
        The run mapping.
    """
    return deployed(name, conclusion, run_id=run_id, finished=finished, attempt=attempt) | {
        "head_sha": sha,
        "created_at": created,
    }


def moved_to(head: str) -> dict[str, list[object]]:
    """Serve the staging branch head, and a compare that puts it ahead of the verified commit.

    Args:
        head: The branch head's sha.

    Returns:
        Fixture entries for the branch and compare reads.
    """
    return {BRANCH_HEAD: [{"commit": {"sha": head}}], TO_NEWER: [{"status": "ahead"}]}


def run_newest_deploy_gate(
    tmp_path: Path,
    fixture: dict[str, list[object]],
    *,
    run_id: int,
    branch: str = "staging",
) -> Gate:
    """Run the gate for a deploy-triggered event with newest-commit-only set.

    Args:
        tmp_path: A scratch directory.
        fixture: API path prefixes mapped to the responses served in turn.
        run_id: The triggering deploy run's id.
        branch: The deployed branch.

    Returns:
        The finished gate.
    """
    return run_gate(
        tmp_path,
        fixture,
        EVENT_NAME="workflow_run",
        HEAD_SHA=SHA,
        HEAD_BRANCH=branch,
        THIS_RUN_ID=str(run_id),
        THIS_RUN_ATTEMPT="1",
        FALLBACK_BRANCH="main",
        GITHUB_SHA=OTHER_SHA,
        NEWEST_COMMIT_ONLY="true",
    )


def test_newest_the_deploy_that_finished_last_verifies_the_moved_branch_head(tmp_path: Path) -> None:
    """A superseded commit's deploy that finished last runs the suite on the branch head, without waiting."""
    backend = on_branch("Deploy Backend", "success", run_id=1, finished="2026-12-09T10:20:00Z")
    frontend = on_branch("Frontend Deploy", "success", run_id=2, sha=HEAD_OF_STAGING, finished="2026-12-09T10:10:00Z")
    gate = run_newest_deploy_gate(tmp_path, {**moved_to(HEAD_OF_STAGING), ON_BRANCH: [runs(frontend, backend)]}, run_id=1)
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs == {"run": "true", "sha": HEAD_OF_STAGING, "environment": "staging", "read-only": "false", "failed": ""}
    assert gate.sleeps == []
    assert not any(call.startswith(ON_COMMIT) for call in gate.calls)


def test_newest_yields_at_once_while_any_deploy_runs_on_the_branch(tmp_path: Path) -> None:
    """A deploy still running anywhere on the branch triggers the run that decides, so no runner waits for it."""
    backend = on_branch("Deploy Backend", "success", run_id=1, finished="2026-12-09T10:20:00Z")
    frontend = on_branch("Frontend Deploy", None, run_id=2, sha=HEAD_OF_STAGING)
    gate = run_newest_deploy_gate(tmp_path, {**moved_to(HEAD_OF_STAGING), ON_BRANCH: [runs(frontend, backend)]}, run_id=1)
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert gate.outputs["failed"] == ""
    assert gate.sleeps == []
    assert "Frontend Deploy run 2 on eeeeeee is still deploying" in gate.log


def test_newest_a_deploy_that_finished_earlier_yields(tmp_path: Path) -> None:
    """Only the e2e run of the deploy that finished last runs the suite, so a burst runs it once."""
    backend = on_branch("Deploy Backend", "success", run_id=1, finished="2026-12-09T10:20:00Z")
    frontend = on_branch("Frontend Deploy", "success", run_id=2, sha=HEAD_OF_STAGING, finished="2026-12-09T10:10:00Z")
    gate = run_newest_deploy_gate(tmp_path, {**moved_to(HEAD_OF_STAGING), ON_BRANCH: [runs(frontend, backend)]}, run_id=2)
    assert gate.outputs["run"] == "false"
    assert gate.outputs["failed"] == ""
    assert gate.sleeps == []


def test_newest_a_failed_latest_deploy_fails_the_branch_head(tmp_path: Path) -> None:
    """The head fails when the latest run of a listed deploy did not succeed, whichever commit it deployed."""
    backend = on_branch("Deploy Backend", "success", run_id=1, finished="2026-12-09T10:05:00Z")
    frontend = on_branch("Frontend Deploy", "failure", run_id=2, sha=HEAD_OF_STAGING, finished="2026-12-09T10:20:00Z")
    gate = run_newest_deploy_gate(tmp_path, {**moved_to(HEAD_OF_STAGING), ON_BRANCH: [runs(frontend, backend)]}, run_id=2)
    assert gate.outputs["run"] == "false"
    assert gate.outputs["sha"] == HEAD_OF_STAGING
    assert gate.outputs["failed"] == "Frontend Deploy run 2 attempt 1 on eeeeeee concluded failure"


def test_newest_a_failure_a_later_run_of_the_same_deploy_replaced_passes(tmp_path: Path) -> None:
    """Only each deploy's latest run says what the environment holds."""
    failed = on_branch("Frontend Deploy", "cancelled", run_id=2, created="2026-12-09T10:00:00Z", finished="2026-12-09T10:02:00Z")
    replaced = on_branch(
        "Frontend Deploy", "success", run_id=3, sha=HEAD_OF_STAGING, created="2026-12-09T10:01:00Z", finished="2026-12-09T10:15:00Z"
    )
    gate = run_newest_deploy_gate(tmp_path, {**moved_to(HEAD_OF_STAGING), ON_BRANCH: [runs(replaced, failed)]}, run_id=3)
    assert gate.outputs["run"] == "true"
    assert gate.outputs["sha"] == HEAD_OF_STAGING
    assert gate.outputs["failed"] == ""


def test_newest_an_unmoved_branch_verifies_the_deployed_commit(tmp_path: Path) -> None:
    """When the deployed commit is still the head, it is the one verified, with no compare call."""
    backend = on_branch("Deploy Backend", "success", run_id=1)
    gate = run_newest_deploy_gate(tmp_path, {BRANCH_HEAD: [{"commit": {"sha": SHA}}], ON_BRANCH: [runs(backend)]}, run_id=1)
    assert gate.outputs["run"] == "true"
    assert gate.outputs["sha"] == SHA
    assert not any("/compare/" in call for call in gate.calls)


def test_newest_leaves_production_on_its_per_commit_gate(tmp_path: Path) -> None:
    """Production keeps verifying every commit, so the branch head is never read for it."""
    backend = deployed("Deploy Backend", "success", run_id=1, finished="2026-12-09T10:20:00Z")
    gate = run_newest_deploy_gate(tmp_path, {ON_COMMIT: [runs(backend)]}, run_id=1, branch="main")
    assert gate.outputs["run"] == "true"
    assert gate.outputs["environment"] == "production"
    assert not any(call.startswith("repos/WebbPulse/Example/branches/") for call in gate.calls)


def test_newest_falls_back_to_the_per_commit_gate_when_the_branch_runs_are_refused(tmp_path: Path) -> None:
    """A refused branch listing degrades to the old wait on the deployed commit instead of skipping the check."""
    backend = deployed("Deploy Backend", "success", run_id=1, finished="2026-12-09T10:20:00Z")
    gate = run_newest_deploy_gate(tmp_path, {BRANCH_HEAD: [{"commit": {"sha": SHA}}], ON_COMMIT: [runs(backend)]}, run_id=1)
    assert gate.outputs["run"] == "true"
    assert gate.outputs["sha"] == SHA
    assert "::warning::GitHub did not list the deploy runs on staging" in gate.log


def test_newest_push_of_a_superseded_commit_yields_at_once(tmp_path: Path) -> None:
    """A push run whose commit is no longer the head publishes nothing, because the head's runs decide."""
    gate = run_gate(tmp_path, moved_to(HEAD_OF_STAGING), NEWEST_COMMIT_ONLY="true")
    assert gate.process.returncode == 0, gate.log
    assert gate.outputs["run"] == "false"
    assert gate.outputs["failed"] == ""
    assert gate.sleeps == []
    assert not any(call.startswith(COMPARE) for call in gate.calls)


def test_newest_push_yields_to_a_deploy_of_an_earlier_commit(tmp_path: Path) -> None:
    """A push that deploys nothing does not wait out an earlier deploy; that deploy's e2e run verifies the head."""
    running = on_branch("Deploy Backend", None, run_id=7, sha=OTHER_SHA)
    gate = run_gate(
        tmp_path,
        {BRANCH_HEAD: [{"commit": {"sha": SHA}}], ON_COMMIT: [runs()], COMPARE: [compare("README.md")], ON_BRANCH: [runs(running)]},
        NEWEST_COMMIT_ONLY="true",
    )
    assert gate.outputs["run"] == "false"
    assert gate.outputs["failed"] == ""
    assert sum(gate.sleeps) < 120


def test_newest_push_waits_under_two_minutes_for_an_expected_deploy(tmp_path: Path) -> None:
    """An expected deploy that never starts is looked for once, so the push run owns its check within two minutes."""
    gate = run_gate(
        tmp_path,
        {BRANCH_HEAD: [{"commit": {"sha": SHA}}], ON_COMMIT: [runs()], COMPARE: [compare("backend/app.py")], ON_BRANCH: [runs()]},
        NEWEST_COMMIT_ONLY="true",
    )
    assert gate.outputs["run"] == "true"
    assert gate.outputs["sha"] == SHA
    assert gate.sleeps == [100]


def test_newest_push_fails_when_the_latest_deploy_on_the_branch_failed(tmp_path: Path) -> None:
    """A commit that deploys nothing inherits the environment, so a failed latest deploy fails it."""
    failed = on_branch("Deploy Backend", "failure", run_id=7, sha=OTHER_SHA)
    gate = run_gate(
        tmp_path,
        {BRANCH_HEAD: [{"commit": {"sha": SHA}}], ON_COMMIT: [runs()], COMPARE: [compare("README.md")], ON_BRANCH: [runs(failed)]},
        NEWEST_COMMIT_ONLY="true",
    )
    assert gate.outputs["run"] == "false"
    assert gate.outputs["sha"] == SHA
    assert gate.outputs["failed"] == "Deploy Backend run 7 attempt 1 on aaaaaaa concluded failure"


def test_newest_waits_fit_inside_two_minutes() -> None:
    """No newest-commit-only path sleeps two minutes or more waiting for a deploy."""
    env = decide_step()["env"]
    assert isinstance(env, dict)
    assert env["NEWEST_COMMIT_ONLY"] == "${{ inputs.newest-commit-only }}"
    assert max(int(env["NEWEST_START_SECONDS"]), int(env["GRACE_SECONDS"])) < 120


def test_newest_suite_jobs_queue_one_behind_the_running_one() -> None:
    """Suite jobs share one group per caller and staging, never cancelling a running suite."""
    concurrency = suite_job()["concurrency"]
    assert isinstance(concurrency, dict)
    assert concurrency["cancel-in-progress"] is False
    group = str(concurrency["group"])
    assert "inputs.newest-commit-only && needs.gate.outputs.environment == 'staging'" in group
    assert "format('e2e-suite-{0}-{1}', github.workflow, needs.gate.outputs.environment)" in group
    assert "format('e2e-suite-{0}-{1}', github.run_id, github.run_attempt)" in group


def test_template_verifies_only_the_newest_staging_commit() -> None:
    """The product template opts in, and the input is declared as an off-by-default boolean."""
    jobs = load_template()["jobs"]
    assert isinstance(jobs, dict)
    inputs = jobs["e2e"]["with"]
    assert isinstance(inputs, dict)
    assert inputs["newest-commit-only"] is True
    triggers = load_workflow()[True]
    assert isinstance(triggers, dict)
    declared = triggers["workflow_call"]["inputs"]["newest-commit-only"]
    assert declared["type"] == "boolean"
    assert declared["default"] is False


def suite_job() -> dict[str, object]:
    """Return the job that runs the suite.

    Returns:
        The e2e job mapping.
    """
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["e2e"]
    assert isinstance(job, dict)
    return job


def suite_step(name: str) -> dict[str, object]:
    """Return one step of the suite job by name.

    Args:
        name: The step's name.

    Returns:
        The step mapping.
    """
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    return next(step for step in steps if isinstance(step, dict) and step.get("name") == name)


def forward_variables(tmp_path: Path, environment: str, variables: dict[str, str]) -> dict[str, str]:
    """Run the step that forwards the Environment's E2E_ variables.

    Args:
        tmp_path: Scratch directory for the GITHUB_ENV file.
        environment: The resolved target environment.
        variables: The Environment's variables, as ``toJSON(vars)`` renders them.

    Returns:
        The variables the step wrote to GITHUB_ENV.
    """
    github_env = tmp_path / "github_env"
    github_env.write_text("", encoding="utf-8")
    script = suite_step("Forward the Environment's E2E_ variables")["run"]
    assert isinstance(script, str)
    bash = shutil.which("bash")
    assert bash is not None
    process = subprocess.run(  # noqa: S603
        [bash, "-c", script],
        env={
            "PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin",
            "VARS_JSON": json.dumps(variables),
            "GITHUB_ENV": str(github_env),
            "E2E_ENVIRONMENT": environment,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert process.returncode == 0, process.stderr
    written: dict[str, str] = {}
    lines = iter(github_env.read_text(encoding="utf-8").splitlines())
    for line in lines:
        key, delimiter = line.split("<<", 1)
        written[key] = next(lines)
        assert next(lines) == delimiter
    return written


def test_identity_route_keys_input_is_declared() -> None:
    """Callers can pass the gate's enforced keys as an optional string input."""
    triggers = load_workflow()[True]
    assert isinstance(triggers, dict)
    declared = triggers["workflow_call"]["inputs"]
    assert isinstance(declared, dict)
    assert declared["identity-route-keys"] == {
        "description": declared["identity-route-keys"]["description"],
        "type": "string",
        "required": False,
        "default": "",
    }
    assert "E2E_IDENTITY_ROUTE_KEYS" in declared["identity-route-keys"]["description"]


def test_identity_route_keys_resolve_on_staging_only() -> None:
    """The input wins over the Environment variable, and only a staging run resolves either."""
    env = suite_job()["env"]
    assert isinstance(env, dict)
    assert env["E2E_IDENTITY_ROUTE_KEYS"] == (
        "${{ needs.gate.outputs.environment == 'staging' && "
        "(inputs.identity-route-keys != '' && inputs.identity-route-keys || vars.E2E_IDENTITY_ROUTE_KEYS) || '' }}"
    )


def test_staging_forwards_the_identity_route_keys_variable(tmp_path: Path) -> None:
    """A staging run forwards an Environment's identity route keys to the suite."""
    keys = '["GET /v1/me","POST /v1/alerts"]'
    written = forward_variables(tmp_path, "staging", {"E2E_IDENTITY_ROUTE_KEYS": keys, "E2E_ISSUER": "issuer"})
    assert written == {"E2E_IDENTITY_ROUTE_KEYS": keys, "E2E_ISSUER": "issuer"}


@pytest.mark.parametrize("environment", ["production", "preview"])
def test_other_environments_withhold_the_identity_route_keys_variable(tmp_path: Path, environment: str) -> None:
    """Outside staging the keys never reach the suite, even when the Environment defines them."""
    written = forward_variables(
        tmp_path,
        environment,
        {"E2E_IDENTITY_ROUTE_KEYS": "GET /v1/me", "E2E_ISSUER": "issuer"},
    )
    assert written == {"E2E_ISSUER": "issuer"}


def test_suite_reports_skip_reasons() -> None:
    """Pytest runs with -rs, so every skip and its reason is in the log."""
    script = suite_step("Run the suite")["run"]
    assert isinstance(script, str)
    invocation = script[script.index("python -m pytest") :]
    assert re.search(r"^\s+-rs \\$", invocation, re.MULTILINE)


def load_template() -> dict[object, object]:
    """Parse the product caller template.

    Returns:
        The parsed template.
    """
    document = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_template_runs_on_every_push_to_staging_and_main() -> None:
    """Every staging and main commit fires the caller, whatever paths it touched."""
    triggers = load_template()[True]
    assert isinstance(triggers, dict)
    assert triggers["push"] == {"branches": ["staging", "main"]}
    assert "workflow_dispatch" in triggers
    workflow_run = triggers["workflow_run"]
    assert isinstance(workflow_run, dict)
    jobs = load_template()["jobs"]
    assert isinstance(jobs, dict)
    caller = jobs["e2e"]
    assert isinstance(caller, dict)
    inputs = caller["with"]
    assert isinstance(inputs, dict)
    listed = [name.strip() for name in str(inputs["deploy-workflows"]).split(",")]
    assert listed == workflow_run["workflows"]
    pin = re.search(
        r"uses: WebbPulse/\.github/\.github/workflows/e2e\.yml@([0-9a-f]{40}) # v3\.\d+\.\d+$",
        TEMPLATE.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert pin is not None
    assert str(caller["uses"]).endswith(f"/e2e.yml@{pin.group(1)}")


def test_template_cancels_superseded_runs_per_commit() -> None:
    """One concurrency group per verified commit, so only a newer run on that commit cancels."""
    concurrency = load_template()["concurrency"]
    assert isinstance(concurrency, dict)
    assert concurrency["cancel-in-progress"] is True
    group = str(concurrency["group"])
    assert "github.event.workflow_run.head_sha || github.sha" in group
    assert "github.event.workflow_run.head_branch || github.ref_name" in group


def test_readme_shows_the_template_verbatim() -> None:
    """The caller shape the README documents is the template file, byte for byte."""
    readme = README.read_text(encoding="utf-8")
    template = TEMPLATE.read_text(encoding="utf-8")
    assert f"```yaml\n{template}```" in readme


def test_template_is_valid_for_the_reusable_workflow() -> None:
    """Every input the template passes is declared by e2e.yml."""
    triggers = load_workflow()[True]
    assert isinstance(triggers, dict)
    declared = triggers["workflow_call"]["inputs"]
    assert isinstance(declared, dict)
    jobs = load_template()["jobs"]
    assert isinstance(jobs, dict)
    caller = jobs["e2e"]
    assert isinstance(caller, dict)
    inputs = caller["with"]
    assert isinstance(inputs, dict)
    assert set(inputs) <= set(declared)
    permissions = caller["permissions"]
    assert isinstance(permissions, dict)
    assert permissions["checks"] == "write"
    assert permissions["actions"] == "read"


DOCKER_STUB = """\
import json
import os
import sys

arguments = sys.argv[1:]
with open(os.environ["DOCKER_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": arguments, "auth": os.environ.get("ZAP_AUTH_HEADER_VALUE")}) + "\\n")
if arguments[0] == "pull":
    sys.exit(0)
work = next(value.split(":", 1)[0] for value in arguments if value.endswith(":/zap/wrk:rw"))
report = arguments[arguments.index("-w") + 1]
with open(os.path.join(work, report), "w", encoding="utf-8") as handle:
    handle.write("PASS: 1, WARN-NEW: 2\\n")
if "ZAP_JSON" in os.environ:
    with open(os.path.join(work, arguments[arguments.index("-J") + 1]), "w", encoding="utf-8") as handle:
        handle.write(os.environ["ZAP_JSON"])
sys.exit(int(os.environ.get("ZAP_EXIT", "0")))
"""

AWS_STUB = """\
import os
import sys

with open(os.environ["AWS_LOG"], "a", encoding="utf-8") as handle:
    handle.write(" ".join(sys.argv[1:]) + "\\n")
with open(os.environ["SIGNING_KEY_PEM"], encoding="utf-8") as handle:
    sys.stdout.write(handle.read())
"""

STAGING_URL = "https://staging.example.com"


@dataclass
class Scan:
    """The finished ZAP baseline step and what it did.

    Attributes:
        process: The finished bash process.
        docker: Each docker invocation's arguments and the gate cookie it saw.
        aws: Each aws invocation's arguments.
        summary: The step summary it wrote.
        work: The directory mounted into the ZAP container.
    """

    process: subprocess.CompletedProcess[str]
    docker: list[dict[str, object]]
    aws: list[str]
    summary: str
    work: Path

    @property
    def scans(self) -> list[list[str]]:
        """Return the arguments of each docker run.

        Returns:
            One argument list per scan, pulls excluded.
        """
        runs = [entry["argv"] for entry in self.docker if isinstance(entry["argv"], list) and entry["argv"][0] == "run"]
        return [[str(value) for value in argv] for argv in runs]


def zap_job() -> dict[str, object]:
    """Return the ZAP baseline job.

    Returns:
        The zap-baseline job mapping.
    """
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["zap-baseline"]
    assert isinstance(job, dict)
    return job


def zap_step(name: str) -> dict[str, object]:
    """Return one step of the ZAP baseline job by name.

    Args:
        name: The step's name.

    Returns:
        The step mapping.
    """
    steps = zap_job()["steps"]
    assert isinstance(steps, list)
    return next(step for step in steps if isinstance(step, dict) and step.get("name") == name)


def declared_inputs() -> dict[str, dict[str, object]]:
    """Return the reusable workflow's declared inputs.

    Returns:
        Input names mapped to their declarations.
    """
    triggers = load_workflow()[True]
    assert isinstance(triggers, dict)
    declared = triggers["workflow_call"]["inputs"]
    assert isinstance(declared, dict)
    return declared


def signing_key(tmp_path: Path) -> tuple[Path, Path]:
    """Generate an RSA key pair the way the gate's signing key is shaped.

    Args:
        tmp_path: Scratch directory for the PEM files.

    Returns:
        The private and public key paths.
    """
    openssl = shutil.which("openssl")
    assert openssl is not None
    private = tmp_path / "gate.pem"
    public = tmp_path / "gate.pub"
    subprocess.run([openssl, "genrsa", "-out", str(private), "2048"], check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [openssl, "rsa", "-in", str(private), "-pubout", "-out", str(public)],
        check=True,
        capture_output=True,
    )
    return private, public


def run_scan(tmp_path: Path, *, zap_exit: int = 0, **env: str) -> Scan:
    """Run the ZAP baseline step's script with docker and aws stubbed.

    Args:
        tmp_path: A scratch directory.
        zap_exit: The exit code the stubbed zap-baseline.py returns.
        **env: Step environment variables to override.

    Returns:
        The finished scan.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, body in {"docker": DOCKER_STUB, "aws": AWS_STUB}.items():
        script = tools / f"{name}.py"
        script.write_text(body, encoding="utf-8")
        wrapper = tools / name
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    for binary in ("awk", "bash", "cat", "chmod", "cp", "date", "grep", "jq", "mkdir", "mktemp", "openssl", "rm", "sed", "sort", "tr"):
        found = shutil.which(binary)
        assert found, f"{binary} is required to run the scan step"
        (tools / binary).symlink_to(found)

    private, _ = signing_key(tmp_path)
    work = tmp_path / "zap-baseline"
    summary = tmp_path / "summary"
    summary.write_text("", encoding="utf-8")
    docker_log = tmp_path / "docker.log"
    docker_log.write_text("", encoding="utf-8")
    aws_log = tmp_path / "aws.log"
    aws_log.write_text("", encoding="utf-8")
    caller = tmp_path / ".zap-caller"
    caller.mkdir(exist_ok=True)

    declared = zap_job()["env"]
    assert isinstance(declared, dict)
    image = declared_inputs()["zap-image"]["default"]
    environment = {
        "PATH": str(tools),
        "ZAP_ENVIRONMENT": "staging",
        "ZAP_TARGET_URLS": STAGING_URL,
        "ZAP_RULES_FILE": "",
        "ZAP_SPIDER_MINUTES": "1",
        "ZAP_FAIL_ON": "off",
        "ZAP_IMAGE_REF": str(image),
        "GATE_SIGNING_KEY_SSM_PARAMETER": "",
        "GATE_KEY_PAIR_ID": "",
        "GATE_COOKIE_DOMAIN": "",
        "GATE_SESSION_SECONDS": str(declared["GATE_SESSION_SECONDS"]),
        "ROLE_TO_ASSUME": "",
        "TARGET_SHA": SHA,
        "ZAP_WORK_DIR": str(work),
        "GITHUB_STEP_SUMMARY": str(summary),
        "DOCKER_LOG": str(docker_log),
        "AWS_LOG": str(aws_log),
        "SIGNING_KEY_PEM": str(private),
        "ZAP_EXIT": str(zap_exit),
        **env,
    }
    assert set(declared) <= set(environment)
    script = zap_step("Run the ZAP baseline scan")["run"]
    assert isinstance(script, str)
    process = subprocess.run(  # noqa: S603
        [str(tools / "bash"), "-c", script],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    docker = [json.loads(line) for line in docker_log.read_text(encoding="utf-8").splitlines()]
    aws = aws_log.read_text(encoding="utf-8").splitlines()
    return Scan(process=process, docker=docker, aws=aws, summary=summary.read_text(encoding="utf-8"), work=work)


def test_zap_baseline_is_opt_in_with_a_digest_pinned_image() -> None:
    """A caller that passes nothing gets no scan, and the default image is pinned by digest."""
    declared = declared_inputs()
    assert declared["zap-baseline"]["type"] == "boolean"
    assert declared["zap-baseline"]["default"] is False
    for name in ("zap-target-urls", "zap-rules-file"):
        assert declared[name]["default"] == ""
    assert declared["zap-fail-on"]["type"] == "string"
    assert declared["zap-fail-on"]["default"] == "off"
    assert re.fullmatch(r"ghcr\.io/zaproxy/zaproxy:stable@sha256:[0-9a-f]{64}", str(declared["zap-image"]["default"]))


def test_zap_job_runs_only_after_an_owned_staging_suite() -> None:
    """The scan follows the suite, only on staging, only when asked, and only for the owning run."""
    job = zap_job()
    assert job["needs"] == ["gate", "e2e"]
    condition = " ".join(str(job["if"]).split())
    assert condition.startswith("!cancelled()")
    for clause in (
        "inputs.zap-baseline",
        "needs.gate.outputs.run == 'true'",
        "needs.gate.outputs.environment == 'staging'",
        "needs.e2e.outputs.owned == 'true'",
    ):
        assert f"&& {clause}" in condition
    assert "production" not in condition
    outputs = suite_job()["outputs"]
    assert isinstance(outputs, dict)
    assert outputs["owned"] == "${{ steps.deploy-recheck.outputs.yield != 'true' }}"


def test_zap_job_is_least_privilege_and_only_gates_when_asked() -> None:
    """No issues permission, a timeout, nothing waits on it, and only zap-fail-on off swallows its failure."""
    job = zap_job()
    assert job["permissions"] == {"contents": "read", "id-token": "write", "checks": "write"}
    assert job["continue-on-error"] == "${{ inputs.zap-fail-on == 'off' }}"
    env = job["env"]
    assert isinstance(env, dict)
    assert env["ZAP_FAIL_ON"] == "${{ inputs.zap-fail-on }}"
    assert isinstance(job["timeout-minutes"], int)
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    for name, other in jobs.items():
        if name not in ("zap-baseline", "finalize") and isinstance(other, dict):
            needs = other.get("needs", [])
            assert "zap-baseline" not in (needs if isinstance(needs, list) else [needs])
    assert str(jobs["finalize"]["if"]).startswith("always()")


def test_zap_reports_upload_with_short_retention() -> None:
    """The HTML, JSON and Markdown reports upload as an artifact kept for a week, after the credential scan."""
    upload = zap_step("Upload the ZAP reports")
    assert upload["if"] == "always() && steps.tooling.outcome == 'success'"
    assert upload["uses"] == "./.zap-tooling/actions/scanned-upload"
    checkout = zap_step("Check out the scanned upload action")
    assert checkout["with"] == {
        "repository": "WebbPulse/.github",
        "ref": "${{ steps.tooling-ref.outputs.ref }}",
        "path": ".zap-tooling",
        "sparse-checkout": "actions/scanned-upload",
        "persist-credentials": False,
    }
    settings = upload["with"]
    assert isinstance(settings, dict)
    for name in ("AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        assert f"'{name}'" in str(settings["known-secret-env"])
    assert settings["retention-days"] == 7
    for extension in ("html", "json", "md"):
        assert f"report-*.{extension}" in str(settings["path"])


def test_zap_scan_runs_the_passive_baseline_once_per_target(tmp_path: Path) -> None:
    """Each target gets its own zap-baseline.py run that never fails on warnings."""
    second = "https://api.staging.example.com"
    scan = run_scan(tmp_path, ZAP_TARGET_URLS=f" {STAGING_URL} , {second} ")
    assert scan.process.returncode == 0, scan.process.stderr
    assert len(scan.scans) == 2
    for index, (argv, target) in enumerate(zip(scan.scans, (STAGING_URL, second), strict=True), start=1):
        script = argv.index("zap-baseline.py")
        assert argv[script - 1] == declared_inputs()["zap-image"]["default"]
        assert argv[argv.index("-t") + 1] == target
        assert "-I" in argv
        assert argv[argv.index("-J") + 1] == f"report-{index}.json"
        assert not {"zap-full-scan.py", "zap-api-scan.py", "-a"} & set(argv)
        assert "-c" not in argv
        assert all(not value.startswith("ZAP_AUTH") for value in argv)
    assert scan.aws == []
    assert f"### {STAGING_URL}" in scan.summary
    assert "WARN-NEW: 2" in scan.summary


@pytest.mark.parametrize("code", [1, 2])
def test_zap_findings_are_report_only(tmp_path: Path, code: int) -> None:
    """A FAIL or WARN result still passes the step."""
    scan = run_scan(tmp_path, zap_exit=code)
    assert scan.process.returncode == 0, scan.process.stderr
    assert "WARN-NEW: 2" in scan.summary


def test_zap_scan_error_fails_the_step(tmp_path: Path) -> None:
    """ZAP's own failure, exit code 3, is reported rather than read as a clean scan."""
    scan = run_scan(tmp_path, zap_exit=3)
    assert scan.process.returncode == 1
    assert "could not complete the baseline" in scan.process.stdout
    assert "could not complete this scan" in scan.summary


@pytest.mark.parametrize("environment", ["production", "preview", ""])
def test_zap_scan_refuses_anything_but_staging(tmp_path: Path, environment: str) -> None:
    """Outside staging the step stops before pulling or running ZAP."""
    scan = run_scan(tmp_path, ZAP_ENVIRONMENT=environment)
    assert scan.process.returncode == 1
    assert "staging only" in scan.process.stdout
    assert scan.docker == []


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"ZAP_TARGET_URLS": "http://staging.example.com"}, "must be https URLs"),
        ({"ZAP_TARGET_URLS": " , "}, "No ZAP target resolved"),
        ({"ZAP_IMAGE_REF": "ghcr.io/zaproxy/zaproxy:stable"}, "must pin a digest"),
        ({"ZAP_SPIDER_MINUTES": "0"}, "positive whole number"),
        ({"ZAP_RULES_FILE": "zap/missing.tsv"}, "does not exist"),
        ({"ZAP_FAIL_ON": "medium"}, "zap-fail-on must be off or high"),
        ({"ZAP_FAIL_ON": ""}, "zap-fail-on must be off or high"),
    ],
)
def test_zap_scan_rejects_bad_configuration(tmp_path: Path, override: dict[str, str], message: str) -> None:
    """Misconfiguration fails before ZAP runs, naming the problem."""
    scan = run_scan(tmp_path, **override)
    assert scan.process.returncode == 1
    assert message in scan.process.stdout
    assert scan.docker == []


def test_zap_scan_applies_the_callers_rules_file(tmp_path: Path) -> None:
    """The reviewed rules file is copied into the work directory and passed with -c."""
    rules = tmp_path / ".zap-caller" / "zap"
    rules.mkdir(parents=True)
    (rules / "rules.tsv").write_text("10038\tIGNORE\t(Content Security Policy)\n", encoding="utf-8")
    scan = run_scan(tmp_path, ZAP_RULES_FILE="zap/rules.tsv")
    assert scan.process.returncode == 0, scan.process.stderr
    argv = scan.scans[0]
    assert argv[argv.index("-c") + 1] == "rules.tsv"
    assert (scan.work / "rules.tsv").read_text(encoding="utf-8").startswith("10038\tIGNORE")


def test_zap_scan_sends_a_signed_gate_session_to_the_staging_domain_only(tmp_path: Path) -> None:
    """Behind the web gate ZAP carries freshly minted CloudFront cookies, scoped to the gate's domain."""
    scan = run_scan(
        tmp_path,
        GATE_SIGNING_KEY_SSM_PARAMETER="/example/access-gate/signing-private-key",
        GATE_KEY_PAIR_ID="KEXAMPLE",
        GATE_COOKIE_DOMAIN="staging.example.com",
    )
    assert scan.process.returncode == 0, scan.process.stderr
    assert scan.aws == [
        "ssm get-parameter --name /example/access-gate/signing-private-key --with-decryption "
        "--query Parameter.Value --output text"
    ]
    argv = scan.scans[0]
    assert argv[argv.index("ZAP_AUTH_HEADER=Cookie") - 1] == "-e"
    assert "ZAP_AUTH_HEADER_VALUE" in argv
    assert "ZAP_AUTH_HEADER_SITE=staging.example.com" in argv
    assert not any("CloudFront-" in value for value in argv)

    header = scan.docker[-1]["auth"]
    assert isinstance(header, str)
    cookies = dict(part.split("=", 1) for part in header.split("; "))
    assert cookies["CloudFront-Key-Pair-Id"] == "KEXAMPLE"
    assert f"::add-mask::{cookies['CloudFront-Signature']}" in scan.process.stdout

    def unsafe(value: str) -> bytes:
        return base64.b64decode(value.replace("-", "+").replace("_", "=").replace("~", "/"))

    policy = unsafe(cookies["CloudFront-Policy"])
    match = re.fullmatch(
        rb'\{"Statement":\[\{"Resource":"https://\*staging\.example\.com/\*",'
        rb'"Condition":\{"DateLessThan":\{"AWS:EpochTime":(\d+)\}\}\}\]\}',
        policy,
    )
    assert match is not None
    public = tmp_path / "gate.pub"
    (tmp_path / "policy").write_bytes(policy)
    (tmp_path / "signature").write_bytes(unsafe(cookies["CloudFront-Signature"]))
    openssl = shutil.which("openssl")
    assert openssl is not None
    verified = subprocess.run(  # noqa: S603
        [openssl, "dgst", "-sha1", "-verify", str(public), "-signature", str(tmp_path / "signature"), str(tmp_path / "policy")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert (tmp_path / "gate.pem").read_text(encoding="utf-8") not in scan.process.stdout + scan.process.stderr


def zap_report(*alerts: tuple[str, str]) -> str:
    """Build a ZAP traditional JSON report holding the given alerts.

    Args:
        *alerts: Pairs of plugin id and risk code, as strings the way ZAP writes them.

    Returns:
        The report as JSON text.
    """
    return json.dumps(
        {
            "site": [
                {
                    "@name": STAGING_URL,
                    "alerts": [
                        {"pluginid": plugin, "alert": f"Alert {plugin}", "riskcode": risk, "riskdesc": "x"}
                        for plugin, risk in alerts
                    ],
                }
            ]
        }
    )


def write_rules(tmp_path: Path, body: str) -> str:
    """Write a caller rules file and return its path relative to the caller checkout.

    Args:
        tmp_path: The scratch directory run_scan uses.
        body: The rules file's text.

    Returns:
        The value for ZAP_RULES_FILE.
    """
    rules = tmp_path / ".zap-caller" / "zap"
    rules.mkdir(parents=True)
    (rules / "rules.tsv").write_text(body, encoding="utf-8")
    return "zap/rules.tsv"


def test_zap_fail_on_off_never_fails_on_high_alerts(tmp_path: Path) -> None:
    """With the default off, a High alert is still report only."""
    scan = run_scan(tmp_path, zap_exit=1, ZAP_JSON=zap_report(("40012", "3")))
    assert scan.process.returncode == 0, scan.process.stderr
    assert "report only" in scan.summary
    assert "### Gate" not in scan.summary


def test_zap_fail_on_high_fails_on_a_new_high_alert(tmp_path: Path) -> None:
    """A High alert whose rule the rules file does not accept fails the step and is named."""
    rules = write_rules(tmp_path, "10038\tIGNORE\t(Content Security Policy)\n")
    report = zap_report(("40012", "3"), ("10038", "3"), ("10020", "2"))
    scan = run_scan(tmp_path, zap_exit=2, ZAP_FAIL_ON="high", ZAP_RULES_FILE=rules, ZAP_JSON=report)
    assert scan.process.returncode == 1
    assert f"New High risk ZAP alert on {STAGING_URL}: 40012 Alert 40012." in scan.process.stdout
    assert "10038" not in scan.process.stdout
    assert "10020" not in scan.process.stdout
    assert f"- {STAGING_URL}: 40012 Alert 40012" in scan.summary


def test_zap_fail_on_high_passes_when_every_high_alert_is_accepted(tmp_path: Path) -> None:
    """IGNORE and WARN both accept a rule, comments are skipped, and lower risks never block."""
    rules = write_rules(
        tmp_path,
        "# 40012\tIGNORE\t(commented out)\n10038\tIGNORE\t(CSP)\n40012\tWARN\t(XSS reviewed)\n",
    )
    report = zap_report(("40012", "3"), ("10038", "3"), ("10020", "2"), ("10021", "1"))
    scan = run_scan(tmp_path, zap_exit=2, ZAP_FAIL_ON="high", ZAP_RULES_FILE=rules, ZAP_JSON=report)
    assert scan.process.returncode == 0, scan.process.stdout + scan.process.stderr
    assert "No High risk alert outside the rules file." in scan.summary


def test_zap_fail_on_high_does_not_accept_a_fail_rule(tmp_path: Path) -> None:
    """A rule the file marks FAIL is not an accepted finding."""
    rules = write_rules(tmp_path, "40012\tFAIL\t(XSS)\n")
    scan = run_scan(tmp_path, zap_exit=1, ZAP_FAIL_ON="high", ZAP_RULES_FILE=rules, ZAP_JSON=zap_report(("40012", "3")))
    assert scan.process.returncode == 1
    assert "40012 Alert 40012" in scan.process.stdout


def test_zap_fail_on_high_without_a_rules_file_blocks_every_high_alert(tmp_path: Path) -> None:
    """With no rules file nothing is accepted."""
    scan = run_scan(tmp_path, ZAP_FAIL_ON="high", ZAP_JSON=zap_report(("10038", "3")))
    assert scan.process.returncode == 1
    assert "10038 Alert 10038" in scan.process.stdout


def test_zap_fail_on_high_fails_closed_without_a_json_report(tmp_path: Path) -> None:
    """A finished scan that left no JSON report cannot clear the gate."""
    scan = run_scan(tmp_path, ZAP_FAIL_ON="high")
    assert scan.process.returncode == 1
    assert "wrote no JSON report" in scan.process.stdout


def test_zap_fail_on_high_holds_the_e2e_check_for_the_zap_job() -> None:
    """A gating run publishes a passing check in progress, and the ZAP job completes it."""
    publish = suite_step("Publish the check run")
    assert publish["id"] == "publish"
    env = publish["env"]
    assert isinstance(env, dict)
    assert env["ZAP_HOLDS_CHECK"] == (
        "${{ inputs.zap-baseline && inputs.zap-fail-on != 'off' && needs.gate.outputs.environment == 'staging' }}"
    )
    script = str(publish["with"]["script"])
    assert 'conclusion === "success" && process.env.ZAP_HOLDS_CHECK === "true"' in script
    assert '{ status: "in_progress" }' in script
    assert 'core.setOutput("held-check-run-id"' in script
    outputs = suite_job()["outputs"]
    assert isinstance(outputs, dict)
    assert outputs["zap-check-run-id"] == "${{ steps.publish.outputs.held-check-run-id }}"

    complete = zap_step("Complete the e2e check run")
    assert complete["if"] == "always() && needs.e2e.outputs.zap-check-run-id != ''"
    complete_env = complete["env"]
    assert isinstance(complete_env, dict)
    assert complete_env["CHECK_RUN_ID"] == "${{ needs.e2e.outputs.zap-check-run-id }}"
    assert complete_env["SCAN_OUTCOME"] == "${{ steps.scan.outcome }}"
    body = str(complete["with"]["script"])
    assert 'scanOutcome === "success" ? "success" : "failure"' in body
    assert "checks.update" in body
    steps = zap_job()["steps"]
    assert isinstance(steps, list)
    assert steps[-1] == complete


NEWER_SHA = "d" * 40
COMMITTED = "2026-12-11T07:22:00Z"
TARGET_COMMIT = f"repos/WebbPulse/Example/commits/{SHA}"
DEPLOYS_SINCE = f"repos/WebbPulse/Example/actions/runs?branch=staging&created=%3E%3D{COMMITTED}"


def supersede_step() -> dict[str, object]:
    """Return the step that detects a newer deploy that replaced the environment.

    Returns:
        The step whose id is supersede.
    """
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    return next(step for step in steps if isinstance(step, dict) and step.get("id") == "supersede")


def deploy_run(name: str, head_sha: str, *, run_id: int, status: str = "completed", conclusion: str | None = "success") -> dict[str, object]:
    """Build one workflow run as the runs list returns it.

    Args:
        name: The workflow name.
        head_sha: The commit the run deployed.
        run_id: The run id.
        status: The run status.
        conclusion: The run conclusion, None while it runs.

    Returns:
        The run mapping.
    """
    return {
        "id": run_id,
        "name": name,
        "head_sha": head_sha,
        "status": status,
        "conclusion": conclusion,
        "created_at": f"2026-12-11T07:2{run_id % 10}:00Z",
    }


def run_supersede(tmp_path: Path, fixture: dict[str, list[object]], **env: str) -> Gate:
    """Run the supersede step's script with a stubbed gh.

    Args:
        tmp_path: A scratch directory.
        fixture: API path prefixes mapped to the responses served in turn; the last repeats.
        **env: Step environment variables to override.

    Returns:
        The finished step, with the outputs it wrote.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    script_path = tools / "gh.py"
    script_path.write_text(GH_STUB, encoding="utf-8")
    wrapper = tools / "gh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script_path}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    for binary in ("jq", "bash", "grep", "sed", "tr"):
        found = shutil.which(binary)
        assert found, f"{binary} is required to run the step"
        (tools / binary).symlink_to(found)
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"calls": [], "served": {}}), encoding="utf-8")
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    declared = supersede_step()["env"]
    assert isinstance(declared, dict)
    base = {name: str(value) for name, value in declared.items() if "${{" not in str(value)}
    environment = {
        **base,
        "PATH": str(tools),
        "GH_TOKEN": "token",
        "REPOSITORY": "WebbPulse/Example",
        "DEPLOY_WORKFLOWS": NAMES,
        "BRANCH": "staging",
        "TARGET_SHA": SHA,
        "STAGING_TURNS": "false",
        "WORKSPACES": "",
        "E2E_ENVIRONMENT": "staging",
        "GITHUB_OUTPUT": str(output),
        "GH_FIXTURE": str(fixture_path),
        "GH_STATE": str(state_path),
        **env,
    }
    assert set(declared) <= set(environment)
    script = supersede_step()["run"]
    assert isinstance(script, str)
    process = subprocess.run(  # noqa: S603
        [str(tools / "bash"), "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if "=" in line)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    return Gate(process=process, outputs=outputs, calls=list(state["calls"]))


def committed() -> dict[str, object]:
    """Return the target commit as the commits API answers it.

    Returns:
        The commit mapping with its committer date.
    """
    return {"sha": SHA, "commit": {"committer": {"date": COMMITTED}}}


def test_a_newer_commits_deploy_supersedes_the_run(tmp_path: Path) -> None:
    """A deploy of a descendant on the branch marks the run superseded by that commit."""
    newer = f"repos/WebbPulse/Example/compare/{SHA}...{NEWER_SHA}"
    step = run_supersede(
        tmp_path,
        {
            TARGET_COMMIT: [committed()],
            DEPLOYS_SINCE: [{"workflow_runs": [deploy_run("Frontend Deploy", NEWER_SHA, run_id=72), deploy_run("Deploy Backend", SHA, run_id=71)]}],
            newer: [{"status": "ahead"}],
        },
    )
    assert step.process.returncode == 0, step.log
    assert step.outputs == {"by": NEWER_SHA, "deploy": "Frontend Deploy run 72"}
    assert step.calls == [TARGET_COMMIT, f"{DEPLOYS_SINCE}&per_page=100", newer]
    assert "publishes a cancelled check" in step.log


def test_a_newer_deploy_still_running_supersedes_the_run(tmp_path: Path) -> None:
    """A descendant's deploy that has started but not finished already moved the environment."""
    newer = f"repos/WebbPulse/Example/compare/{SHA}...{NEWER_SHA}"
    step = run_supersede(
        tmp_path,
        {
            TARGET_COMMIT: [committed()],
            DEPLOYS_SINCE: [{"workflow_runs": [deploy_run("Deploy Backend", NEWER_SHA, run_id=73, status="in_progress", conclusion=None)]}],
            newer: [{"status": "ahead"}],
        },
    )
    assert step.outputs["by"] == NEWER_SHA


AHEAD_OF_TARGET = f"repos/WebbPulse/Example/compare/{SHA}...staging"


def branch_ahead(*shas: str) -> dict[str, object]:
    """Compare the target commit with the branch head as the compare API answers it.

    Args:
        *shas: The commits on the branch after the target, oldest first.

    Returns:
        The comparison mapping.
    """
    return {"status": "ahead" if shas else "identical", "total_commits": len(shas), "commits": [{"sha": sha} for sha in shas]}


def plane_runs(status: str, conclusion: str | None, title: str, *, app: str = "webbpulse-terraform") -> dict[str, object]:
    """List one workspace check run as the checks API answers it.

    Args:
        status: The check status.
        conclusion: The check conclusion, None while it runs.
        title: The output title the control plane wrote.
        app: The slug of the App that published it.

    Returns:
        The listing mapping.
    """
    return {"total_count": 1, "check_runs": [{"app": {"slug": app}, "status": status, "conclusion": conclusion, "output": {"title": title}}]}


STARTED = [{"name": "Set up job"}]
HELD_TURN = {"name": "turn / Check 1 / Wait for the staging suite", "conclusion": None, "steps": STARTED}
PASSED_TURN = {"name": "turn / Check now / Wait for the staging suite", "conclusion": "success", "steps": STARTED}


@pytest.mark.parametrize(
    ("answer", "status", "conclusion", "replaced"),
    [
        ({"total_count": 1, "jobs": [HELD_TURN]}, "in_progress", None, False),
        ({"total_count": 0, "jobs": []}, "in_progress", None, False),
        ({"total_count": 2, "jobs": [PASSED_TURN, {"name": "API / Deploy to staging", "conclusion": "cancelled", "steps": []}]}, "completed", "cancelled", False),
        ({"total_count": 2, "jobs": [PASSED_TURN, {"name": "zip", "conclusion": "skipped", "steps": STARTED}]}, "in_progress", None, False),
        ({"total_count": 2, "jobs": [PASSED_TURN, {"name": "API / Deploy to staging", "conclusion": None, "steps": STARTED}]}, "in_progress", None, True),
        ({"total_count": 2, "jobs": [PASSED_TURN, {"name": "publish-scheduled-jobs", "conclusion": None, "steps": STARTED}]}, "in_progress", None, True),
        ({"total_count": 1, "jobs": [{"name": "Wait for the staging suite", "conclusion": None, "steps": STARTED}]}, "in_progress", None, True),
        ({"total_count": 101, "jobs": [HELD_TURN]}, "in_progress", None, True),
        ({"total_count": 1, "jobs": [HELD_TURN]}, "completed", "success", True),
        (None, "in_progress", None, True),
    ],
)
def test_a_newer_deploy_supersedes_once_any_job_past_its_turn_starts(
    tmp_path: Path,
    answer: dict[str, object] | None,
    status: str,
    conclusion: str | None,
    replaced: bool,  # noqa: FBT001
) -> None:
    """Only the turn is known to leave the environment alone; anything else, or a read that fails, counts as a change."""
    fixture: dict[str, list[object]] = {
        TARGET_COMMIT: [committed()],
        DEPLOYS_SINCE: [{"workflow_runs": [deploy_run("Deploy Backend", NEWER_SHA, run_id=73, status=status, conclusion=conclusion)]}],
        f"repos/WebbPulse/Example/compare/{SHA}...{NEWER_SHA}": [{"status": "ahead"}],
    }
    fixture[AHEAD_OF_TARGET] = [branch_ahead(NEWER_SHA)]
    if answer is not None:
        fixture["repos/WebbPulse/Example/actions/runs/73/jobs?filter=all"] = [answer]
    step = run_supersede(tmp_path, fixture, STAGING_TURNS="true")
    assert step.process.returncode == 0, step.log
    assert step.outputs.get("by") == (NEWER_SHA if replaced else None), step.log


def test_a_held_deploy_does_not_hide_a_landed_one_of_the_same_commit(tmp_path: Path) -> None:
    """Each run of a newer commit is judged on its own."""
    held = deploy_run("Deploy Backend", NEWER_SHA, run_id=73, status="in_progress", conclusion=None)
    step = run_supersede(
        tmp_path,
        {
            TARGET_COMMIT: [committed()],
            DEPLOYS_SINCE: [{"workflow_runs": [held, deploy_run("Frontend Deploy", NEWER_SHA, run_id=74)]}],
            AHEAD_OF_TARGET: [branch_ahead(NEWER_SHA)],
            "repos/WebbPulse/Example/actions/runs/73/jobs?filter=all": [{"total_count": 1, "jobs": [HELD_TURN]}],
        },
        STAGING_TURNS="true",
    )
    assert step.outputs == {"by": NEWER_SHA, "deploy": "Frontend Deploy run 74"}


def test_a_pull_request_run_from_a_branch_named_staging_is_not_a_deploy(tmp_path: Path) -> None:
    """A fork's staging branch shares the name, never the environment."""
    fork = {**deploy_run("Deploy Backend", NEWER_SHA, run_id=73), "event": "pull_request"}
    fixture: dict[str, list[object]] = {TARGET_COMMIT: [committed()], DEPLOYS_SINCE: [{"workflow_runs": [fork]}], AHEAD_OF_TARGET: [branch_ahead()]}
    step = run_supersede(tmp_path, fixture, STAGING_TURNS="true")
    assert "by" not in step.outputs


@pytest.mark.parametrize("status", ["waiting", "queued", "pending", "requested", "in_progress"])
@pytest.mark.parametrize(
    ("earlier", "replaced"),
    [({"name": "API / Deploy to staging", "conclusion": "failure", "steps": STARTED}, True), (PASSED_TURN, False)],
    ids=["earlier-attempt-deployed", "only-turns"],
)
def test_a_held_rerun_supersedes_when_an_earlier_attempt_changed_staging(
    tmp_path: Path,
    status: str,
    earlier: dict[str, object],
    replaced: bool,  # noqa: FBT001
) -> None:
    """A re-run waits at its turn again, but what its first attempt deployed is still there."""
    rerun = {**deploy_run("Deploy Backend", NEWER_SHA, run_id=73, status=status, conclusion=None), "run_attempt": 2}
    step = run_supersede(
        tmp_path,
        {
            TARGET_COMMIT: [committed()],
            DEPLOYS_SINCE: [{"workflow_runs": [rerun]}],
            AHEAD_OF_TARGET: [branch_ahead(NEWER_SHA)],
            "repos/WebbPulse/Example/actions/runs/73/jobs?filter=all": [{"total_count": 2, "jobs": [HELD_TURN, earlier]}],
        },
        STAGING_TURNS="true",
    )
    assert step.process.returncode == 0, step.log
    assert step.outputs.get("by") == (NEWER_SHA if replaced else None), step.log


@pytest.mark.parametrize(
    ("answer", "replaced"),
    [
        (plane_runs("completed", "success", "Applied"), True),
        (plane_runs("completed", "failure", "Run errored"), True),
        (plane_runs("completed", "cancelled", "Run cancelled"), True),
        (plane_runs("in_progress", None, "Applying"), True),
        (plane_runs("in_progress", None, "Planning"), True),
        (None, True),
        (plane_runs("queued", None, "Run queued"), False),
        (plane_runs("completed", "success", "Planned and finished"), False),
        (plane_runs("completed", "neutral", "Run discarded"), False),
        (plane_runs("completed", "cancelled", "Superseded by a newer commit"), False),
        (plane_runs("completed", "success", "Applied", app="another-app"), False),
        ({"total_count": 0, "check_runs": []}, False),
    ],
)
def test_a_newer_commits_terraform_run_supersedes_while_its_deploy_is_held(
    tmp_path: Path,
    answer: dict[str, object] | None,
    replaced: bool,  # noqa: FBT001
) -> None:
    """The plane applies on merge, so a held deploy's infrastructure is already under the suite."""
    held = deploy_run("Deploy Backend", NEWER_SHA, run_id=73, status="waiting", conclusion=None)
    fixture: dict[str, list[object]] = {
        TARGET_COMMIT: [committed()],
        DEPLOYS_SINCE: [{"workflow_runs": [held]}],
        AHEAD_OF_TARGET: [branch_ahead(OTHER_SHA, NEWER_SHA)],
        "repos/WebbPulse/Example/actions/runs/73/jobs?filter=all": [{"total_count": 1, "jobs": [HELD_TURN]}],
        f"repos/WebbPulse/Example/commits/{OTHER_SHA}/check-runs": [{"total_count": 0, "check_runs": []}],
    }
    if answer is not None:
        fixture[f"repos/WebbPulse/Example/commits/{NEWER_SHA}/check-runs?check_name=webbpulse-terraform%2FExample-staging&"] = [answer]
    step = run_supersede(tmp_path, fixture, STAGING_TURNS="true", WORKSPACES="Example-staging")
    assert step.process.returncode == 0, step.log
    assert step.outputs.get("by") == (NEWER_SHA if replaced else None), step.log


@pytest.mark.parametrize("workspaces", ["", "none", " , "])
def test_without_a_named_workspace_no_terraform_run_is_read(tmp_path: Path, workspaces: str) -> None:
    """A repository that declares no workspace has no apply to look for."""
    fixture: dict[str, list[object]] = {
        TARGET_COMMIT: [committed()],
        DEPLOYS_SINCE: [{"workflow_runs": []}],
        AHEAD_OF_TARGET: [branch_ahead(NEWER_SHA)],
    }
    step = run_supersede(tmp_path, fixture, STAGING_TURNS="true", WORKSPACES=workspaces)
    assert step.outputs == {}, step.log
    assert not any("/check-runs" in call for call in step.calls)


@pytest.mark.parametrize("answer", [None, {"status": "ahead", "total_commits": 300, "commits": [{"sha": NEWER_SHA}]}])
def test_an_unknown_set_of_newer_commits_never_keeps_a_pass(tmp_path: Path, answer: dict[str, object] | None) -> None:
    """With turns on, a comparison that failed or was cut short may hide an apply."""
    fixture: dict[str, list[object]] = {TARGET_COMMIT: [committed()], DEPLOYS_SINCE: [{"workflow_runs": []}]}
    if answer is not None:
        fixture[AHEAD_OF_TARGET] = [answer]
    step = run_supersede(tmp_path, fixture, STAGING_TURNS="true", WORKSPACES="Example-staging")
    assert step.process.returncode == 0, step.log
    assert step.outputs["by"] == "unknown"


@pytest.mark.parametrize(
    ("status", "conclusion", "event"),
    [("in_progress", None, "push"), ("completed", "cancelled", "push"), ("completed", "failure", "push"), ("completed", "success", "pull_request")],
)
def test_with_turns_off_any_started_deploy_supersedes_without_reading_jobs(
    tmp_path: Path, status: str, conclusion: str | None, event: str
) -> None:
    """A caller that never opted in keeps the rule it had: a started deploy of a newer commit replaces the environment."""
    newer = {**deploy_run("Deploy Backend", NEWER_SHA, run_id=73, status=status, conclusion=conclusion), "event": event}
    compared = f"repos/WebbPulse/Example/compare/{SHA}...{NEWER_SHA}"
    step = run_supersede(tmp_path, {TARGET_COMMIT: [committed()], DEPLOYS_SINCE: [{"workflow_runs": [newer]}], compared: [{"status": "ahead"}]})
    assert step.outputs == {"by": NEWER_SHA, "deploy": "Deploy Backend run 73"}
    assert step.calls == [TARGET_COMMIT, f"{DEPLOYS_SINCE}&per_page=100", compared]


def test_staging_turns_is_off_by_default_and_reaches_every_step_that_reads_it() -> None:
    """No caller of the shared workflow changes behaviour without setting the input."""
    steps = [decide_step(), suite_step("Check the backend serves the verified commit"), supersede_step()]
    for step in steps:
        declared = step["env"]
        assert isinstance(declared, dict)
        assert declared["STAGING_TURNS"] == "${{ inputs.staging-turns }}"
    text = (ROOT / ".github/workflows/e2e.yml").read_text(encoding="utf-8")
    assert text.count("${{ inputs.staging-turns }}") == len(steps)
    block = text[text.index("      staging-turns:\n") :]
    assert "default: false" in block[: block.index("      production-branch:\n")]


@pytest.mark.parametrize("relation", ["behind", "diverged", "identical"])
def test_a_deploy_of_an_older_or_unrelated_commit_never_supersedes(tmp_path: Path, relation: str) -> None:
    """The branch head keeps its real result when an older commit's deploy re-runs."""
    older = f"repos/WebbPulse/Example/compare/{SHA}...{OTHER_SHA}"
    step = run_supersede(
        tmp_path,
        {
            TARGET_COMMIT: [committed()],
            DEPLOYS_SINCE: [{"workflow_runs": [deploy_run("Deploy Backend", OTHER_SHA, run_id=74)]}],
            older: [{"status": relation}],
        },
    )
    assert step.process.returncode == 0, step.log
    assert step.outputs == {}
    assert step.calls[-1] == older
    assert f"still holds {SHA}" in step.log


def test_queued_skipped_unlisted_and_own_runs_are_not_compared(tmp_path: Path) -> None:
    """Only a started deploy of a listed workflow for another commit can supersede the run."""
    step = run_supersede(
        tmp_path,
        {
            TARGET_COMMIT: [committed()],
            DEPLOYS_SINCE: [
                {
                    "workflow_runs": [
                        deploy_run("Deploy Backend", NEWER_SHA, run_id=75, status="queued", conclusion=None),
                        deploy_run("Frontend Deploy", NEWER_SHA, run_id=76, conclusion="skipped"),
                        deploy_run("E2E", NEWER_SHA, run_id=77),
                        deploy_run("Deploy Backend", SHA, run_id=78),
                    ]
                }
            ],
        },
    )
    assert step.process.returncode == 0, step.log
    assert step.outputs == {}
    assert step.calls == [TARGET_COMMIT, f"{DEPLOYS_SINCE}&per_page=100"]


def test_each_newer_commit_is_compared_once(tmp_path: Path) -> None:
    """Two deploys of one commit cost a single compare."""
    newer = f"repos/WebbPulse/Example/compare/{SHA}...{NEWER_SHA}"
    step = run_supersede(
        tmp_path,
        {
            TARGET_COMMIT: [committed()],
            DEPLOYS_SINCE: [{"workflow_runs": [deploy_run("Deploy Backend", NEWER_SHA, run_id=81), deploy_run("Frontend Deploy", NEWER_SHA, run_id=82)]}],
            newer: [{"status": "behind"}],
        },
    )
    assert step.calls.count(newer) == 1
    assert step.outputs == {}


@pytest.mark.parametrize("missing", [TARGET_COMMIT, DEPLOYS_SINCE])
def test_an_api_error_keeps_the_suite_result(tmp_path: Path, missing: str) -> None:
    """When GitHub refuses a lookup the step warns, writes no output and never fails the job."""
    fixture: dict[str, list[object]] = {
        TARGET_COMMIT: [committed()],
        DEPLOYS_SINCE: [{"workflow_runs": [deploy_run("Deploy Backend", NEWER_SHA, run_id=83)]}],
    }
    del fixture[missing]
    step = run_supersede(tmp_path, fixture)
    assert step.process.returncode == 0, step.log
    assert step.outputs == {}
    assert "::warning::" in step.log
    assert "keeps the suite's result" in step.log


def test_a_malformed_target_sha_never_reaches_the_api(tmp_path: Path) -> None:
    """Only a full commit sha is interpolated into an API path."""
    step = run_supersede(tmp_path, {}, TARGET_SHA="staging/../x")
    assert step.process.returncode == 0, step.log
    assert step.calls == []
    assert step.outputs == {}


def test_supersede_step_is_advisory_and_runs_right_before_publishing() -> None:
    """The step can never turn a green suite red, and the publish step reads its outputs."""
    step = supersede_step()
    assert step["continue-on-error"] is True
    assert step["if"] == "always() && steps.deploy-recheck.outputs.yield != 'true' && inputs.deploy-workflows != ''"
    env = step["env"]
    assert isinstance(env, dict)
    assert env["BRANCH"] == "${{ github.event.workflow_run.head_branch || github.ref_name }}"
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    index = steps.index(step)
    publish = steps[index + 1]
    assert isinstance(publish, dict)
    assert publish["id"] == "publish"
    publish_env = publish["env"]
    assert isinstance(publish_env, dict)
    assert publish_env["SUPERSEDED_BY"] == "${{ steps.supersede.outputs.by }}"
    assert publish_env["SUPERSEDING_DEPLOY"] == "${{ steps.supersede.outputs.deploy }}"
    outputs = suite_job()["outputs"]
    assert isinstance(outputs, dict)
    assert outputs["superseded"] == "${{ steps.supersede.outputs.by != '' }}"
    condition = " ".join(str(zap_job()["if"]).split())
    assert "&& needs.e2e.outputs.superseded != 'true'" in condition


CHECKS_HARNESS = """\
const fs = require("fs");
const fixture = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const created = [];
const updated = [];
const outputs = {};
const warnings = [];
const fail = (what) => { throw new Error(`${what} failed`); };
const github = {
  rest: {
    checks: {
      create: async (request) => { created.push(request); return { data: { id: 7 } }; },
      update: async (request) => { updated.push(request); return { data: { id: request.check_run_id } }; },
      get: async () => ({ data: fixture.existing }),
      listForRef: async ({ ref }) => {
        if (fixture.failChecks) { fail("listForRef"); }
        return { data: { check_runs: (fixture.checkRuns || {})[ref] || [] } };
      },
    },
    repos: {
      listCommits: async () => {
        if (fixture.failCommits) { fail("listCommits"); }
        return { data: (fixture.commits || []).map((sha) => ({ sha })) };
      },
    },
  },
};
const core = {
  setOutput: (key, value) => { outputs[key] = value; },
  warning: (message) => { warnings.push(message); },
  notice: () => undefined,
  info: () => undefined,
  summary: { addRaw: () => ({ write: () => undefined }) },
};
const context = { repo: { owner: "WebbPulse", repo: "Example" } };
const body = fs.readFileSync(process.argv[2], "utf8");
const run = new Function("require", "github", "core", "context", `return (async () => {\\n${body}\\n})();`);
run(require, github, core, context).then(() => {
  process.stdout.write(JSON.stringify({ created, updated, outputs, warnings }));
});
"""


def run_checks_script(
    tmp_path: Path, script: str, env: dict[str, str], fixture: dict[str, object] | None = None
) -> dict[str, list[dict[str, object]] | dict[str, str]]:
    """Run a github-script body under node against a stubbed Checks and Commits API.

    Args:
        tmp_path: A scratch directory.
        script: The github-script body.
        env: Step environment variables.
        fixture: What the stubbed API serves: ``commits``, ``checkRuns`` by sha, ``existing``,
            and ``failCommits`` or ``failChecks`` to make a call throw.

    Returns:
        The created and updated check requests, the step outputs and the warnings.
    """
    node = shutil.which("node")
    assert node, "node is required to run the github-script steps"
    script_path = tmp_path / "script.js"
    script_path.write_text(script, encoding="utf-8")
    harness = tmp_path / "harness.js"
    harness.write_text(CHECKS_HARNESS, encoding="utf-8")
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(json.dumps(fixture or {}), encoding="utf-8")
    environment = {
        "PATH": str(Path(node).parent),
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "WebbPulse/Example",
        "GITHUB_RUN_ID": "1",
        **env,
    }
    process = subprocess.run(  # noqa: S603
        [node, str(harness), str(script_path), str(fixture_path)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert process.returncode == 0, process.stderr
    result = json.loads(process.stdout)
    assert isinstance(result, dict)
    return result


def publish_result(tmp_path: Path, **env: str) -> dict[str, list[dict[str, object]] | dict[str, str]]:
    """Run the publish step's script with the default suite environment.

    Args:
        tmp_path: A scratch directory.
        **env: Step environment variables that override the defaults.

    Returns:
        Everything the script sent to the stubbed API.
    """
    environment = {
        "JUNIT_PATH": str(tmp_path / "missing.xml"),
        "CHECK_NAME": "e2e (staging)",
        "TARGET_SHA": SHA,
        "MODE": "full",
        "SUITE_OUTCOME": "failure",
        "TERRAFORM_OUTCOME": "",
        "JOB_STATUS": "failure",
        "ZAP_HOLDS_CHECK": "false",
        "SUPERSEDED_BY": "",
        "SUPERSEDING_DEPLOY": "",
        "YIELDED_TO": "",
        "YIELDED_RUN": "",
        "CHECK_RUN_ID": "",
        **env,
    }
    return run_checks_script(tmp_path, str(suite_step("Publish the check run")["with"]["script"]), environment)


def publish_check(tmp_path: Path, **env: str) -> dict[str, object]:
    """Run the publish step's script with no check opened by the gate.

    Args:
        tmp_path: A scratch directory.
        **env: Step environment variables.

    Returns:
        The single check run the script created.
    """
    result = publish_result(tmp_path, **env)
    created = result["created"]
    assert isinstance(created, list)
    assert result["updated"] == []
    assert len(created) == 1
    check = created[0]
    assert isinstance(check, dict)
    return check


def test_a_superseded_run_whose_suite_passed_publishes_cancelled(tmp_path: Path) -> None:
    """PLAT-1129: a required check accepts neutral, so a pass on a replaced environment is cancelled."""
    job_status = "success"
    check = publish_check(
        tmp_path,
        JOB_STATUS=job_status,
        SUITE_OUTCOME=job_status,
        ZAP_HOLDS_CHECK="true",
        SUPERSEDED_BY=NEWER_SHA,
        SUPERSEDING_DEPLOY="Frontend Deploy run 72",
    )
    assert check["status"] == "completed"
    assert check["conclusion"] == "cancelled"
    assert check["head_sha"] == SHA
    output = check["output"]
    assert isinstance(output, dict)
    assert output["title"] == f"e2e (staging): superseded by {NEWER_SHA[:7]} (full)"
    assert f"Frontend Deploy run 72 deployed {NEWER_SHA}" in output["summary"]
    assert f"suite's own result ({job_status})" in output["summary"]


@pytest.mark.parametrize("job_status", ["success", "failure", "cancelled", "skipped", ""])
@pytest.mark.parametrize("suite_outcome", ["success", "failure", "cancelled", "skipped", ""])
@pytest.mark.parametrize("superseded_by", ["", NEWER_SHA])
@pytest.mark.parametrize("yielded_to", ["", NEWER_SHA])
def test_only_a_suite_that_passed_on_its_own_commit_satisfies_a_required_check(
    tmp_path: Path, job_status: str, suite_outcome: str, superseded_by: str, yielded_to: str
) -> None:
    """GitHub accepts success, neutral and skipped, so nothing but a real pass may publish one of them."""
    check = publish_check(
        tmp_path,
        JOB_STATUS=job_status,
        SUITE_OUTCOME=suite_outcome,
        SUPERSEDED_BY=superseded_by,
        YIELDED_TO=yielded_to,
    )
    real_pass = job_status == "success" and not superseded_by and not yielded_to
    assert (check["conclusion"] in {"success", "neutral", "skipped"}) is real_pass


def test_a_superseded_run_whose_suite_failed_publishes_failure(tmp_path: Path) -> None:
    """PLAT-868: a suite that ran and failed is a failure even when a newer deploy replaced the commit."""
    check = publish_check(
        tmp_path,
        JOB_STATUS="failure",
        SUITE_OUTCOME="failure",
        SUPERSEDED_BY=NEWER_SHA,
        SUPERSEDING_DEPLOY="Frontend Deploy run 72",
    )
    assert check["status"] == "completed"
    assert check["conclusion"] == "failure"
    output = check["output"]
    assert isinstance(output, dict)
    assert output["title"] == f"e2e (staging): superseded by {NEWER_SHA[:7]} (full)"
    assert "The suite did not pass (failure), so the check reports failure" in output["summary"]


def test_a_superseded_run_that_never_finished_its_suite_publishes_failure(tmp_path: Path) -> None:
    """An unfinished suite never counts as passing, so a setup failure on a replaced environment is a failure."""
    check = publish_check(tmp_path, JOB_STATUS="failure", SUITE_OUTCOME="skipped", SUPERSEDED_BY=NEWER_SHA)
    assert check["conclusion"] == "failure"


def test_a_cancelled_superseded_run_stays_cancelled(tmp_path: Path) -> None:
    """Cancellation is already a non-failure, so it is reported as it happened."""
    check = publish_check(tmp_path, JOB_STATUS="cancelled", SUPERSEDED_BY=NEWER_SHA)
    assert check["conclusion"] == "cancelled"


@pytest.mark.parametrize(("job_status", "conclusion"), [("failure", "failure"), ("success", "success")])
def test_a_run_nothing_superseded_publishes_its_real_result(tmp_path: Path, job_status: str, conclusion: str) -> None:
    """The newest commit's run reports exactly what its suite found."""
    check = publish_check(tmp_path, JOB_STATUS=job_status, SUITE_OUTCOME=job_status)
    assert check["conclusion"] == conclusion
    output = check["output"]
    assert isinstance(output, dict)
    assert output["title"] == f"e2e (staging): {conclusion} (full)"
    assert "Superseded" not in output["summary"]


def test_browser_artifacts_upload_on_green_runs_the_suite_owned() -> None:
    """Green runs publish browser artifacts, such as performance traces, unless the run yielded."""
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    uploads = [
        step
        for job in jobs.values()
        if isinstance(job, dict)
        for step in job.get("steps", [])
        if isinstance(step, dict) and step.get("name") == "Upload the browser artifacts"
    ]
    assert len(uploads) == 1
    upload = uploads[0]
    assert upload["if"] == (
        "always() && steps.tooling.outcome == 'success' && steps.scrub.outcome == 'success'"
        " && steps.deploy-recheck.outputs.yield != 'true'"
        " && !(needs.gate.outputs.read-only == 'true' && needs.gate.outputs.read-only-signed-in == 'true')"
    )
    with_block = upload["with"]
    assert isinstance(with_block, dict)
    assert with_block["if-no-files-found"] == "ignore"
    assert with_block["retention-days"] == 7


DEPLOY_CHECK_GH = """\
import json
import subprocess
import sys

fixture = json.load(open(sys.argv[1], encoding="utf-8"))
args = sys.argv[2:]
path = args[1]
body = next((value for prefix, value in fixture.items() if path.startswith(prefix)), None)
if body is None:
    sys.stderr.write(f"HTTP 404: {path}\\n")
    sys.exit(1)
text = json.dumps(body)
if "--jq" in args:
    expression = args[args.index("--jq") + 1]
    text = subprocess.run(["jq", "-r", expression], input=text, capture_output=True, text=True, check=True).stdout
sys.stdout.write(text)
"""

PENDING_ON_TARGET = f"repos/WebbPulse/Example/actions/runs?head_sha={SHA}"
BACKEND_ON_BRANCH = "repos/WebbPulse/Example/actions/runs?branch=staging"


@dataclass
class DeployCheck:
    """The finished deploy check step.

    Attributes:
        process: The finished bash process.
        outputs: The step outputs it wrote.
    """

    process: subprocess.CompletedProcess[str]
    outputs: dict[str, str]

    @property
    def log(self) -> str:
        """Return the step's combined output.

        Returns:
            Stdout followed by stderr.
        """
        return self.process.stdout + self.process.stderr


def run_deploy_check(
    tmp_path: Path,
    health: object | None,
    fixture: dict[str, object] | None = None,
    **env: str,
) -> DeployCheck:
    """Run the step that checks the backend serves the verified commit.

    Args:
        tmp_path: A scratch directory.
        health: The JSON body /health answers with, or None for a backend that does not answer.
        fixture: API path prefixes mapped to the body each answers with.
        **env: Step environment overrides.

    Returns:
        The finished step.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    fixture_file = tmp_path / "fixture.json"
    fixture_file.write_text(json.dumps(fixture or {PENDING_ON_TARGET: runs()}), encoding="utf-8")
    stub = tmp_path / "gh.py"
    stub.write_text(DEPLOY_CHECK_GH, encoding="utf-8")
    gh = tools / "gh"
    gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "{fixture_file}" "$@"\n', encoding="utf-8")
    gh.chmod(0o755)
    curl = tools / "curl"
    if health is None:
        curl.write_text("#!/bin/sh\necho 'curl: (7) Failed to connect'\nexit 7\n", encoding="utf-8")
    else:
        body = tmp_path / "health.json"
        body.write_text(json.dumps(health), encoding="utf-8")
        curl.write_text(f'#!/bin/sh\ncat "{body}"\n', encoding="utf-8")
    curl.chmod(0o755)
    for binary in ("jq", "bash", "cat", "printf"):
        found = shutil.which(binary)
        if found:
            (tools / binary).symlink_to(found)
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    step = suite_step("Check the backend serves the verified commit")
    script = step["run"]
    assert isinstance(script, str)
    declared = step["env"]
    assert isinstance(declared, dict)
    environment = {
        "PATH": str(tools),
        "GITHUB_OUTPUT": str(output),
        "GH_TOKEN": "token",
        "REPOSITORY": "WebbPulse/Example",
        "BRANCH": "staging",
        "DEPLOY_WORKFLOWS": NAMES,
        "HEALTH_PATH": "/health",
        "BACKEND_DEPLOY_WORKFLOW": "",
        "STAGING_TURNS": "false",
        "ENFORCE": "false",
        "E2E_API_BASE_URL": "https://api.staging.example.com/",
        "TARGET_SHA": SHA,
        **env,
    }
    assert set(declared) <= set(environment)
    process = subprocess.run(  # noqa: S603
        [str(tools / "bash"), "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    outputs = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if "=" in line
    )
    return DeployCheck(process=process, outputs=outputs)


def test_deploy_check_passes_when_the_backend_serves_the_verified_commit(tmp_path: Path) -> None:
    """A matching commit with nothing pending reports no findings."""
    check = run_deploy_check(tmp_path, {"status": "ok", "commit": SHA})
    assert check.process.returncode == 0, check.log
    assert check.outputs == {"findings": ""}
    assert "serves the verified commit" in check.log


def test_deploy_check_reports_an_older_backend_without_failing(tmp_path: Path) -> None:
    """Report-only: a mismatch warns and is passed to the check run, and the suite still runs."""
    check = run_deploy_check(tmp_path, {"commit": OTHER_SHA})
    assert check.process.returncode == 0, check.log
    expected = f"The backend at https://api.staging.example.com/health serves commit {OTHER_SHA}, not the verified commit {SHA}."
    assert check.outputs["findings"] == expected
    assert f"::warning::{expected} Report-only until enforce-deploy-sha is set (PLAT-726)." in check.log


def test_deploy_check_fails_an_older_backend_when_enforced(tmp_path: Path) -> None:
    """With enforce-deploy-sha a mismatch fails the step before the suite starts."""
    check = run_deploy_check(tmp_path, {"commit": OTHER_SHA}, ENFORCE="true")
    assert check.process.returncode == 1
    assert f"::error::The backend at https://api.staging.example.com/health serves commit {OTHER_SHA}" in check.log


NO_VALID_COMMIT = [
    {"status": "ok"},
    {"commit": None},
    {"commit": 7},
    {"commit": "abc"},
    {"commit": "C" * 40},
    {"commit": "c" * 39},
    {"commit": ""},
    ["not", "an", "object"],
    "plain text",
]


@pytest.mark.parametrize("health", NO_VALID_COMMIT)
def test_deploy_check_reports_a_health_without_a_commit_with_a_notice(tmp_path: Path, health: object) -> None:
    """Report-only, a backend that does not report its commit yet passes with a notice."""
    check = run_deploy_check(tmp_path, health)
    assert check.process.returncode == 0, check.log
    assert check.outputs == {"findings": ""}
    assert "::notice::https://api.staging.example.com/health reports no 40 character lowercase hex commit" in check.log


@pytest.mark.parametrize("health", NO_VALID_COMMIT)
def test_deploy_check_fails_a_health_without_a_commit_when_enforced(tmp_path: Path, health: object) -> None:
    """Enforced, a /health that answers without a valid commit is a finding that fails the step."""
    check = run_deploy_check(tmp_path, health, ENFORCE="true")
    assert check.process.returncode == 1, check.log
    expected = (
        "https://api.staging.example.com/health reports no 40 character lowercase hex commit, so this run cannot "
        f"tell whether the backend serves the verified commit {SHA}. enforce-deploy-sha needs /health to report "
        "the full sha the backend was built from as commit."
    )
    assert check.outputs["findings"] == expected
    assert f"::error::{expected}" in check.log
    assert "::notice::" not in check.log


def test_deploy_check_leaves_an_unreachable_backend_to_the_suite(tmp_path: Path) -> None:
    """A /health that does not answer is noted, and the suite's reachability tests judge it."""
    check = run_deploy_check(tmp_path, None, ENFORCE="true")
    assert check.process.returncode == 0, check.log
    assert "did not answer" in check.log


def test_deploy_check_flags_a_deploy_still_pending_on_the_commit(tmp_path: Path) -> None:
    """A listed deploy not yet completed on the verified commit is a finding; unlisted workflows are not."""
    pending = deployed("Frontend Deploy", None, run_id=9, finished="2026-12-09T10:00:00Z") | {"head_sha": SHA}
    other = deployed("Lint", None, run_id=10, finished="2026-12-09T10:00:00Z") | {"head_sha": SHA}
    check = run_deploy_check(tmp_path, {"commit": SHA}, {PENDING_ON_TARGET: runs(pending, other)})
    assert check.process.returncode == 0, check.log
    assert check.outputs["findings"] == (
        "Frontend Deploy run 9 is still in_progress on ccccccc, so the environment may not hold the verified commit yet."
    )


def test_deploy_check_fails_on_a_pending_deploy_when_enforced(tmp_path: Path) -> None:
    """Enforced, a pending deploy fails the step even when the backend already serves the commit."""
    pending = deployed("Deploy Backend", None, run_id=9, finished="2026-12-09T10:00:00Z") | {"head_sha": SHA}
    check = run_deploy_check(tmp_path, {"commit": SHA}, {PENDING_ON_TARGET: runs(pending)}, ENFORCE="true")
    assert check.process.returncode == 1
    assert "::error::Deploy Backend run 9 is still in_progress" in check.log


def test_deploy_check_ignores_a_held_newer_backend_when_turns_are_on(tmp_path: Path) -> None:
    """A newer commit's backend held by its turn has shipped nothing, so the older commit still matches."""
    backend = deployed("Deploy Backend", "success", run_id=4, finished="2026-12-09T10:00:00Z") | {
        "head_sha": OTHER_SHA,
        "created_at": "2026-12-09T09:50:00Z",
    }
    held = deployed("Deploy Backend", None, run_id=6, finished="2026-12-09T10:30:00Z") | {
        "head_sha": "d" * 40,
        "created_at": "2026-12-09T10:20:00Z",
    }
    fixture: dict[str, object] = {
        PENDING_ON_TARGET: runs(),
        f"repos/WebbPulse/Example/compare/{OTHER_SHA}...{SHA}": {"status": "ahead"},
        f"repos/WebbPulse/Example/commits?sha={SHA}": [{"sha": SHA}, {"sha": OTHER_SHA}],
        BACKEND_ON_BRANCH: runs(held, backend),
    }
    check = run_deploy_check(
        tmp_path, {"commit": OTHER_SHA}, fixture, ENFORCE="true", BACKEND_DEPLOY_WORKFLOW="Deploy Backend", STAGING_TURNS="true"
    )
    assert check.process.returncode == 0, check.log
    assert check.outputs == {"findings": ""}
    assert "had nothing newer to ship" in check.log


def test_deploy_check_accepts_a_backend_that_had_nothing_newer_to_ship(tmp_path: Path) -> None:
    """An ancestor commit passes when the backend deploy's newest run on the branch deployed exactly it."""
    backend = deployed("Deploy Backend", "success", run_id=4, finished="2026-12-09T10:00:00Z") | {
        "head_sha": OTHER_SHA,
        "created_at": "2026-12-09T09:50:00Z",
    }
    fixture: dict[str, object] = {
        PENDING_ON_TARGET: runs(),
        f"repos/WebbPulse/Example/compare/{OTHER_SHA}...{SHA}": {"status": "ahead"},
        BACKEND_ON_BRANCH: runs(backend),
    }
    check = run_deploy_check(
        tmp_path, {"commit": OTHER_SHA}, fixture, ENFORCE="true", BACKEND_DEPLOY_WORKFLOW="Deploy Backend"
    )
    assert check.process.returncode == 0, check.log
    assert check.outputs == {"findings": ""}
    assert "had nothing newer to ship" in check.log


def test_deploy_check_flags_an_ancestor_when_the_backend_deployed_since(tmp_path: Path) -> None:
    """An ancestor commit is still a finding when a newer backend run exists, as in the 2026-12-17 incident."""
    old = deployed("Deploy Backend", "success", run_id=4, finished="2026-12-09T10:00:00Z") | {
        "head_sha": OTHER_SHA,
        "created_at": "2026-12-09T09:50:00Z",
    }
    running = deployed("Deploy Backend", None, run_id=5, finished="2026-12-09T10:30:00Z") | {
        "head_sha": SHA,
        "created_at": "2026-12-09T10:20:00Z",
    }
    fixture: dict[str, object] = {
        PENDING_ON_TARGET: runs(),
        f"repos/WebbPulse/Example/compare/{OTHER_SHA}...{SHA}": {"status": "ahead"},
        BACKEND_ON_BRANCH: runs(running, old),
    }
    check = run_deploy_check(tmp_path, {"commit": OTHER_SHA}, fixture, BACKEND_DEPLOY_WORKFLOW="Deploy Backend")
    assert check.process.returncode == 0, check.log
    assert f"serves commit {OTHER_SHA}" in check.outputs["findings"]


def test_deploy_check_runs_before_the_suite_and_only_for_an_owning_run() -> None:
    """The step sits before the checkout, so an enforced failure skips the suite, and a yielding push skips it."""
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    names = [step["name"] for step in steps if isinstance(step, dict)]
    assert names.index("Check the backend serves the verified commit") < names.index("Run the suite")
    step = suite_step("Check the backend serves the verified commit")
    assert step["id"] == "deploy-sha"
    assert step["if"] == "steps.deploy-recheck.outputs.yield != 'true'"
    triggers = load_workflow()[True]
    assert isinstance(triggers, dict)
    declared = triggers["workflow_call"]["inputs"]
    assert declared["enforce-deploy-sha"]["default"] is False
    assert declared["health-path"]["default"] == "/health"


def test_publish_names_report_only_deploy_findings(tmp_path: Path) -> None:
    """Report-only findings reach the check run's summary without changing its conclusion."""
    check = publish_check(tmp_path, JOB_STATUS="success", SUITE_OUTCOME="success", DEPLOY_SHA_FINDINGS="backend is old.")
    assert check["conclusion"] == "success"
    assert "Deploy check (report-only): backend is old." in json.dumps(check)


def test_publish_explains_an_enforced_deploy_check_failure(tmp_path: Path) -> None:
    """An enforced failure says the suite never started and names the finding."""
    check = publish_check(
        tmp_path, DEPLOY_SHA_OUTCOME="failure", DEPLOY_SHA_FINDINGS="backend is old.", SUITE_OUTCOME="skipped"
    )
    assert check["conclusion"] == "failure"
    assert "The deploy check failed, so the suite never started: backend is old." in json.dumps(check)


GATE_SIGNING_KEY = "/example/staging/access-gate/signing-private-key"
GATE_KEY_ID_PARAMETER = "/example/staging/access-gate/signing-key-pair-id"
CURRENT_KEY_ID = "K2JCJMDEHXQW5F"
STALE_KEY_ID = "K1ABCDEFGHIJKL"

GATE_KEY_ID_AWS = """\
import os
import sys

with open(os.environ["AWS_LOG"], "a", encoding="utf-8") as handle:
    handle.write(" ".join(sys.argv[1:]) + "\\n")
answer = os.environ["SSM_ANSWER"]
if answer == "<denied>":
    sys.stderr.write("An error occurred (AccessDeniedException)\\n")
    sys.exit(254)
sys.stdout.write(answer + "\\n")
"""


@dataclass
class GateKeyId:
    """The finished gate key pair id step.

    Attributes:
        process: The finished bash process.
        exported: The variables it wrote to GITHUB_ENV.
        outputs: The step outputs it wrote.
        aws: Each aws invocation's arguments.
    """

    process: subprocess.CompletedProcess[str]
    exported: dict[str, str]
    outputs: dict[str, str]
    aws: list[str]

    @property
    def log(self) -> str:
        """Return the step's combined output.

        Returns:
            Stdout followed by stderr.
        """
        return self.process.stdout + self.process.stderr


def run_gate_key_id(tmp_path: Path, ssm_answer: str, **env: str) -> GateKeyId:
    """Run the step that resolves the access gate key pair id, with aws stubbed.

    Args:
        tmp_path: A scratch directory.
        ssm_answer: What the stubbed get-parameters prints: a value, ``None`` for a missing
            parameter, or ``<denied>`` for a refused call.
        **env: Step environment overrides.

    Returns:
        The finished step.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    stub = tmp_path / "aws.py"
    stub.write_text(GATE_KEY_ID_AWS, encoding="utf-8")
    aws = tools / "aws"
    aws.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "$@"\n', encoding="utf-8")
    aws.chmod(0o755)
    bash = shutil.which("bash")
    assert bash is not None
    (tools / "bash").symlink_to(bash)
    github_env = tmp_path / "env"
    github_env.write_text("", encoding="utf-8")
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    aws_log = tmp_path / "aws.log"
    aws_log.write_text("", encoding="utf-8")
    script = suite_step("Resolve the access gate key pair id")["run"]
    assert isinstance(script, str)
    environment = {
        "PATH": str(tools),
        "GITHUB_ENV": str(github_env),
        "GITHUB_OUTPUT": str(output),
        "AWS_LOG": str(aws_log),
        "SSM_ANSWER": ssm_answer,
        "E2E_GATE_SIGNING_KEY_SSM_PARAMETER": GATE_SIGNING_KEY,
        "E2E_GATE_KEY_PAIR_ID": "",
        **env,
    }
    process = subprocess.run(  # noqa: S603
        [str(tools / "bash"), "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    def pairs(path: Path) -> dict[str, str]:
        return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)

    return GateKeyId(
        process=process,
        exported=pairs(github_env),
        outputs=pairs(output),
        aws=aws_log.read_text(encoding="utf-8").splitlines(),
    )


def test_gate_key_id_comes_from_ssm_next_to_the_signing_key(tmp_path: Path) -> None:
    """The id the gate module publishes beside the signing key is the one the suite uses."""
    result = run_gate_key_id(tmp_path, CURRENT_KEY_ID)
    assert result.process.returncode == 0, result.log
    assert result.aws == [f"ssm get-parameters --names {GATE_KEY_ID_PARAMETER} --query Parameters[0].Value --output text"]
    assert result.exported == {"E2E_GATE_KEY_PAIR_ID": CURRENT_KEY_ID}
    assert result.outputs == {"key-pair-id": CURRENT_KEY_ID}
    assert "::notice::" not in result.log


def test_gate_key_id_from_ssm_wins_over_a_stale_variable(tmp_path: Path) -> None:
    """After a rotation the variable is stale: SSM wins and a notice names the drift."""
    result = run_gate_key_id(tmp_path, CURRENT_KEY_ID, E2E_GATE_KEY_PAIR_ID=STALE_KEY_ID)
    assert result.process.returncode == 0, result.log
    assert result.exported == {"E2E_GATE_KEY_PAIR_ID": CURRENT_KEY_ID}
    assert f"::notice::{GATE_KEY_ID_PARAMETER} holds {CURRENT_KEY_ID}" in result.log
    assert "delete the stale variable" in result.log


def test_gate_key_id_matching_variable_is_quiet(tmp_path: Path) -> None:
    """A variable that agrees with SSM raises no notice."""
    result = run_gate_key_id(tmp_path, CURRENT_KEY_ID, E2E_GATE_KEY_PAIR_ID=CURRENT_KEY_ID)
    assert result.process.returncode == 0, result.log
    assert result.exported == {"E2E_GATE_KEY_PAIR_ID": CURRENT_KEY_ID}
    assert "::notice::" not in result.log


@pytest.mark.parametrize("answer", ["None", "<denied>"])
def test_gate_key_id_falls_back_to_the_variable_with_a_bump_notice(tmp_path: Path, answer: str) -> None:
    """A gate module that does not publish the id yet keeps working on the variable."""
    result = run_gate_key_id(tmp_path, answer, E2E_GATE_KEY_PAIR_ID=STALE_KEY_ID)
    assert result.process.returncode == 0, result.log
    assert result.exported == {"E2E_GATE_KEY_PAIR_ID": STALE_KEY_ID}
    assert "::notice::The access gate publishes no key pair id" in result.log
    assert "Bump the staging-access-gate module" in result.log


@pytest.mark.parametrize("answer", ["k2jcjmdehxqw5f", "K2J", "K2JCJ MDEHXQW5F", "K2JCJMDEHXQW5F\nE2E_INJECTED=1"])
def test_gate_key_id_ignores_a_malformed_ssm_value(tmp_path: Path, answer: str) -> None:
    """Anything not shaped like a CloudFront public key id is ignored and never exported."""
    result = run_gate_key_id(tmp_path, answer, E2E_GATE_KEY_PAIR_ID=CURRENT_KEY_ID)
    assert result.process.returncode == 0, result.log
    assert result.exported == {"E2E_GATE_KEY_PAIR_ID": CURRENT_KEY_ID}
    assert "is not a CloudFront public key id" in result.log


@pytest.mark.parametrize("variable", ["", "not-a-key-id", "K2JCJMDEHXQW5F\nE2E_INJECTED=1"])
def test_gate_key_id_fails_when_nothing_valid_resolves(tmp_path: Path, variable: str) -> None:
    """With no published id and no usable variable the step fails before the suite."""
    result = run_gate_key_id(tmp_path, "None", E2E_GATE_KEY_PAIR_ID=variable)
    assert result.process.returncode == 1
    assert "::error::No CloudFront public key id resolved for the access gate" in result.log
    assert result.exported == {}
    assert result.outputs == {}


def test_gate_key_id_does_nothing_without_a_gate(tmp_path: Path) -> None:
    """Production has no gate signing key, so nothing is read or exported."""
    result = run_gate_key_id(tmp_path, CURRENT_KEY_ID, E2E_GATE_SIGNING_KEY_SSM_PARAMETER="")
    assert result.process.returncode == 0, result.log
    assert result.aws == []
    assert result.exported == {}
    assert result.outputs == {}


def test_gate_key_id_resolves_after_the_role_and_before_the_suite() -> None:
    """The step runs with the assumed role, before anything that mints gate cookies, and feeds ZAP."""
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    names = [step.get("name") for step in steps if isinstance(step, dict)]
    position = names.index("Resolve the access gate key pair id")
    assert names.index("Configure AWS credentials") < position
    assert position < names.index("Run the pre-suite command") < names.index("Run the suite")
    step = suite_step("Resolve the access gate key pair id")
    assert step["id"] == "gate-key-id"
    assert "${{" not in str(step["run"])
    outputs = suite_job()["outputs"]
    assert isinstance(outputs, dict)
    assert outputs["gate-key-pair-id"] == "${{ steps.gate-key-id.outputs.key-pair-id }}"
    declared = zap_job()["env"]
    assert isinstance(declared, dict)
    assert str(declared["GATE_KEY_PAIR_ID"]).startswith(
        "${{ needs.e2e.outputs.gate-key-pair-id != '' && needs.e2e.outputs.gate-key-pair-id ||"
    )


WAITER_RUN = "https://github.com/WebbPulse/Example/actions/runs/9"
HOLDER_RUN = "https://github.com/WebbPulse/Example/actions/runs/8"


def gate_script(name: str) -> str:
    """Return the github-script body of a gate step.

    Args:
        name: The step name.

    Returns:
        The script body.
    """
    step = next(step for step in gate_steps() if step.get("name") == name)
    with_block = step["with"]
    assert isinstance(with_block, dict)
    return str(with_block["script"])


def open_check(tmp_path: Path, slot_mode: str, fixture: dict[str, object] | None = None) -> dict[str, object]:
    """Run the gate's open-check script and return the one check it created.

    Args:
        tmp_path: A scratch directory.
        slot_mode: ``"true"`` when the run queues for the shared suite slot.
        fixture: What the stubbed API serves.

    Returns:
        The created check request, with the step's outputs under ``_outputs``.
    """
    result = run_checks_script(
        tmp_path,
        gate_script("Open the check run"),
        {
            "TARGET_SHA": SHA,
            "CHECK_NAME": "e2e (staging)",
            "SLOT_MODE": slot_mode,
            "BRANCH": "staging",
            "LOOKBACK_COMMITS": "10",
        },
        fixture,
    )
    created = result["created"]
    assert isinstance(created, list)
    assert len(created) == 1
    check = created[0]
    assert isinstance(check, dict)
    check["_outputs"] = result["outputs"]
    return check


def test_the_gate_opens_the_check_in_progress_with_a_link_to_the_run(tmp_path: Path) -> None:
    """The check shows up as in progress the moment the gate accepts the run, linked to it."""
    check = open_check(tmp_path, "false")
    assert check["status"] == "in_progress"
    assert check["name"] == "e2e (staging)"
    assert check["head_sha"] == SHA
    assert check["details_url"] == "https://github.com/WebbPulse/Example/actions/runs/1"
    assert check["external_id"] == "e2e-run"
    assert check["_outputs"] == {"id": "7"}
    output = check["output"]
    assert isinstance(output, dict)
    assert output["title"] == "e2e (staging): in progress"


def test_a_slot_run_names_the_run_that_holds_the_slot(tmp_path: Path) -> None:
    """While it waits for the suite slot, the summary links the run holding it."""
    check = open_check(
        tmp_path,
        "true",
        {
            "commits": [NEWER_SHA, OTHER_SHA],
            "checkRuns": {
                OTHER_SHA: [
                    {"id": 3, "status": "completed", "external_id": "e2e-slot:held", "details_url": "old"},
                    {"id": 4, "status": "in_progress", "external_id": "e2e-slot:held", "details_url": HOLDER_RUN},
                ]
            },
        },
    )
    assert check["external_id"] == "e2e-slot:waiting"
    output = check["output"]
    assert isinstance(output, dict)
    assert output["title"] == "e2e (staging): waiting for the suite slot"
    assert f"which [this run]({HOLDER_RUN}) holds on {OTHER_SHA}" in output["summary"]


def test_a_slot_run_still_opens_its_check_when_the_holder_lookup_fails(tmp_path: Path) -> None:
    """An API error costs only the holder link, never the in-progress check."""
    check = open_check(tmp_path, "true", {"failCommits": True})
    assert check["status"] == "in_progress"
    output = check["output"]
    assert isinstance(output, dict)
    assert "no run on the last 10 commits" in output["summary"]


def test_the_gate_publishes_the_check_run_id_for_the_later_jobs() -> None:
    """The e2e job and the finalizer find the same check through the gate's output."""
    gate = load_workflow()["jobs"]["gate"]
    assert gate["outputs"]["check-run-id"] == "${{ steps.open-check.outputs.id }}"
    step = next(step for step in gate_steps() if step.get("name") == "Open the check run")
    assert step["if"] == "steps.decide.outputs.run == 'true'"
    assert step["continue-on-error"] is True
    assert gate["permissions"]["checks"] == "write"
    env = suite_job()["env"]
    assert isinstance(env, dict)
    assert env["CHECK_RUN_ID"] == "${{ needs.gate.outputs.check-run-id }}"


def take_slot(tmp_path: Path, fixture: dict[str, object]) -> dict[str, list[dict[str, object]] | dict[str, str]]:
    """Run the e2e job's take-the-slot script for check run 7.

    Args:
        tmp_path: A scratch directory.
        fixture: What the stubbed API serves.

    Returns:
        Everything the script sent to the stubbed API.
    """
    step = suite_step("Take the suite slot")
    with_block = step["with"]
    assert isinstance(with_block, dict)
    return run_checks_script(
        tmp_path,
        str(with_block["script"]),
        {
            "TARGET_SHA": SHA,
            "CHECK_NAME": "e2e (staging)",
            "CHECK_RUN_ID": "7",
            "BRANCH": "staging",
            "LOOKBACK_COMMITS": "10",
        },
        fixture,
    )


def test_taking_the_slot_marks_the_check_held(tmp_path: Path) -> None:
    """The run's own check moves from waiting to held, so a later run can find it."""
    result = take_slot(tmp_path, {"commits": [SHA]})
    updated = result["updated"]
    assert isinstance(updated, list)
    assert len(updated) == 1
    assert updated[0]["check_run_id"] == 7
    assert updated[0]["external_id"] == "e2e-slot:held"
    assert updated[0]["status"] == "in_progress"
    assert result["created"] == []
    assert result["outputs"] == {"may-yield": "true"}


def test_a_run_handed_the_slot_by_a_yield_never_yields(tmp_path: Path) -> None:
    """Alternation bounds yielding: the slot holder after a yield always finishes its suite."""
    result = take_slot(
        tmp_path,
        {
            "commits": [SHA, OTHER_SHA, BEFORE],
            "checkRuns": {
                SHA: [{"id": 7, "status": "in_progress", "external_id": "e2e-slot:waiting"}],
                OTHER_SHA: [
                    {"id": 5, "status": "completed", "external_id": "e2e-slot:yielded", "completed_at": "2026-12-27T05:39:00Z", "details_url": "x"}
                ],
                BEFORE: [
                    {"id": 4, "status": "completed", "external_id": "e2e-slot:held", "completed_at": "2026-12-27T05:00:00Z"}
                ],
            },
        },
    )
    assert result["outputs"] == {"may-yield": "false"}


def test_a_run_after_a_finished_holder_may_yield(tmp_path: Path) -> None:
    """When the last holder finished its suite, the next holder may yield to a newer commit."""
    result = take_slot(
        tmp_path,
        {
            "commits": [SHA, OTHER_SHA, BEFORE],
            "checkRuns": {
                OTHER_SHA: [
                    {"id": 5, "status": "completed", "external_id": "e2e-slot:held", "completed_at": "2026-12-27T05:39:00Z"}
                ],
                BEFORE: [
                    {"id": 4, "status": "completed", "external_id": "e2e-slot:yielded", "completed_at": "2026-12-27T05:00:00Z"}
                ],
            },
        },
    )
    assert result["outputs"] == {"may-yield": "true"}


def test_a_run_that_cannot_read_the_last_holder_never_yields(tmp_path: Path) -> None:
    """Without the history the bound cannot be checked, so the run finishes its suite."""
    result = take_slot(tmp_path, {"failChecks": True, "commits": [SHA]})
    assert result["outputs"] == {"may-yield": "false"}
    assert result["warnings"]


def run_suite(tmp_path: Path, python_body: str, fixture: dict[str, list[object]], may_yield: str = "true") -> tuple[int, str, list[str]]:
    """Run the suite step's script with a fake pytest and a stubbed gh.

    Args:
        tmp_path: A scratch directory.
        python_body: The shell body of the fake ``python``.
        fixture: API path prefixes mapped to the responses served in turn.
        may_yield: The step's ``MAY_YIELD`` value.

    Returns:
        The exit code, the step outputs and the API paths gh was called with.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    gh_script = tools / "gh.py"
    gh_script.write_text(GH_STUB, encoding="utf-8")
    (tools / "gh").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{gh_script}" "$@"\n', encoding="utf-8")
    (tools / "python").write_text(f"#!/bin/sh\n{python_body}\n", encoding="utf-8")
    (tools / "sleep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for name in ("gh", "python", "sleep"):
        (tools / name).chmod(0o755)
    for binary in ("jq", "bash", "cat", "pkill"):
        found = shutil.which(binary)
        assert found, f"{binary} is required to run the suite step"
        (tools / binary).symlink_to(found)
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"calls": [], "served": {}}), encoding="utf-8")
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    process = subprocess.run(  # noqa: S603
        [str(tools / "bash"), "-c", str(suite_step("Run the suite")["run"])],
        env={
            "PATH": str(tools),
            "GH_FIXTURE": str(fixture_path),
            "GH_STATE": str(state_path),
            "GITHUB_OUTPUT": str(output),
            "E2E_DIRECTORY": "e2e",
            "PYTEST_ARGS": "",
            "SIGNED_IN_READ_ONLY_PASSWORD": "",
            "MAY_YIELD": may_yield,
            "GH_TOKEN": "token",
            "REPOSITORY": "WebbPulse/Example",
            "BRANCH": "staging",
            "YIELD_POLL_SECONDS": "5",
            "YIELD_GRACE_SECONDS": "5",
            "WAITER_COMMITS": "3",
            "TARGET_SHA": SHA,
            "CHECK_NAME": "e2e (staging)",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    calls = json.loads(state_path.read_text(encoding="utf-8"))["calls"]
    return process.returncode, output.read_text(encoding="utf-8"), calls


WAITER_COMPARE = f"repos/WebbPulse/Example/compare/{SHA}...staging"
NEWER_CHECKS = f"repos/WebbPulse/Example/commits/{NEWER_SHA}/check-runs?check_name=e2e%20%28staging%29&filter=latest"


def test_the_holder_yields_to_a_newer_commit_waiting_for_the_slot(tmp_path: Path) -> None:
    """A waiting newer commit stops the running suite and the step records whom it yielded to."""
    code, outputs, calls = run_suite(
        tmp_path,
        'exec /bin/sleep 30',
        {
            WAITER_COMPARE: [{"commits": [{"sha": NEWER_SHA}]}],
            NEWER_CHECKS: [{"check_runs": [{"status": "queued", "external_id": "e2e-slot:waiting", "details_url": WAITER_RUN}]}],
        },
    )
    assert code == 0
    assert f"yielded-to={NEWER_SHA}" in outputs
    assert f"yielded-run={WAITER_RUN}" in outputs
    assert WAITER_COMPARE in calls


def test_the_holder_ignores_a_newer_commit_that_is_not_waiting(tmp_path: Path) -> None:
    """A finished or slotless check on a newer commit is not a waiter, and the suite's code stands."""
    code, outputs, _ = run_suite(
        tmp_path,
        "/bin/sleep 1; exit 3",
        {
            WAITER_COMPARE: [{"commits": [{"sha": NEWER_SHA}]}],
            NEWER_CHECKS: [
                {
                    "check_runs": [
                        {"status": "completed", "external_id": "e2e-slot:waiting"},
                        {"status": "in_progress", "external_id": "e2e-run"},
                    ]
                }
            ],
        },
    )
    assert code == 3
    assert "yielded-to" not in outputs


def test_a_run_that_may_not_yield_never_polls(tmp_path: Path) -> None:
    """The run handed the slot by a yield runs pytest in the foreground and reads no API."""
    code, outputs, calls = run_suite(tmp_path, "exit 0", {}, may_yield="false")
    assert code == 0
    assert outputs == ""
    assert calls == []


def test_a_yielded_run_publishes_cancelled_and_updates_its_own_check(tmp_path: Path) -> None:
    """The yield is never a pass, it names the waiter, and it is the gate's check that completes."""
    result = publish_result(
        tmp_path,
        JOB_STATUS="success",
        SUITE_OUTCOME="success",
        YIELDED_TO=NEWER_SHA,
        YIELDED_RUN=WAITER_RUN,
        SUPERSEDED_BY=OTHER_SHA,
        ZAP_HOLDS_CHECK="true",
        CHECK_RUN_ID="42",
    )
    assert result["created"] == []
    updated = result["updated"]
    assert isinstance(updated, list)
    assert len(updated) == 1
    check = updated[0]
    assert check["check_run_id"] == 42
    assert check["status"] == "completed"
    assert check["conclusion"] == "cancelled"
    assert check["external_id"] == "e2e-slot:yielded"
    output = check["output"]
    assert isinstance(output, dict)
    assert output["title"] == f"e2e (staging): yielded the suite slot to {NEWER_SHA[:7]} (full)"
    assert WAITER_RUN in output["summary"]
    assert "Superseded" not in output["summary"]
    assert result["outputs"] == {}


def test_a_held_check_for_zap_is_the_gate_check(tmp_path: Path) -> None:
    """When ZAP holds the check, the id it completes later is the one the gate opened."""
    result = publish_result(tmp_path, JOB_STATUS="success", SUITE_OUTCOME="success", ZAP_HOLDS_CHECK="true", CHECK_RUN_ID="42")
    updated = result["updated"]
    assert isinstance(updated, list)
    assert updated[0]["status"] == "in_progress"
    assert result["outputs"] == {"held-check-run-id": "42"}


def test_a_yielded_run_skips_zap_and_the_page_budget() -> None:
    """Nothing after the suite treats a stopped suite as a result."""
    condition = " ".join(str(zap_job()["if"]).split())
    assert "&& needs.e2e.outputs.yielded != 'true'" in condition
    outputs = suite_job()["outputs"]
    assert isinstance(outputs, dict)
    assert outputs["yielded"] == "${{ steps.suite.outputs.yielded-to != '' }}"
    assert "steps.suite.outputs.yielded-to == ''" in str(suite_step("Check the page-load budget")["if"])


def finalize(tmp_path: Path, existing: dict[str, object], **results: str) -> list[dict[str, object]]:
    """Run the finalizer's script against an existing check.

    Args:
        tmp_path: A scratch directory.
        existing: The check run the stubbed ``checks.get`` returns.
        **results: Job results and the e2e job's owned output.

    Returns:
        The update requests the script sent.
    """
    jobs = load_workflow()["jobs"]
    step = jobs["finalize"]["steps"][0]
    result = run_checks_script(
        tmp_path,
        str(step["with"]["script"]),
        {
            "CHECK_RUN_ID": "42",
            "GATE_RESULT": "success",
            "E2E_RESULT": "success",
            "ZAP_RESULT": "skipped",
            "OWNED": "true",
            **results,
        },
        {"existing": existing},
    )
    updated = result["updated"]
    assert isinstance(updated, list)
    return updated


OPEN_CHECK = {"status": "in_progress", "name": "e2e (staging)", "output": {"summary": "[View the workflow run](x)"}}


def test_the_finalizer_leaves_a_completed_check_alone(tmp_path: Path) -> None:
    """A check the publish or ZAP step completed keeps its conclusion."""
    assert finalize(tmp_path, {"status": "completed", "conclusion": "success"}) == []


@pytest.mark.parametrize(
    ("results", "conclusion"),
    [
        ({"E2E_RESULT": "cancelled"}, "cancelled"),
        ({"E2E_RESULT": "failure"}, "failure"),
        ({"GATE_RESULT": "failure", "E2E_RESULT": "skipped"}, "failure"),
        ({"ZAP_RESULT": "cancelled"}, "cancelled"),
        ({"OWNED": "false"}, "cancelled"),
    ],
)
def test_the_finalizer_never_leaves_an_open_check_or_a_pass(tmp_path: Path, results: dict[str, str], conclusion: str) -> None:
    """Cancel, timeout and setup failure all complete the check, and none of them as a pass."""
    updated = finalize(tmp_path, OPEN_CHECK, **results)
    assert len(updated) == 1
    assert updated[0]["status"] == "completed"
    assert updated[0]["conclusion"] == conclusion
    assert updated[0]["check_run_id"] == 42


def test_the_finalizer_runs_after_everything_with_only_checks_write() -> None:
    """It waits on every job, runs whatever they did, and holds no other permission."""
    job = load_workflow()["jobs"]["finalize"]
    assert job["needs"] == ["gate", "e2e", "zap-baseline"]
    assert job["if"] == "always() && needs.gate.outputs.check-run-id != ''"
    assert job["permissions"] == {"checks": "write"}
    assert isinstance(job["timeout-minutes"], int)
