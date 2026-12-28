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


def main_job(name: str) -> dict[str, object]:
    """Return the one job of a shared workflow that does its work, beside the wait for a staging turn.

    Args:
        name: The workflow file name.

    Returns:
        The job mapping.
    """
    jobs = workflow(name)["jobs"]
    assert isinstance(jobs, dict)
    working = [job for job_id, job in jobs.items() if job_id != "staging-turn"]
    assert len(working) == 1
    job = working[0]
    assert isinstance(job, dict)
    return job


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_every_script_the_workflow_runs_ships_in_its_sparse_checkout(name: str) -> None:
    """Each tooling script path the steps run exists under the checked-out tools directory."""
    directory, checkout_path = TOOLS[name]
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    sparse = [
        step["with"]["sparse-checkout"]
        for step in main_job(name)["steps"]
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
    job = main_job(name)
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


def test_the_zip_stamps_the_commit_by_default() -> None:
    """The build step passes github.sha as --commit-sha unless stamp-commit is turned off."""
    assert inputs_of("python-lambda-zip.yml")["stamp-commit"]["default"] is True
    steps = [step for job in workflow("python-lambda-zip.yml")["jobs"].values() for step in job["steps"]]
    build = next(step for step in steps if step.get("id") == "build")
    assert build["env"]["COMMIT_SHA"] == "${{ inputs.stamp-commit && github.sha || '' }}"
    assert '"--commit-sha=${COMMIT_SHA}"' in build["run"]


def test_every_image_build_gets_the_commit_as_a_build_arg() -> None:
    """Every docker build in the shared workflows passes DEPLOY_COMMIT_SHA, before the caller's own build-args."""
    builds: list[tuple[str, str]] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for job in (workflow(path.name).get("jobs") or {}).values():
            for step in job.get("steps", []):
                if str(step.get("uses", "")).startswith("docker/build-push-action@"):
                    builds.append((path.name, step["with"]["build-args"]))
            assert "docker build" not in "\n".join(str(step.get("run", "")) for step in job.get("steps", []))
    assert [name for name, _ in builds] == ["container-image.yml"]
    for _, value in builds:
        assert value.splitlines()[:2] == ["DEPLOY_COMMIT_SHA=${{ github.sha }}", "${{ inputs.build-args }}"]


def test_lambda_domains_builds_its_images_through_container_image() -> None:
    """lambda-domains-deploy builds through container-image.yml, so its images carry the stamp too."""
    jobs = workflow("lambda-domains-deploy.yml")["jobs"]
    assert any(job.get("uses") == "./.github/workflows/container-image.yml" for job in jobs.values())


def test_lambda_image_deploy_builds_no_image() -> None:
    """lambda-image-deploy only points functions at images built elsewhere, so it needs no build arg of its own."""
    text = (WORKFLOWS / "lambda-image-deploy.yml").read_text(encoding="utf-8")
    assert "build-push-action" not in text
    assert "docker build" not in text
