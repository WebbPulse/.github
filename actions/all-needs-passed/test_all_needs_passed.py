"""The gate script, run against the JSON shape `toJSON(needs)` produces."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "all_needs_passed.sh"


def needs(**results: str) -> str:
    """The `toJSON(needs)` document for jobs with the given results."""
    return json.dumps(
        {job: {"result": result, "outputs": {}} for job, result in results.items()},
        indent=2,
    )


def run(needs_json: str, allow_skipped: str = "true") -> subprocess.CompletedProcess[str]:
    """Run the script with the action's environment, returning the completed process."""
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            "PATH": os.environ["PATH"],
            "GATE_NEEDS_JSON": needs_json,
            "GATE_ALLOW_SKIPPED": allow_skipped,
        },
        capture_output=True,
        text=True,
        check=False,
    )


def errors(result: subprocess.CompletedProcess[str]) -> list[str]:
    """The `::error::` lines the script printed."""
    return [line for line in result.stdout.splitlines() if line.startswith("::error::")]


def test_all_success_passes() -> None:
    """Every job succeeding passes the gate."""
    result = run(needs(lint="success", test="success", build="success"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert errors(result) == []


def test_one_failure_fails_and_names_the_job() -> None:
    """A failed job fails the gate with one error naming it."""
    result = run(needs(lint="success", test="failure", build="success"))
    assert result.returncode == 1
    assert errors(result) == ["::error::Upstream job test finished with result failure."]


def test_one_cancelled_fails_and_names_the_job() -> None:
    """A cancelled job fails the gate with one error naming it."""
    result = run(needs(lint="cancelled", test="success"))
    assert result.returncode == 1
    assert errors(result) == ["::error::Upstream job lint finished with result cancelled."]


def test_every_failed_job_gets_its_own_error() -> None:
    """Each failed or cancelled job is named on its own line."""
    result = run(needs(lint="failure", test="cancelled", build="success", e2e="skipped"))
    assert result.returncode == 1
    assert errors(result) == [
        "::error::Upstream job lint finished with result failure.",
        "::error::Upstream job test finished with result cancelled.",
    ]


def test_all_skipped_passes_when_skips_are_allowed() -> None:
    """Skipped jobs pass under the default allow-skipped."""
    result = run(needs(lint="skipped", test="skipped"), allow_skipped="true")
    assert result.returncode == 0, result.stdout + result.stderr
    assert errors(result) == []


def test_all_skipped_fails_when_skips_are_not_allowed() -> None:
    """With allow-skipped false, every skipped job is named and the gate fails."""
    result = run(needs(lint="skipped", test="skipped"), allow_skipped="false")
    assert result.returncode == 1
    assert errors(result) == [
        "::error::Upstream job lint finished with result skipped.",
        "::error::Upstream job test finished with result skipped.",
    ]


def test_empty_needs_passes() -> None:
    """A gate with no upstream jobs passes."""
    result = run("{}")
    assert result.returncode == 0, result.stdout + result.stderr
    assert errors(result) == []


def test_compact_json_failure_is_still_caught() -> None:
    """The result is read from the field, so JSON without spaces still fails."""
    compact = json.dumps({"test": {"result": "failure", "outputs": {}}}, separators=(",", ":"))
    result = run(compact)
    assert result.returncode == 1
    assert errors(result) == ["::error::Upstream job test finished with result failure."]


@pytest.mark.parametrize("bad", ["", "not json", "[]", '"success"'])
def test_input_that_is_not_an_object_fails(bad: str) -> None:
    """Anything other than a JSON object fails rather than passing vacuously."""
    result = run(bad)
    assert result.returncode == 1
    assert len(errors(result)) == 1


def test_unrecognised_allow_skipped_fails() -> None:
    """allow-skipped accepts only true or false."""
    result = run(needs(lint="success"), allow_skipped="yes")
    assert result.returncode == 1
    assert len(errors(result)) == 1


def test_action_passes_inputs_through_env() -> None:
    """The step reads its inputs from env and never interpolates them into the script."""
    action = yaml.safe_load((HERE / "action.yml").read_text(encoding="utf-8"))
    (step,) = action["runs"]["steps"]
    assert "${{" not in step["run"]
    assert step["env"]["GATE_NEEDS_JSON"] == "${{ inputs.needs-json }}"
    assert step["env"]["GATE_ALLOW_SKIPPED"] == "${{ inputs.allow-skipped }}"
    assert action["inputs"]["needs-json"]["required"] is True
    assert action["inputs"]["allow-skipped"]["default"] == "true"


def test_descriptions_hold_no_expressions() -> None:
    """The runner evaluates expressions in input descriptions, so none may carry one."""
    action = yaml.safe_load((HERE / "action.yml").read_text(encoding="utf-8"))
    descriptions = [action["description"]] + [
        spec["description"] for spec in action["inputs"].values()
    ]
    assert all("${{" not in text for text in descriptions)
