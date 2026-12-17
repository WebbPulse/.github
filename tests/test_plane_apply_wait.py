"""PLAT-526: plane-apply-wait.yml holds a lambda-api deploy until the environment's plane apply."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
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
WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW_NAME = "plane-apply-wait.yml"
WORKFLOWS_README = WORKFLOWS / "README.md"
WAIT_JOB = "wait"
WAIT_STEP = "Wait for the plane run on this commit"


def document(name: str = WORKFLOW_NAME) -> dict[object, object]:
    """Load a shared workflow.

    Args:
        name: The workflow file name under .github/workflows.

    Returns:
        The parsed workflow.
    """
    loaded = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def jobs(name: str = WORKFLOW_NAME) -> dict[str, dict[str, object]]:
    """Return a shared workflow's jobs.

    Args:
        name: The workflow file name under .github/workflows.

    Returns:
        Each job mapping keyed by its id.
    """
    found = document(name)["jobs"]
    assert isinstance(found, dict)
    return found


def workflow_inputs() -> dict[str, dict[str, object]]:
    """Return the workflow_call inputs of plane-apply-wait.yml.

    Returns:
        Each input's definition keyed by its name.
    """
    loaded = document()
    on = loaded[True] if True in loaded else loaded["on"]
    assert isinstance(on, dict)
    inputs = on["workflow_call"]["inputs"]
    assert isinstance(inputs, dict)
    return inputs


def readme_section() -> str:
    """Return the plane-apply-wait.yml section of the workflows README.

    Returns:
        The section text, up to the next top-level heading.
    """
    readme = WORKFLOWS_README.read_text(encoding="utf-8")
    return readme.split("## `plane-apply-wait.yml`", 1)[1].split("\n## ", 1)[0]


def readme_caller_jobs() -> dict[str, dict[str, object]]:
    """Parse the caller example in the README section.

    Returns:
        The example's jobs keyed by id.
    """
    block = re.search(r"### The caller.*?```yaml\n(.*?)```", readme_section(), re.DOTALL)
    assert block is not None
    caller = yaml.safe_load(block.group(1))
    assert isinstance(caller, dict)
    found = caller["jobs"]
    assert isinstance(found, dict)
    return found


def run_plane_wait(
    tmp_path: Path,
    workspace_runs: list[object],
    *,
    aggregate: list[object] | None = None,
    timeout_minutes: str = "30",
) -> Wait:
    """Run the plane wait of plane-apply-wait.yml against stubbed gh, date and sleep.

    Args:
        tmp_path: A scratch directory.
        workspace_runs: The workspace check run listings served in turn.
        aggregate: The aggregate check run listings served in turn; an applied one by default.
        timeout_minutes: The wait-minutes value.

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


def test_the_wait_lasts_through_an_auto_apply_and_ends_once_it_applied(tmp_path: Path) -> None:
    """An auto-applying run holds the wait until its apply succeeds."""
    wait = run_plane_wait(tmp_path, [AUTO_APPLYING, AUTO_APPLYING, APPLIED])
    assert wait.process.returncode == 0, wait.log
    assert "Planned, auto-applying" in wait.log
    assert "success (Applied)" in wait.log
    assert len([call for call in wait.calls if call.startswith(PER_WORKSPACE)]) == 3


def test_a_run_held_for_confirmation_fails_the_wait(tmp_path: Path) -> None:
    """A held run fails the wait, so the deploy that needs it never starts."""
    wait = run_plane_wait(tmp_path, [HELD])
    assert wait.process.returncode == 1, wait.log
    assert "::error::" in wait.log
    assert "auto-apply" in wait.log
    assert "do not start" in wait.log


def test_a_workspace_the_plane_did_not_run_on_this_commit_ends_the_wait_at_once(tmp_path: Path) -> None:
    """A code-only commit the workspace did not run on does not hold the deploy."""
    wait = run_plane_wait(tmp_path, [listing()])
    assert wait.process.returncode == 0, wait.log
    assert "did not run" in wait.log
    assert len([call for call in wait.calls if call.startswith(PER_WORKSPACE)]) == 1


def test_a_failed_apply_ends_the_wait_with_a_warning(tmp_path: Path) -> None:
    """An errored apply ends the wait with a warning rather than blocking the code."""
    wait = run_plane_wait(tmp_path, [listing(check_run("completed", "failure", "Run errored"))])
    assert wait.process.returncode == 0, wait.log
    assert "::warning::" in wait.log
    assert "Run errored" in wait.log


def test_a_plane_that_never_reports_fails_at_the_deadline(tmp_path: Path) -> None:
    """No aggregate check run keeps the wait going until wait-minutes runs out."""
    wait = run_plane_wait(tmp_path, [APPLIED], aggregate=[listing()], timeout_minutes="30")
    assert wait.process.returncode == 1, wait.log
    assert "Waited 30 minutes" in wait.log
    assert "the plane to report on this commit" in wait.log
    assert not [call for call in wait.calls if call.startswith(PER_WORKSPACE)]


def test_a_non_numeric_wait_is_refused(tmp_path: Path) -> None:
    """wait-minutes must be a whole number."""
    wait = run_plane_wait(tmp_path, [APPLIED], timeout_minutes="soon")
    assert wait.process.returncode == 1, wait.log
    assert "whole numbers" in wait.log
    assert not wait.calls


def test_the_check_name_and_workspace_come_from_the_caller() -> None:
    """The public workflow carries no estate value: both names are required inputs."""
    inputs = workflow_inputs()
    assert inputs["plane-check-name"]["required"] is True
    assert inputs["workspace"]["required"] is True
    assert inputs["wait-minutes"]["type"] == "number"
    assert inputs["poll-seconds"]["type"] == "number"


@pytest.mark.parametrize("name", [WORKFLOW_NAME, "lambda-api-deploy.yml"])
def test_every_job_declares_least_privilege_permissions(name: str) -> None:
    """Both workflows bound every job, and only the wait reads check runs."""
    assert document(name)["permissions"] == {"contents": "read"}
    for job_id, job in jobs(name).items():
        permissions = job.get("permissions")
        assert isinstance(permissions, dict), job_id
        assert ("checks" in permissions) == (name == WORKFLOW_NAME), job_id
    assert jobs()[WAIT_JOB]["permissions"] == {"contents": "read", "checks": "read"}
    assert isinstance(jobs()[WAIT_JOB]["timeout-minutes"], int)


def test_the_documented_caller_deploys_only_after_a_successful_wait() -> None:
    """The deploy needs the wait with no if:, so a failed or cancelled wait stops it."""
    caller = readme_caller_jobs()
    wait = caller["plane-apply"]
    deploy = caller["deploy"]
    assert str(wait["uses"]).endswith(f"/{WORKFLOW_NAME}@v3")
    assert "if" not in wait
    assert wait["permissions"] == {"contents": "read", "checks": "read"}
    assert "plane-apply" in deploy["needs"]
    assert "if" not in deploy
    assert "checks" not in deploy["permissions"]


def test_the_readme_documents_the_wait() -> None:
    """The workflow README lists the inputs and why the wait is its own workflow."""
    section = readme_section()
    for name in ("plane-check-name", "workspace", "wait-minutes", "poll-seconds", "runner"):
        assert f"| `{name}` |" in section, name
    assert "PLAT-526" in section
    assert "checks: read" in section
    assert "skipped" in section
