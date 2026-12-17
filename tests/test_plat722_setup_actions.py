"""PLAT-722: the install setup of python-ci.yml and typescript-ci.yml lives in one composite action each."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
CASES = {
    "typescript-ci.yml": (
        "typescript-ci-setup",
        ".typescript-ci-tooling",
        ["typescript-ci", "playwright", "playwright-report", "property-tests", "vitest-shards", "vitest-report"],
    ),
    "python-ci.yml": (
        "python-ci-setup",
        ".python-ci-tooling",
        ["lint", "typecheck", "security", "domain-tests", "shared-tests", "property-tests"],
    ),
}
HOISTED_USES = ("actions/setup-node@", "aws-actions/configure-aws-credentials@")
HOISTED_NAMES = (
    "Enable corepack for pnpm",
    "Validate the CodeArtifact inputs",
    "Resolve the CodeArtifact role",
    "Log in to CodeArtifact for npm",
    "Authenticate the CodeArtifact index for uv",
    "Install dependencies",
    "Activate the project environment",
)


def jobs(workflow: str) -> dict[str, dict[str, object]]:
    """Return a workflow's jobs.

    Args:
        workflow: The file name under .github/workflows.

    Returns:
        The jobs by id.
    """
    document = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document["jobs"]


def action(name: str) -> dict[str, object]:
    """Return a composite action's parsed action.yml.

    Args:
        name: The directory under actions/.

    Returns:
        The parsed action.
    """
    document = yaml.safe_load((ROOT / "actions" / name / "action.yml").read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def setup_calls(workflow: str) -> dict[str, dict[str, object]]:
    """Return the setup action step of each job that calls it.

    Args:
        workflow: The file name under .github/workflows.

    Returns:
        The calling step by job id.
    """
    name, directory, _ = CASES[workflow]
    found: dict[str, dict[str, object]] = {}
    for job_id, job in jobs(workflow).items():
        calls = [step for step in job.get("steps", []) if step.get("uses") == f"./{directory}/actions/{name}"]
        assert len(calls) <= 1, job_id
        if calls:
            found[job_id] = calls[0]
    return found


@pytest.mark.parametrize("workflow", CASES)
def test_every_installing_job_calls_the_setup_action(workflow: str) -> None:
    """The jobs that installed the project inline now call the one setup action."""
    assert sorted(setup_calls(workflow)) == sorted(CASES[workflow][2])


@pytest.mark.parametrize("workflow", CASES)
def test_no_install_setup_is_left_inline(workflow: str) -> None:
    """No job repeats a step the setup action owns."""
    for job_id, job in jobs(workflow).items():
        for step in job.get("steps", []):
            assert not str(step.get("uses", "")).startswith(HOISTED_USES), job_id
            assert step.get("name") not in HOISTED_NAMES, job_id


@pytest.mark.parametrize("workflow", CASES)
def test_every_call_passes_the_same_declared_inputs(workflow: str) -> None:
    """Each job passes the same values, every one declared, every required one present."""
    name = CASES[workflow][0]
    declared = action(name)["inputs"]
    assert isinstance(declared, dict)
    passed = [step["with"] for step in setup_calls(workflow).values()]
    assert all(entry == passed[0] for entry in passed)
    assert set(passed[0]) <= set(declared)
    required = {key for key, spec in declared.items() if spec.get("required")}
    assert required <= set(passed[0])
    assert passed[0]["role-to-assume"] == "${{ secrets.role-to-assume }}"
    assert passed[0]["codeartifact-read-role-arn"] == "${{ vars.CODEARTIFACT_READ_ROLE_ARN }}"


@pytest.mark.parametrize("workflow", CASES)
def test_setup_runs_from_the_tooling_checkout_after_the_repository(workflow: str) -> None:
    """The repository is checked out, then the tooling at the resolved ref, then the setup runs."""
    name, directory, _ = CASES[workflow]
    for job_id in setup_calls(workflow):
        steps = jobs(workflow)[job_id]["steps"]
        names = [step.get("name") for step in steps]
        checkout = steps[names.index("Check out the CI tooling")]
        options = checkout["with"]
        assert options["repository"] == "WebbPulse/.github"
        assert options["ref"] == "${{ steps.tooling-ref.outputs.ref }}"
        assert options["path"] == directory
        assert options["sparse-checkout-cone-mode"] is False
        sparse = str(options["sparse-checkout"]).split()
        assert sparse[0] == f"/actions/{name}/"
        order = [
            names.index("Check out the repository"),
            names.index("Resolve the tooling ref"),
            names.index("Check out the CI tooling"),
            next(index for index, step in enumerate(steps) if str(step.get("uses", "")).endswith(f"/actions/{name}")),
        ]
        assert order == sorted(order), job_id


@pytest.mark.parametrize("workflow", CASES)
def test_every_checked_out_tool_leaves_the_workspace(workflow: str) -> None:
    """Only the setup action stays in the workspace; every tool is moved to the runner temp."""
    directory = CASES[workflow][1]
    for job_id in setup_calls(workflow):
        steps = jobs(workflow)[job_id]["steps"]
        checkout = next(step for step in steps if step.get("name") == "Check out the CI tooling")
        tools = [
            entry.strip("/").split("/")[1]
            for entry in str(checkout["with"]["sparse-checkout"]).split()
            if entry.startswith("/tools/")
        ]
        moves = "\n".join(
            str(step.get("run", "")) for step in steps if str(step.get("name", "")).startswith("Move the ")
        )
        for tool in tools:
            assert f'mv {directory}/tools/{tool} "$RUNNER_TEMP/{tool}"' in moves, (job_id, tool)
        for step in steps:
            if str(step.get("name", "")).startswith("Move the "):
                assert "if" not in step, job_id
                assert "rm -rf" not in str(step["run"]), job_id


@pytest.mark.parametrize("name", ["python-ci-setup", "typescript-ci-setup"])
def test_setup_action_runs_in_the_working_directory(name: str) -> None:
    """Composite run steps ignore the job's defaults, so each one sets the directory itself."""
    document = action(name)
    runs = document["runs"]
    assert runs["using"] == "composite"
    for step in runs["steps"]:
        if "run" in step:
            assert step["shell"] == "bash", step["name"]
            assert step["working-directory"] == "${{ inputs.working-directory }}", step["name"]


@pytest.mark.parametrize("name", ["python-ci-setup", "typescript-ci-setup"])
def test_setup_action_reads_only_its_declared_inputs(name: str) -> None:
    """Every inputs reference is declared, and the secrets and vars contexts are never read."""
    path = ROOT / "actions" / name / "action.yml"
    text = path.read_text(encoding="utf-8")
    declared = set(action(name)["inputs"])
    used = set(re.findall(r"inputs\.([A-Za-z0-9_-]+)", text))
    assert used <= declared
    assert "secrets." not in text
    assert "vars." not in text


def test_typescript_setup_enables_corepack_before_the_pnpm_cache() -> None:
    """corepack puts pnpm on PATH before setup-node caches it."""
    names = [step["name"] for step in action("typescript-ci-setup")["runs"]["steps"]]
    assert names.index("Enable corepack for pnpm") < names.index("Set up Node.js")
    assert names[-1] == "Install dependencies"


def test_python_setup_activates_the_environment_last() -> None:
    """The install runs, then the project's .venv goes on PATH for every later job step."""
    names = [step["name"] for step in action("python-ci-setup")["runs"]["steps"]]
    assert names[0] == "Set up uv"
    assert names[-2:] == ["Install dependencies", "Activate the project environment"]
