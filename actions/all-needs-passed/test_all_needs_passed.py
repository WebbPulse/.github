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


def with_changes(
    areas: dict[str, bool], result: str = "success", **results: str
) -> str:
    """The `toJSON(needs)` document for a path-filter `changes` job plus jobs with the given results."""
    document = {
        job: {"result": outcome, "outputs": {}} for job, outcome in results.items()
    }
    document["changes"] = {
        "result": result,
        "outputs": {
            area: "true" if changed else "false" for area, changed in areas.items()
        },
    }
    return json.dumps(document, indent=2)


def run(
    needs_json: str,
    allow_skipped: str = "true",
    required_when_changed: str = "",
    changes_job: str = "changes",
) -> subprocess.CompletedProcess[str]:
    """Run the script with the action's environment, returning the completed process."""
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            "PATH": os.environ["PATH"],
            "GATE_NEEDS_JSON": needs_json,
            "GATE_ALLOW_SKIPPED": allow_skipped,
            "GATE_REQUIRED_WHEN_CHANGED": required_when_changed,
            "GATE_CHANGES_JOB": changes_job,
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
    assert errors(result) == [
        "::error::Upstream job test finished with result failure."
    ]


def test_one_cancelled_fails_and_names_the_job() -> None:
    """A cancelled job fails the gate with one error naming it."""
    result = run(needs(lint="cancelled", test="success"))
    assert result.returncode == 1
    assert errors(result) == [
        "::error::Upstream job lint finished with result cancelled."
    ]


def test_every_failed_job_gets_its_own_error() -> None:
    """Each failed or cancelled job is named on its own line."""
    result = run(
        needs(lint="failure", test="cancelled", build="success", e2e="skipped")
    )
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
    compact = json.dumps(
        {"test": {"result": "failure", "outputs": {}}}, separators=(",", ":")
    )
    result = run(compact)
    assert result.returncode == 1
    assert errors(result) == [
        "::error::Upstream job test finished with result failure."
    ]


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


RULES = """
backend: backend
frontend: frontend
e2e-local: backend, frontend
"""


@pytest.mark.parametrize(
    ("changed", "result", "passes"),
    [
        (True, "success", True),
        (True, "skipped", False),
        (True, "failure", False),
        (False, "skipped", True),
        (False, "success", True),
        (False, "failure", False),
    ],
)
def test_changed_and_skipped_matrix(changed: bool, result: str, passes: bool) -> None:
    """A mapped job must run when its area changed; a skip passes only when it did not."""
    document = with_changes(
        {"backend": changed, "frontend": False},
        backend=result,
        frontend="skipped",
        **{"e2e-local": "success" if changed else "skipped"},
    )
    outcome = run(document, required_when_changed=RULES)
    assert (outcome.returncode == 0) is passes, outcome.stdout + outcome.stderr


def test_skipped_changed_job_names_the_job_and_area() -> None:
    """The error says which job skipped and which changed area required it."""
    document = with_changes(
        {"backend": True, "frontend": False}, backend="skipped", frontend="skipped"
    )
    outcome = run(
        document, required_when_changed="backend: backend\nfrontend: frontend"
    )
    assert outcome.returncode == 1
    assert errors(outcome) == [
        "::error::Upstream job backend was skipped, but area backend changed, so it had to run."
    ]


def test_job_on_several_areas_is_required_when_any_changed() -> None:
    """A job mapped to several areas must run when any one of them changed."""
    document = with_changes(
        {"backend": False, "frontend": True},
        frontend="success",
        **{"e2e-local": "skipped"},
    )
    outcome = run(document, required_when_changed="e2e-local: backend, frontend")
    assert outcome.returncode == 1
    assert errors(outcome) == [
        "::error::Upstream job e2e-local was skipped, but area frontend changed, so it had to run."
    ]


def test_docs_only_change_passes_with_every_area_job_skipped() -> None:
    """A change outside every area skips every area job, and the gate stays green."""
    document = with_changes(
        {"backend": False, "frontend": False},
        backend="skipped",
        frontend="skipped",
        **{"e2e-local": "skipped", "workflow-lint": "success"},
    )
    outcome = run(document, required_when_changed=RULES)
    assert outcome.returncode == 0, outcome.stdout + outcome.stderr
    assert errors(outcome) == []


def test_skipped_changed_job_gets_one_error_when_skips_are_not_allowed() -> None:
    """With allow-skipped false a required skip is still reported once, with its area."""
    document = with_changes({"backend": True}, backend="skipped")
    outcome = run(
        document, allow_skipped="false", required_when_changed="backend: backend"
    )
    assert errors(outcome) == [
        "::error::Upstream job backend was skipped, but area backend changed, so it had to run."
    ]


def test_custom_changes_job_name() -> None:
    """changes-job names the job whose outputs hold the areas."""
    document = json.dumps(
        {
            "paths": {"result": "success", "outputs": {"api": "true"}},
            "api": {"result": "skipped", "outputs": {}},
        }
    )
    outcome = run(document, required_when_changed="api: api", changes_job="paths")
    assert outcome.returncode == 1
    assert errors(outcome) == [
        "::error::Upstream job api was skipped, but area api changed, so it had to run."
    ]


@pytest.mark.parametrize("changes_result", ["failure", "skipped", "cancelled"])
def test_unknown_areas_fail_when_changes_did_not_succeed(changes_result: str) -> None:
    """If the path filter did not succeed, which areas changed is unknown and the gate fails."""
    document = with_changes(
        {"backend": False}, result=changes_result, backend="skipped"
    )
    outcome = run(document, required_when_changed="backend: backend")
    assert outcome.returncode == 1
    assert (
        f"::error::changes finished with result {changes_result}, so which areas changed is unknown."
        in errors(outcome)
    )


def test_missing_changes_job_fails() -> None:
    """Rules without the changes job in needs cannot be evaluated, so the gate fails."""
    outcome = run(needs(backend="skipped"), required_when_changed="backend: backend")
    assert outcome.returncode == 1
    assert errors(outcome) == [
        "::error::required-when-changed is set, but changes is not in needs, so no area can be read."
    ]


def test_rule_for_a_job_not_in_needs_fails() -> None:
    """A rule naming a job the gate does not need is a configuration error."""
    document = with_changes({"backend": True}, backend="success")
    outcome = run(document, required_when_changed="backend: backend\napi: backend")
    assert outcome.returncode == 1
    assert errors(outcome) == [
        "::error::required-when-changed names job api, which is not in needs."
    ]


def test_rule_for_an_unknown_area_fails() -> None:
    """A rule naming an area the path filter does not output is a typo, not a pass."""
    document = with_changes({"backend": True}, backend="success")
    outcome = run(document, required_when_changed="backend: backnd")
    assert outcome.returncode == 1
    assert errors(outcome) == [
        "::error::required-when-changed maps backend to area backnd, which is not an output of changes."
    ]


def test_malformed_rule_fails() -> None:
    """A line that is not job: area fails rather than being ignored."""
    document = with_changes({"backend": True}, backend="success")
    outcome = run(document, required_when_changed="backend")
    assert outcome.returncode == 1
    assert errors(outcome) == [
        '::error::required-when-changed line "backend" is not in the form job: area[, area].'
    ]


def test_empty_rules_keep_the_old_behaviour() -> None:
    """Without rules a skipped job passes even when its area changed."""
    document = with_changes({"backend": True}, backend="skipped")
    outcome = run(document)
    assert outcome.returncode == 0, outcome.stdout + outcome.stderr


def test_action_passes_inputs_through_env() -> None:
    """The step reads its inputs from env and never interpolates them into the script."""
    action = yaml.safe_load((HERE / "action.yml").read_text(encoding="utf-8"))
    (step,) = action["runs"]["steps"]
    assert "${{" not in step["run"]
    assert step["env"]["GATE_NEEDS_JSON"] == "${{ inputs.needs-json }}"
    assert step["env"]["GATE_ALLOW_SKIPPED"] == "${{ inputs.allow-skipped }}"
    assert (
        step["env"]["GATE_REQUIRED_WHEN_CHANGED"]
        == "${{ inputs.required-when-changed }}"
    )
    assert step["env"]["GATE_CHANGES_JOB"] == "${{ inputs.changes-job }}"
    assert action["inputs"]["required-when-changed"]["default"] == ""
    assert action["inputs"]["changes-job"]["default"] == "changes"
    assert action["inputs"]["needs-json"]["required"] is True
    assert action["inputs"]["allow-skipped"]["default"] == "true"


def test_descriptions_hold_no_expressions() -> None:
    """The runner evaluates expressions in input descriptions, so none may carry one."""
    action = yaml.safe_load((HERE / "action.yml").read_text(encoding="utf-8"))
    descriptions = [action["description"]] + [
        spec["description"] for spec in action["inputs"].values()
    ]
    assert all("${{" not in text for text in descriptions)
