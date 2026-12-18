"""The all-checks-passed gate checks out all-needs-passed shallowly, retries once, and never passes without it.

A five-minute stall in the only checkout once cancelled a gate whose upstream jobs had all
passed, so a green change got a red required check.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
GATE_WORKFLOWS = {
    "ci.yml": "./actions/all-needs-passed",
    "python-ci.yml": "./.python-ci-tooling/actions/all-needs-passed",
    "typescript-ci.yml": "./.typescript-ci-tooling/actions/all-needs-passed",
}
FIRST = "gate-checkout"
RETRY = "gate-checkout-retry"
STEP_TIMEOUT = 3

Step = dict[str, object]


def gate_job(workflow: str) -> dict[str, object]:
    """Return a workflow's all-checks-passed job.

    Args:
        workflow: The file name under .github/workflows.

    Returns:
        The parsed job.
    """
    document = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    job = document["jobs"]["all-checks-passed"]
    assert isinstance(job, dict)
    return job


def gate_steps(workflow: str) -> list[Step]:
    """Return the gate job's steps.

    Args:
        workflow: The file name under .github/workflows.

    Returns:
        The steps in order.
    """
    found = gate_job(workflow)["steps"]
    assert isinstance(found, list)
    return found


def step_by_id(workflow: str, step_id: str) -> Step:
    """Return the gate step with an id.

    Args:
        workflow: The file name under .github/workflows.
        step_id: The step's id.

    Returns:
        The parsed step.
    """
    matches = [step for step in gate_steps(workflow) if step.get("id") == step_id]
    assert len(matches) == 1, (workflow, step_id)
    return matches[0]


def checkout_steps(workflow: str) -> list[Step]:
    """Return every actions/checkout step of the gate job.

    Args:
        workflow: The file name under .github/workflows.

    Returns:
        The checkout steps in order.
    """
    return [step for step in gate_steps(workflow) if str(step.get("uses", "")).startswith("actions/checkout@")]


@pytest.mark.parametrize("workflow", sorted(GATE_WORKFLOWS))
def test_gate_checks_out_only_the_action_shallowly(workflow: str) -> None:
    """Both attempts fetch one commit and only the all-needs-passed directory."""
    attempts = checkout_steps(workflow)
    assert [step.get("id") for step in attempts] == [FIRST, RETRY]
    for step in attempts:
        options = step["with"]
        assert isinstance(options, dict)
        assert options["fetch-depth"] == 1
        assert options["sparse-checkout"] == "actions/all-needs-passed"
        assert options["sparse-checkout-cone-mode"] is True
        assert options["persist-credentials"] is False
    assert attempts[0]["with"] == attempts[1]["with"]


@pytest.mark.parametrize("workflow", sorted(GATE_WORKFLOWS))
def test_each_attempt_has_its_own_timeout_and_cannot_fail_the_job_alone(workflow: str) -> None:
    """A stalled attempt times out and hands over instead of eating the whole job timeout."""
    for step_id in (FIRST, RETRY):
        step = step_by_id(workflow, step_id)
        assert step["timeout-minutes"] == STEP_TIMEOUT
        assert step["continue-on-error"] is True
    assert step_by_id(workflow, FIRST).get("if") is None
    assert step_by_id(workflow, RETRY)["if"] == f"steps.{FIRST}.outcome != 'success'"


@pytest.mark.parametrize("workflow", sorted(GATE_WORKFLOWS))
def test_gate_fails_when_both_attempts_fail(workflow: str) -> None:
    """Without the action the gate fails with its own message, and the gate step never runs."""
    steps = gate_steps(workflow)
    names = [step.get("id") for step in steps]
    retry_index = names.index(RETRY)
    guard = steps[retry_index + 1]
    run = guard.get("run")
    assert guard["if"] == f"steps.{FIRST}.outcome != 'success' && steps.{RETRY}.outcome != 'success'"
    assert guard.get("continue-on-error") is None
    assert isinstance(run, str)
    assert "::error::" in run
    assert run.rstrip().endswith("exit 1")
    gate = steps[-1]
    assert gate["uses"] == GATE_WORKFLOWS[workflow]
    assert gate.get("if") is None
    assert steps.index(gate) > retry_index + 1


@pytest.mark.parametrize("workflow", sorted(GATE_WORKFLOWS))
def test_job_timeout_covers_both_attempts(workflow: str) -> None:
    """The job outlives two timed-out attempts with room for the rest of its steps."""
    timeout = gate_job(workflow)["timeout-minutes"]
    assert isinstance(timeout, int)
    assert timeout >= 2 * STEP_TIMEOUT + 2
