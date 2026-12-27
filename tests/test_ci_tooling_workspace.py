"""CI tooling checked out into the workspace is out of it before any caller command runs.

A caller's repo-wide format check, lint, type check or test glob would otherwise see the
checked-out ``action.yml`` files. Jobs that install through a local setup action move the
directory to ``$RUNNER_TEMP`` and put it back as their last step, because the runner reloads
a local composite action's ``action.yml`` from the workspace to run its nested post steps.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
TOOLING_PATH = re.compile(r"^\.[a-z-]+-tooling$")
SETUP_USES = re.compile(r"^\./(\.[a-z-]+-tooling)/actions/[a-z-]+-ci-setup$")
CASES = {
    "e2e-local.yml": {"e2e-local"},
    "typescript-ci.yml": {
        "typescript-ci",
        "playwright",
        "playwright-report",
        "property-tests",
        "vitest-plan",
        "vitest-shards",
        "vitest-report",
        "affected-tests-report",
        "all-checks-passed",
    },
    "python-ci.yml": {
        "discover",
        "lint",
        "typecheck",
        "security",
        "domain-tests",
        "shared-tests",
        "test-durations",
        "coverage-gate",
        "property-tests",
        "all-checks-passed",
    },
}
SETUP_JOBS = {
    "typescript-ci.yml": CASES["typescript-ci.yml"] - {"all-checks-passed", "vitest-plan", "affected-tests-report"},
    "python-ci.yml": {"lint", "typecheck", "security", "domain-tests", "shared-tests", "property-tests"},
}

Step = dict[str, object]


def jobs(workflow: str) -> dict[str, dict[str, object]]:
    """Return a workflow's jobs.

    Args:
        workflow: The file name under .github/workflows.

    Returns:
        The jobs by id.
    """
    document = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    found = document["jobs"]
    assert isinstance(found, dict)
    return found


def steps(job: dict[str, object]) -> list[Step]:
    """Return a job's steps.

    Args:
        job: The parsed job.

    Returns:
        The steps in order, or an empty list for a job that calls a reusable workflow.
    """
    found = job.get("steps", [])
    assert isinstance(found, list)
    return found


def tooling_checkout(step: Step) -> str | None:
    """Return the workspace path a step checks the tooling out into.

    Args:
        step: The parsed step.

    Returns:
        The path when the step is an actions/checkout into a dot-prefixed tooling directory, else None.
    """
    uses = step.get("uses")
    options = step.get("with")
    if not isinstance(uses, str) or not uses.startswith("actions/checkout@") or not isinstance(options, dict):
        return None
    path = options.get("path")
    if isinstance(path, str) and TOOLING_PATH.match(path):
        return path
    return None


def references(step: Step, path: str, checkout_ids: set[str]) -> bool:
    """Tell whether a step reads, fetches or guards the tooling directory.

    Args:
        step: The parsed step.
        path: The tooling directory.
        checkout_ids: The ids of the job's steps that check the tooling out.

    Returns:
        True when the step's uses or run names the directory, it checks the directory out
        again, or its condition reads the outcome of a tooling checkout.
    """
    if tooling_checkout(step) == path:
        return True
    condition = step.get("if")
    if isinstance(condition, str) and any(f"steps.{step_id}." in condition for step_id in checkout_ids):
        return True
    return any(isinstance(step.get(key), str) and path in str(step[key]) for key in ("uses", "run"))


def clears(step: Step, path: str) -> bool:
    """Tell whether a step takes the tooling directory out of the workspace.

    Args:
        step: The parsed step.
        path: The tooling directory.

    Returns:
        True when the step's run deletes the directory or moves it whole somewhere else.
    """
    run = step.get("run")
    return isinstance(run, str) and re.search(rf"\b(rm -rf|mv) {re.escape(path)}(\s|$)", run) is not None


def unguarded_steps(workflow: str) -> dict[str, list[str]]:
    """Find steps that run while tooling sits in the workspace without needing it.

    Args:
        workflow: The file name under .github/workflows.

    Returns:
        For each job that checks tooling out, the names of steps after the checkout that neither
        reference nor clear the directory and come before the step that clears it.
    """
    found: dict[str, list[str]] = {}
    for job_id, job in jobs(workflow).items():
        job_steps = steps(job)
        for index, step in enumerate(job_steps):
            path = tooling_checkout(step)
            if path is None:
                continue
            offenders = found.setdefault(job_id, [])
            checkout_ids = {str(other["id"]) for other in job_steps if "id" in other and tooling_checkout(other) == path}
            for later in job_steps[index + 1 :]:
                if clears(later, path):
                    break
                if not references(later, path, checkout_ids):
                    offenders.append(str(later.get("name", later.get("uses", later.get("run")))))
    return found


def setup_index(job_steps: list[Step]) -> tuple[int, str] | None:
    """Find the step that runs a local setup action from the tooling directory.

    Args:
        job_steps: The job's steps in order.

    Returns:
        The step's index and the tooling directory, or None when the job has no such step.
    """
    for index, step in enumerate(job_steps):
        uses = step.get("uses")
        match = SETUP_USES.match(uses) if isinstance(uses, str) else None
        if match:
            return index, match.group(1)
    return None


@pytest.mark.parametrize("workflow", sorted(CASES))
def test_every_expected_job_checks_tooling_out(workflow: str) -> None:
    """The parser sees the tooling checkout in each job that has one, so the guard is not vacuous."""
    assert set(unguarded_steps(workflow)) == CASES[workflow]


@pytest.mark.parametrize("workflow", sorted(CASES))
def test_tooling_is_cleared_before_any_step_that_does_not_need_it(workflow: str) -> None:
    """Every step after a tooling checkout either uses the tooling or runs after it is cleared."""
    assert {job: names for job, names in unguarded_steps(workflow).items() if names} == {}


@pytest.mark.parametrize("workflow", sorted(SETUP_JOBS))
def test_setup_jobs_move_the_tooling_out_right_after_the_setup_action(workflow: str) -> None:
    """The step after the setup action moves the directory whole to the runner's temp directory."""
    seen: set[str] = set()
    for job_id, job in jobs(workflow).items():
        job_steps = steps(job)
        found = setup_index(job_steps)
        if found is None:
            continue
        seen.add(job_id)
        index, path = found
        move = job_steps[index + 1]
        assert move.get("if") is None, job_id
        assert move.get("working-directory") == "${{ github.workspace }}", job_id
        assert move.get("run") == f'mv {path} "$RUNNER_TEMP/{path[1:]}-action"', job_id
    assert seen == SETUP_JOBS[workflow]


@pytest.mark.parametrize("workflow", sorted(SETUP_JOBS))
def test_setup_jobs_put_the_tooling_back_as_their_last_step(workflow: str) -> None:
    """The runner reloads the local action for its post steps, so the last step always restores it."""
    for job_id in SETUP_JOBS[workflow]:
        job_steps = steps(jobs(workflow)[job_id])
        found = setup_index(job_steps)
        assert found is not None, job_id
        index, path = found
        restore = job_steps[-1]
        run = restore.get("run")
        assert restore.get("if") == "always()", job_id
        assert restore.get("working-directory") == "${{ github.workspace }}", job_id
        assert isinstance(run, str), job_id
        assert f'if [ -d "$RUNNER_TEMP/{path[1:]}-action" ]; then' in run, job_id
        assert f'mv "$RUNNER_TEMP/{path[1:]}-action" {path}' in run, job_id
        between = job_steps[index + 2 : -1]
        assert not any(references(step, path, set()) for step in between), job_id
