"""PLAT-933: every level below a reusable workflow resolves at the commit the caller pinned."""

from __future__ import annotations

import re
from pathlib import Path
from typing import cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW_NAMES = sorted(path.name for path in WORKFLOWS.glob("*.yml"))
TOOLING_REF_OUTPUT = "${{ steps.tooling-ref.outputs.ref }}"
TOOLING_REF_SOURCE = "inputs.tooling-ref || job.workflow_sha"
REMOTE_SELF_REFERENCE = re.compile(r"""^\s*(?:-\s+)?uses:\s*["']?WebbPulse/\.github/""", re.MULTILINE)


def load_jobs(name: str) -> dict[str, dict[str, object]]:
    """Load the jobs of one workflow under .github/workflows.

    Args:
        name: The workflow file name.

    Returns:
        The workflow's jobs keyed by job id.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    jobs = document.get("jobs") or {}
    assert isinstance(jobs, dict)
    return jobs


def job_steps(job: dict[str, object]) -> list[dict[str, object]]:
    """Return a job's steps, or none for a job that calls a reusable workflow.

    Args:
        job: One job definition.

    Returns:
        The job's steps.
    """
    steps = job.get("steps") or []
    assert isinstance(steps, list)
    return [step for step in steps if isinstance(step, dict)]


def is_reusable(name: str) -> bool:
    """Tell whether a workflow under .github/workflows can be called by other repositories.

    Args:
        name: The workflow file name.

    Returns:
        True when the workflow declares a workflow_call trigger.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    triggers = document.get(True, document.get("on"))
    return isinstance(triggers, dict) and "workflow_call" in triggers


@pytest.mark.parametrize("name", WORKFLOW_NAMES)
def test_no_workflow_calls_this_repository_by_a_remote_ref(name: str) -> None:
    """Nested workflows and actions of this repository are never named by a moving ref."""
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    assert REMOTE_SELF_REFERENCE.findall(text) == []


@pytest.mark.parametrize("name", WORKFLOW_NAMES)
def test_nested_reusable_workflows_are_called_by_local_path(name: str) -> None:
    """A job that calls another workflow of this repository names it by local path."""
    for job_id, job in load_jobs(name).items():
        uses = job.get("uses")
        if uses is None:
            continue
        assert isinstance(uses, str)
        assert uses.startswith("./.github/workflows/"), f"{name}:{job_id} calls {uses}"
        assert "@" not in uses, f"{name}:{job_id} calls {uses}"


@pytest.mark.parametrize("name", WORKFLOW_NAMES)
def test_tooling_checkouts_follow_the_resolved_tooling_ref(name: str) -> None:
    """Every checkout of this repository's tooling reads the resolved commit, never a tag."""
    for job_id, job in load_jobs(name).items():
        resolved = {TOOLING_REF_OUTPUT} | {
            f"${{{{ steps.{step['id']}.outputs.ref }}}}"
            for step in job_steps(job)
            if "id" in step and TOOLING_REF_SOURCE in str(cast("dict[str, object]", step.get("env") or {}).get("TOOLING_REF", ""))
        }
        for step in job_steps(job):
            options = step.get("with")
            if not isinstance(options, dict) or options.get("repository") != "WebbPulse/.github":
                continue
            assert options.get("ref") in resolved, f"{name}:{job_id} {step.get('name')}"


@pytest.mark.parametrize("name", WORKFLOW_NAMES)
def test_local_actions_of_this_repository_come_from_a_tooling_checkout(name: str) -> None:
    """A step running one of this repository's actions runs it out of a pinned tooling checkout."""
    for job_id, job in load_jobs(name).items():
        steps = job_steps(job)
        checkout_paths = {
            str(options["path"]).removeprefix("./")
            for step in steps
            if isinstance(options := step.get("with"), dict)
            and options.get("repository") == "WebbPulse/.github"
            and "path" in options
        }
        for step in steps:
            uses = step.get("uses")
            if not isinstance(uses, str) or not uses.startswith("./"):
                continue
            if uses.startswith("./actions/"):
                assert not is_reusable(name), f"{name}:{job_id} reads {uses} from the caller's checkout"
                continue
            if "/actions/" not in uses:
                continue
            prefix = uses.removeprefix("./").split("/actions/", 1)[0]
            assert prefix in checkout_paths, f"{name}:{job_id} {uses}"


def test_mutation_tooling_ref_defaults_to_the_called_workflow_commit() -> None:
    """mutation.yml no longer defaults its tooling to the moving v3 tag."""
    document = yaml.safe_load((WORKFLOWS / "mutation.yml").read_text(encoding="utf-8"))
    triggers = document[True]
    tooling_ref = triggers["workflow_call"]["inputs"]["tooling-ref"]
    assert tooling_ref["default"] == ""
    assert "job.workflow_sha" in tooling_ref["description"]
