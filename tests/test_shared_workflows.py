"""Invariants every shared workflow in .github/workflows must hold."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pnpm-caller"


def load_steps(job: dict[str, object]) -> list[dict[str, object]]:
    """Return a job's steps, or an empty list for a reusable-workflow call.

    Args:
        job: One job mapping from a parsed workflow.

    Returns:
        The job's step mappings in order.
    """
    steps = job.get("steps")
    if not isinstance(steps, list):
        return []
    return [step for step in steps if isinstance(step, dict)]


def may_cache_pnpm(step: dict[str, object]) -> bool:
    """Say whether a step is setup-node with a cache that is or may resolve to pnpm.

    Args:
        step: One step mapping.

    Returns:
        True for setup-node whose cache input is pnpm or an expression.
    """
    uses = step.get("uses")
    if not isinstance(uses, str) or not uses.startswith("actions/setup-node@"):
        return False
    inputs = step.get("with")
    if not isinstance(inputs, dict):
        return False
    cache = inputs.get("cache")
    return isinstance(cache, str) and (cache == "pnpm" or "${{" in cache)


def provides_pnpm(step: dict[str, object]) -> bool:
    """Say whether a step puts pnpm on PATH.

    Args:
        step: One step mapping.

    Returns:
        True when the step runs corepack enable or uses pnpm/action-setup.
    """
    run = step.get("run")
    uses = step.get("uses")
    return (isinstance(run, str) and "corepack enable" in run) or (
        isinstance(uses, str) and uses.startswith("pnpm/action-setup@")
    )


def pnpm_cache_ordering_problems(workflow: dict[str, object]) -> list[str]:
    """List jobs whose setup-node may cache pnpm before anything installs pnpm.

    Args:
        workflow: A parsed workflow document.

    Returns:
        One "job: step" entry per offending setup-node step.
    """
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return []
    problems: list[str] = []
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            continue
        has_pnpm = False
        for step in load_steps(job):
            if may_cache_pnpm(step) and not has_pnpm:
                problems.append(f"{job_id}: {step.get('name', step.get('uses'))}")
            has_pnpm = has_pnpm or provides_pnpm(step)
    return problems


def parse(text: str) -> dict[str, object]:
    """Parse workflow YAML into a mapping.

    Args:
        text: The workflow source.

    Returns:
        The parsed document.
    """
    document = yaml.safe_load(text)
    assert isinstance(document, dict)
    return document


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name)
def test_pnpm_is_installed_before_setup_node_caches_it(path: Path) -> None:
    """Every setup-node that may cache pnpm runs after a step that installs pnpm."""
    assert pnpm_cache_ordering_problems(parse(path.read_text(encoding="utf-8"))) == []


def test_ordering_check_flags_setup_node_before_corepack() -> None:
    """The check reports the PLAT-301 regression: corepack enabled only at install."""
    workflow = parse(
        """\
jobs:
  build:
    steps:
      - name: Set up Node.js
        uses: actions/setup-node@abc
        with:
          cache: ${{ inputs.package-manager }}
      - name: Install
        run: corepack enable && pnpm install --frozen-lockfile
"""
    )
    assert pnpm_cache_ordering_problems(workflow) == ["build: Set up Node.js"]


def test_ordering_check_ignores_npm_cache() -> None:
    """A literal npm cache needs no pnpm on PATH."""
    workflow = parse(
        """\
jobs:
  build:
    steps:
      - uses: actions/setup-node@abc
        with:
          cache: npm
"""
    )
    assert pnpm_cache_ordering_problems(workflow) == []


def test_ci_runs_typescript_ci_with_a_pnpm_caller() -> None:
    """Run typescript-ci.yml in this repository's CI as a pnpm caller on the fixture."""
    jobs = parse((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    assert isinstance(jobs, dict)
    callers = [
        job.get("with")
        for job in jobs.values()
        if isinstance(job, dict)
        and job.get("uses") == "./.github/workflows/typescript-ci.yml"
    ]
    assert any(
        isinstance(inputs, dict)
        and inputs.get("package-manager") == "pnpm"
        and inputs.get("working-directory") == "tests/fixtures/pnpm-caller"
        for inputs in callers
    )
    assert (FIXTURE / "pnpm-lock.yaml").is_file()


def test_typescript_ci_audits_pnpm_callers_with_pnpm() -> None:
    """The audit step runs pnpm audit when package-manager is pnpm."""
    workflow = parse((WORKFLOWS / "typescript-ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["typescript-ci"]
    assert isinstance(job, dict)
    audit = next(
        step
        for step in load_steps(job)
        if step.get("name") == "Audit dependencies for vulnerabilities"
    )
    run = audit["run"]
    assert isinstance(run, str)
    assert "pnpm audit --audit-level" in run
