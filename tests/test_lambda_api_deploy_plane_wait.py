"""PLAT-526: lambda-api-deploy.yml waits for the environment's plane apply before it publishes."""

from __future__ import annotations

from pathlib import Path

import yaml
from test_terraform_waits import (
    AGGREGATE,
    APPLIED,
    AUTO_APPLYING,
    HELD,
    PER_WORKSPACE,
    PLANE,
    SHA,
    WORKSPACE,
    Wait,
    check_run,
    find_step,
    listing,
    run_wait,
)

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_NAME = "lambda-api-deploy.yml"
WORKFLOW = ROOT / ".github" / "workflows" / WORKFLOW_NAME
WORKFLOWS_README = ROOT / ".github" / "workflows" / "README.md"
WAIT_JOB = "plane-apply"
WAIT_STEP = "Wait for the plane run on this commit"


def document() -> dict[object, object]:
    """Load lambda-api-deploy.yml.

    Returns:
        The parsed workflow.
    """
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def jobs() -> dict[str, dict[str, object]]:
    """Return the workflow's jobs.

    Returns:
        Each job mapping keyed by its id.
    """
    found = document()["jobs"]
    assert isinstance(found, dict)
    return found


def workflow_inputs() -> dict[str, dict[str, object]]:
    """Return the workflow_call inputs.

    Returns:
        Each input's definition keyed by its name.
    """
    loaded = document()
    on = loaded[True] if True in loaded else loaded["on"]
    assert isinstance(on, dict)
    inputs = on["workflow_call"]["inputs"]
    assert isinstance(inputs, dict)
    return inputs


def run_deploy_wait(
    tmp_path: Path,
    workspace_runs: list[object],
    *,
    aggregate: list[object] | None = None,
    timeout_minutes: str = "30",
) -> Wait:
    """Run the plane wait of lambda-api-deploy.yml against stubbed gh, date and sleep.

    Args:
        tmp_path: A scratch directory.
        workspace_runs: The workspace check run listings served in turn.
        aggregate: The aggregate check run listings served in turn; an applied one by default.
        timeout_minutes: The plane-wait-minutes value.

    Returns:
        The finished wait.
    """
    return run_wait(
        tmp_path,
        find_step(WORKFLOW_NAME, WAIT_JOB, WAIT_STEP),
        [(AGGREGATE, aggregate or [APPLIED]), (PER_WORKSPACE, workspace_runs)],
        {
            "GITHUB_SHA": SHA,
            "PLANE_CHECK": PLANE,
            "WORKSPACE": WORKSPACE,
            "TIMEOUT_MINUTES": timeout_minutes,
            "POLL_SECONDS": "20",
        },
    )


def test_the_deploy_waits_through_an_auto_apply_and_starts_once_it_applied(tmp_path: Path) -> None:
    """An auto-applying run holds the deploy until its apply succeeds."""
    wait = run_deploy_wait(tmp_path, [AUTO_APPLYING, AUTO_APPLYING, APPLIED])
    assert wait.process.returncode == 0, wait.log
    assert "Planned, auto-applying" in wait.log
    assert "success (Applied)" in wait.log
    assert len([call for call in wait.calls if call.startswith(PER_WORKSPACE)]) == 3


def test_a_run_held_for_confirmation_fails_before_anything_deploys(tmp_path: Path) -> None:
    """A held run fails the wait, so the deploy job never starts."""
    wait = run_deploy_wait(tmp_path, [HELD])
    assert wait.process.returncode == 1, wait.log
    assert "::error::" in wait.log
    assert "auto-apply" in wait.log
    assert "Nothing was deployed" in wait.log


def test_a_workspace_the_plane_did_not_run_on_this_commit_does_not_hold_the_deploy(tmp_path: Path) -> None:
    """A commit the workspace did not run on deploys at once."""
    wait = run_deploy_wait(tmp_path, [listing()])
    assert wait.process.returncode == 0, wait.log
    assert "did not run" in wait.log
    assert len([call for call in wait.calls if call.startswith(PER_WORKSPACE)]) == 1


def test_a_failed_apply_still_deploys_the_code_with_a_warning(tmp_path: Path) -> None:
    """An errored apply ends the wait with a warning rather than blocking the code."""
    wait = run_deploy_wait(tmp_path, [listing(check_run("completed", "failure", "Run errored"))])
    assert wait.process.returncode == 0, wait.log
    assert "::warning::" in wait.log
    assert "Run errored" in wait.log


def test_a_plane_that_never_reports_fails_at_the_deadline(tmp_path: Path) -> None:
    """No aggregate check run keeps the wait going until plane-wait-minutes runs out."""
    wait = run_deploy_wait(tmp_path, [APPLIED], aggregate=[listing()], timeout_minutes="30")
    assert wait.process.returncode == 1, wait.log
    assert "Waited 30 minutes" in wait.log
    assert "the plane to report on this commit" in wait.log
    assert not [call for call in wait.calls if call.startswith(PER_WORKSPACE)]


def test_a_non_numeric_wait_is_refused(tmp_path: Path) -> None:
    """plane-wait-minutes must be a whole number."""
    wait = run_deploy_wait(tmp_path, [APPLIED], timeout_minutes="soon")
    assert wait.process.returncode == 1, wait.log
    assert "whole numbers" in wait.log
    assert not wait.calls


def test_the_wait_is_off_unless_the_caller_names_the_check_and_the_workspace() -> None:
    """Callers that set neither input deploy as before."""
    inputs = workflow_inputs()
    assert inputs["plane-check-name"]["default"] == ""
    assert inputs["plane-workspace"]["default"] == ""
    assert inputs["plane-wait-minutes"]["type"] == "number"
    assert inputs["plane-poll-seconds"]["type"] == "number"
    condition = str(jobs()[WAIT_JOB]["if"])
    assert "inputs.plane-check-name != ''" in condition
    assert "inputs.plane-workspace != ''" in condition
    assert "inputs.s3-key != ''" in condition


def test_the_deploy_runs_after_the_wait_and_also_when_it_was_skipped() -> None:
    """The deploy needs the wait but still runs when the wait is skipped."""
    deploy = jobs()["deploy"]
    assert deploy["needs"] == WAIT_JOB
    condition = str(deploy["if"])
    assert "!cancelled()" in condition
    assert "needs.plane-apply.result == 'success'" in condition
    assert "needs.plane-apply.result == 'skipped'" in condition


def test_checks_read_is_only_needed_by_callers_that_turn_the_wait_on() -> None:
    """The wait job inherits the caller's grant instead of declaring checks: read."""
    assert "permissions" not in document()
    assert "permissions" not in jobs()[WAIT_JOB]
    assert jobs()["deploy"]["permissions"] == {"contents": "read", "id-token": "write"}
    assert isinstance(jobs()[WAIT_JOB]["timeout-minutes"], int)


def test_the_readme_documents_the_plane_wait() -> None:
    """The workflow README lists the new inputs and the permission they need."""
    readme = WORKFLOWS_README.read_text(encoding="utf-8")
    section = readme.split("## `lambda-api-deploy.yml`", 1)[1].split("\n## ", 1)[0]
    for name in ("plane-check-name", "plane-workspace", "plane-wait-minutes", "plane-poll-seconds"):
        assert f"| `{name}` |" in section, name
    assert "PLAT-526" in section
    assert "checks: read" in section
