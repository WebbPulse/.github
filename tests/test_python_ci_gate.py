"""python-ci.yml's all-checks-passed job runs the shared all-needs-passed gate."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "python-ci.yml"
GATE_SCRIPT = ROOT / "actions" / "all-needs-passed" / "all_needs_passed.sh"
ACTION_PATH = "./.python-ci-tooling/actions/all-needs-passed"


def load_workflow() -> dict[object, object]:
    """Parse python-ci.yml.

    Returns:
        The workflow mapping, with `on` possibly parsed as the key True.
    """
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return cast("dict[object, object]", loaded)


def call_inputs() -> dict[str, dict[str, object]]:
    """Return the workflow_call inputs of python-ci.yml.

    Returns:
        Each input's name mapped to its definition.
    """
    workflow = load_workflow()
    on = workflow[True] if True in workflow else workflow["on"]
    assert isinstance(on, dict)
    call = on["workflow_call"]
    assert isinstance(call, dict)
    inputs = call["inputs"]
    assert isinstance(inputs, dict)
    return cast("dict[str, dict[str, object]]", inputs)


def gate_steps() -> list[dict[str, object]]:
    """Return the steps of python-ci.yml's all-checks-passed job.

    Returns:
        The job's step mappings in order.
    """
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    gate = jobs["all-checks-passed"]
    assert isinstance(gate, dict)
    steps = gate["steps"]
    assert isinstance(steps, list)
    return [step for step in steps if isinstance(step, dict)]


def step_by_id(step_id: str) -> dict[str, object]:
    """Find a gate step by its id.

    Args:
        step_id: The step's `id`.

    Returns:
        The step mapping.
    """
    for step in gate_steps():
        if step.get("id") == step_id:
            return step
    pytest.fail(f"all-checks-passed has no step with id {step_id}")


def needs(**results: str) -> str:
    """Build the `toJSON(needs)` document for jobs with the given results.

    Args:
        **results: Each job's name mapped to its result.

    Returns:
        The pretty-printed JSON GitHub would pass.
    """
    return json.dumps(
        {job: {"result": result, "outputs": {}} for job, result in results.items()},
        indent=2,
    )


def run_gate(
    tmp_path: Path,
    needs_json: str,
    required_when_changed: str = "",
    changed_areas: str = "",
) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str] | None]:
    """Run the needs step's script, then the shared gate on what it wrote.

    Args:
        tmp_path: A scratch directory for the GITHUB_OUTPUT file.
        needs_json: The value of `toJSON(needs)`.
        required_when_changed: The workflow's required-when-changed input.
        changed_areas: The workflow's changed-areas input.

    Returns:
        The needs step's process, and the gate's process or None when the needs
        step failed.
    """
    script = step_by_id("needs")["run"]
    assert isinstance(script, str)
    github_output = tmp_path / "github_output"
    github_output.write_text("", encoding="utf-8")
    prepared = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script],
        env={
            "PATH": os.environ["PATH"],
            "NEEDS_JSON": needs_json,
            "REQUIRED_WHEN_CHANGED": required_when_changed,
            "CHANGED_AREAS": changed_areas,
            "GITHUB_OUTPUT": str(github_output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    if prepared.returncode != 0:
        return prepared, None
    lines = github_output.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    key, _, value = lines[0].partition("=")
    assert key == "json"
    gate = subprocess.run(  # noqa: S603
        ["/bin/bash", str(GATE_SCRIPT)],
        env={
            "PATH": os.environ["PATH"],
            "GATE_NEEDS_JSON": value,
            "GATE_ALLOW_SKIPPED": "true",
            "GATE_REQUIRED_WHEN_CHANGED": required_when_changed,
            "GATE_CHANGES_JOB": "changes",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return prepared, gate


def errors(result: subprocess.CompletedProcess[str]) -> list[str]:
    """Return the `::error::` lines a process printed.

    Args:
        result: The completed process.

    Returns:
        Each error line in order.
    """
    return [line for line in result.stdout.splitlines() if line.startswith("::error::")]


def test_gate_runs_the_shared_action_with_the_passthrough() -> None:
    """The last step is the shared action, fed the needs document and the rules."""
    steps = gate_steps()
    final = steps[-1]
    assert final["uses"] == ACTION_PATH
    assert final["with"] == {
        "needs-json": "${{ steps.needs.outputs.json }}",
        "required-when-changed": "${{ inputs.required-when-changed }}",
    }
    checkouts = [
        options
        for step in steps
        if isinstance(options := step.get("with"), dict)
        and options.get("sparse-checkout") == "actions/all-needs-passed"
    ]
    assert [options["path"] for options in checkouts] == [".python-ci-tooling", ".python-ci-tooling"]


def test_no_inline_copy_of_the_gate_remains() -> None:
    """No gate step greps the needs JSON for a result itself."""
    for step in gate_steps():
        run = step.get("run")
        assert not (isinstance(run, str) and "grep" in run), step.get("name")


@pytest.mark.parametrize("name", ["required-when-changed", "changed-areas"])
def test_passthrough_inputs_default_to_empty(name: str) -> None:
    """Both new inputs are optional strings that default to empty."""
    definition = call_inputs()[name]
    assert definition["type"] == "string"
    assert definition["required"] is False
    assert definition["default"] == ""


@pytest.mark.parametrize(
    ("results", "passes"),
    [
        ({"lint": "success", "typecheck": "skipped", "shared-tests": "success"}, True),
        ({"lint": "success", "shared-tests": "failure"}, False),
        ({"lint": "cancelled", "shared-tests": "success"}, False),
    ],
)
def test_default_inputs_keep_the_old_gate_behaviour(
    tmp_path: Path, results: dict[str, str], *, passes: bool
) -> None:
    """With no rules, skips pass and failed or cancelled jobs fail, as before."""
    prepared, gate = run_gate(tmp_path, needs(**results))
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    assert gate is not None
    assert (gate.returncode == 0) is passes, gate.stdout + gate.stderr


def test_rule_fails_a_job_skipped_on_a_changed_area(tmp_path: Path) -> None:
    """A mapped job skipped while its area changed fails the gate, naming both."""
    prepared, gate = run_gate(
        tmp_path,
        needs(lint="success", **{"shared-tests": "skipped"}),
        required_when_changed="shared-tests: backend",
        changed_areas=json.dumps({"backend": "true", "frontend": "false"}),
    )
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    assert gate is not None
    assert gate.returncode == 1
    assert errors(gate) == [
        (
            "::error::Upstream job shared-tests was skipped, but area backend changed,"
            " so it had to run."
        )
    ]


def test_rule_passes_a_job_skipped_on_an_unchanged_area(tmp_path: Path) -> None:
    """A mapped job skipped while its area did not change still passes."""
    prepared, gate = run_gate(
        tmp_path,
        needs(lint="success", **{"shared-tests": "skipped"}),
        required_when_changed="shared-tests: backend",
        changed_areas=json.dumps({"backend": "false"}),
    )
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    assert gate is not None
    assert gate.returncode == 0, gate.stdout + gate.stderr


@pytest.mark.parametrize("changed_areas", ["", "[]", "not json"])
def test_rules_without_changed_areas_fail(tmp_path: Path, changed_areas: str) -> None:
    """Rules with no changed-areas object fail rather than passing vacuously."""
    prepared, gate = run_gate(
        tmp_path,
        needs(lint="success"),
        required_when_changed="lint: backend",
        changed_areas=changed_areas,
    )
    assert prepared.returncode == 1
    assert gate is None
    assert "changed-areas" in prepared.stdout
