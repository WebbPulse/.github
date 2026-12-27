"""PLAT-709: callers can drop the inner summary job and the separate affected-domains job."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
SUMMARY_WORKFLOWS = ("python-ci.yml", "typescript-ci.yml")


def typed_workflow(name: str) -> dict[str, object]:
    """Return a parsed workflow with YAML scalars typed.

    Args:
        name: The file name under .github/workflows.

    Returns:
        The parsed workflow.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def inputs_of(name: str) -> dict[str, dict[str, object]]:
    """Return a reusable workflow's workflow_call inputs.

    Args:
        name: The file name under .github/workflows.

    Returns:
        The inputs by name.
    """
    return typed_workflow(name)[True]["workflow_call"]["inputs"]


def discover_step(name: str) -> dict[str, object]:
    """Return one step of python-ci's discover job by name.

    Args:
        name: The step name.

    Returns:
        The step mapping.
    """
    steps = typed_workflow("python-ci.yml")["jobs"]["discover"]["steps"]
    return next(step for step in steps if step.get("name") == name)


def run_input_check(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the discover job's input check script with the given step environment.

    Args:
        env: The step's env values as GitHub would render them.

    Returns:
        The finished process.
    """
    script = str(discover_step("Check the input combinations")["run"])
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script],  # noqa: S607
        env={"PATH": os.environ["PATH"], "TEST_GROUPS": "domains", "PYTEST_SHARDS": "", "RUN_SHARED": "true", **env},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("name", SUMMARY_WORKFLOWS)
def test_summary_job_input_defaults_to_the_v3_behaviour(name: str) -> None:
    """summary-job is a boolean that defaults to running the inner summary."""
    spec = inputs_of(name)["summary-job"]
    assert spec["type"] == "boolean"
    assert spec["default"] is True
    assert spec["required"] is False


@pytest.mark.parametrize("name", SUMMARY_WORKFLOWS)
def test_inner_summary_runs_only_when_asked_and_keeps_its_name(name: str) -> None:
    """The inner gate keeps its name and always() and is skipped only by summary-job false."""
    job = typed_workflow(name)["jobs"]["all-checks-passed"]
    assert job["name"] == "all-checks-passed"
    assert job["if"] == "always() && inputs.summary-job"


@pytest.mark.parametrize(
    ("env", "message"),
    [
        (
            {
                "SUMMARY_JOB": "false",
                "REQUIRED_WHEN_CHANGED": "lint: backend",
                "AFFECTED_DOMAINS": "false",
                "DOMAINS_FILTER": "",
            },
            "required-when-changed",
        ),
        (
            {"SUMMARY_JOB": "true", "REQUIRED_WHEN_CHANGED": "", "AFFECTED_DOMAINS": "true", "DOMAINS_FILTER": '["a"]'},
            "leave domains-filter empty",
        ),
    ],
)
def test_input_check_rejects_combinations_that_lose_a_gate(env: dict[str, str], message: str) -> None:
    """A caller cannot drop the inner gate while asking it to enforce required-when-changed, nor pass two filters."""
    result = run_input_check(env)
    assert result.returncode == 1
    assert message in result.stdout


@pytest.mark.parametrize(
    "env",
    [
        {"SUMMARY_JOB": "false", "REQUIRED_WHEN_CHANGED": "", "AFFECTED_DOMAINS": "true", "DOMAINS_FILTER": ""},
        {
            "SUMMARY_JOB": "true",
            "REQUIRED_WHEN_CHANGED": "lint: backend",
            "AFFECTED_DOMAINS": "false",
            "DOMAINS_FILTER": '["a"]',
        },
        {"SUMMARY_JOB": "false", "REQUIRED_WHEN_CHANGED": "  \n", "AFFECTED_DOMAINS": "false", "DOMAINS_FILTER": " "},
    ],
)
def test_input_check_accepts_the_supported_combinations(env: dict[str, str]) -> None:
    """The product shape and the v3 shapes pass the check."""
    assert run_input_check(env).returncode == 0


def test_input_check_runs_first_in_discover() -> None:
    """The check fails the run before any checkout or install."""
    steps = typed_workflow("python-ci.yml")["jobs"]["discover"]["steps"]
    assert steps[0]["name"] == "Check the input combinations"


def test_affected_domains_input_defaults_off() -> None:
    """affected-domains is a boolean that defaults to the caller resolving domains itself."""
    spec = inputs_of("python-ci.yml")["affected-domains"]
    assert spec["type"] == "boolean"
    assert spec["default"] is False


def test_discover_works_out_affected_domains_like_the_product_job() -> None:
    """discover runs actions/affected-domains with the inputs every product's affected job used."""
    step = discover_step("Work out the affected domains")
    assert step["id"] == "affected"
    assert step["if"] == "inputs.affected-domains"
    assert step["uses"] == "./.python-ci-shard-tooling/actions/affected-domains"
    assert step["with"] == {
        "working-directory": "${{ inputs.working-directory }}",
        "base-from-event": "${{ github.event_name == 'push' && 'false' || 'true' }}",
        "head": "${{ github.sha }}",
        "mode": "ci",
    }


def test_discover_runs_every_domain_on_push() -> None:
    """A push leaves the base unknown so staging and main pushes run the whole suite and record every duration."""
    step = discover_step("Work out the affected domains")
    expression = step["with"]["base-from-event"]
    assert expression.startswith("${{ github.event_name == 'push' && 'false'")
    assert expression.endswith("|| 'true' }}")


def test_discover_fetches_history_only_for_affected_domains() -> None:
    """A full clone is needed to diff against the base, and only then."""
    checkout = discover_step("Check out the repository")
    assert checkout["with"]["fetch-depth"] == "${{ inputs.affected-domains && '0' || '1' }}"


def test_discover_tooling_carries_the_affected_domains_action() -> None:
    """The tooling checkout runs for either feature and includes both tools."""
    condition = "(inputs.pytest-shards != '' || inputs.pytest-shard-target-seconds != '') || inputs.affected-domains"
    names = [step["name"] for step in typed_workflow("python-ci.yml")["jobs"]["discover"]["steps"]]
    resolve = names.index("Resolve the tooling ref")
    assert names[resolve + 1] == "Check out the discover tooling"
    assert names[resolve + 2] == "Work out the affected domains"
    assert names[resolve + 3] == "Move the discover tooling out of the workspace"
    assert names.index("Discover the test domains") > resolve + 3
    for name in (
        "Resolve the tooling ref",
        "Check out the discover tooling",
        "Move the discover tooling out of the workspace",
    ):
        assert discover_step(name)["if"] == condition
    checkout = discover_step("Check out the discover tooling")["with"]
    assert str(checkout["sparse-checkout"]).split() == ["/tools/pytest-shards/", "/actions/affected-domains/"]
    assert checkout["sparse-checkout-cone-mode"] is False


def test_affected_domains_feed_the_filter_and_the_shared_shard() -> None:
    """The resolved domains replace domains-filter and the shared flag gates the shared shard."""
    domains = next(
        step for step in typed_workflow("python-ci.yml")["jobs"]["discover"]["steps"] if step.get("id") == "domains"
    )
    assert domains["env"]["DOMAINS_FILTER"] == (
        "${{ inputs.affected-domains && steps.affected.outputs.domains || inputs.domains-filter }}"
    )
    jobs = typed_workflow("python-ci.yml")["jobs"]
    assert jobs["discover"]["outputs"]["run-shared"] == (
        "${{ inputs.affected-domains && steps.affected.outputs.shared || 'true' }}"
    )
    assert jobs["shared-tests"]["if"] == "inputs.run-shared && needs.discover.outputs.run-shared == 'true'"


def test_repo_ci_exercises_a_caller_without_the_inner_summary() -> None:
    """This repository's CI runs one typescript-ci caller with summary-job false, gated by its own summary."""
    jobs = typed_workflow("ci.yml")["jobs"]
    assert jobs["typescript-ci-shards"]["with"]["summary-job"] is False
    assert "typescript-ci-shards" in jobs["all-checks-passed"]["needs"]


@pytest.mark.parametrize("step_name", ["Combine the shard coverage data", "Gate the combined coverage"])
def test_coverage_gate_treats_an_affected_domains_run_as_partial(step_name: str) -> None:
    """A run narrowed by affected-domains gates coverage as advisory, as a caller-side filter did."""
    steps = typed_workflow("python-ci.yml")["jobs"]["coverage-gate"]["steps"]
    step = next(entry for entry in steps if entry.get("name") == step_name)
    assert step["env"]["PARTIAL_RUN"] == (
        "${{ inputs.domains-filter != '' || !inputs.run-shared || inputs.affected-domains }}"
    )
