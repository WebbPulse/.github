"""The python-lambda-zip.yml and lambda-api-deploy.yml reusable workflows and their tools."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
TOOLS = {
    "python-lambda-zip.yml": ("tools/python-lambda-zip", ".lambda-zip-tooling"),
    "lambda-api-deploy.yml": ("tools/lambda-api-deploy", ".lambda-api-deploy-tooling"),
}
TOOLING_JOBS = {"python-lambda-zip.yml": "build", "lambda-api-deploy.yml": "deploy"}


def workflow(name: str) -> dict[object, object]:
    """Load a shared workflow.

    Args:
        name: The workflow file name under .github/workflows.

    Returns:
        The parsed workflow.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def inputs_of(name: str) -> dict[str, dict[str, object]]:
    """Return the workflow_call inputs of a shared workflow.

    Args:
        name: The workflow file name.

    Returns:
        Each input's definition keyed by its name.
    """
    document = workflow(name)
    on = document[True] if True in document else document["on"]
    assert isinstance(on, dict)
    inputs = on["workflow_call"]["inputs"]
    assert isinstance(inputs, dict)
    return inputs


def only_job(name: str) -> dict[str, object]:
    """Return the job of a shared workflow that runs its tooling.

    Args:
        name: The workflow file name.

    Returns:
        The job mapping.
    """
    jobs = workflow(name)["jobs"]
    assert isinstance(jobs, dict)
    job = jobs[TOOLING_JOBS[name]]
    assert isinstance(job, dict)
    return job


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_every_script_the_workflow_runs_ships_in_its_sparse_checkout(name: str) -> None:
    """Each tooling script path the steps run exists under the checked-out tools directory."""
    directory, checkout_path = TOOLS[name]
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    sparse = [
        step["with"]["sparse-checkout"]
        for step in only_job(name)["steps"]
        if isinstance(step, dict)
        and isinstance(step.get("with"), dict)
        and step["with"].get("repository") == "WebbPulse/.github"
    ]
    assert sparse == [directory]
    scripts = set(re.findall(rf"{re.escape(checkout_path)}/(\S+\.py)", text))
    assert scripts
    for script in scripts:
        assert script.startswith(f"{directory}/")
        assert (ROOT / script).is_file(), script


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_the_job_is_bounded_least_privilege_and_serialised(name: str) -> None:
    """The job has a timeout, only the OIDC and read scopes, and a non-cancelling concurrency group."""
    job = only_job(name)
    timeout = job["timeout-minutes"]
    if isinstance(timeout, str):
        match = re.fullmatch(r"\$\{\{ inputs\.([a-z-]+) \}\}", timeout)
        assert match is not None, timeout
        declaration = inputs_of(name)[match.group(1)]
        assert declaration["type"] == "number"
        assert isinstance(declaration["default"], int)
    else:
        assert isinstance(timeout, int)
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    concurrency = job["concurrency"]
    assert isinstance(concurrency, dict)
    assert "inputs.environment" in str(concurrency["group"])
    assert concurrency["cancel-in-progress"] is False
    if name == "lambda-api-deploy.yml":
        assert "permissions" not in workflow(name)
    else:
        assert workflow(name)["permissions"] == {"contents": "read"}


def test_the_zip_defaults_to_arm64_with_precompiled_bytecode() -> None:
    """The estate standard: an arm64 runner and wheels, and shipped bytecode."""
    inputs = inputs_of("python-lambda-zip.yml")
    assert inputs["runner"]["default"] == "ubuntu-24.04-arm"
    assert str(inputs["python-platform"]["default"]).startswith("aarch64-")
    assert inputs["compile-bytecode"]["default"] is True
    assert inputs["import-check"]["default"] is True


def test_the_zip_outputs_feed_the_deploy_inputs() -> None:
    """Every zip output the deploy consumes keeps the name the deploy input expects."""
    document = workflow("python-lambda-zip.yml")
    on = document[True] if True in document else document["on"]
    assert isinstance(on, dict)
    outputs = on["workflow_call"]["outputs"]
    deploy = inputs_of("lambda-api-deploy.yml")
    for name in ("s3-bucket", "s3-key", "s3-object-version", "source-code-hash"):
        assert name in outputs
        assert name in deploy
