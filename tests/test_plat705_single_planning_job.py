"""PLAT-705: python-ci plans its tests in one job, so the test matrix waits on one runner start."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "python-ci.yml"
PLANNING_JOB = "discover"
TEST_JOBS = ("domain-tests", "shared-tests")
NEEDS_OUTPUT = re.compile(r"needs\.([A-Za-z0-9_-]+)\.outputs\.([A-Za-z0-9_-]+)")


def jobs() -> dict[str, dict[str, object]]:
    """Return python-ci's jobs by id.

    Returns:
        The parsed jobs mapping.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    found = document["jobs"]
    assert isinstance(found, dict)
    return found


def needs_of(job: dict[str, object]) -> list[str]:
    """Return a job's needs as a list.

    Args:
        job: One parsed job.

    Returns:
        The job ids it needs, empty when it needs none.
    """
    needs = job.get("needs", [])
    if isinstance(needs, str):
        return [needs]
    assert isinstance(needs, list)
    return [str(name) for name in needs]


def steps_of(job: dict[str, object]) -> list[dict[str, object]]:
    """Return a job's steps.

    Args:
        job: One parsed job.

    Returns:
        The job's steps.
    """
    steps = job["steps"]
    assert isinstance(steps, list)
    return steps


def test_test_matrices_wait_on_the_planning_job_alone() -> None:
    """Each test job needs only the planning job and takes its matrix from its outputs."""
    graph = jobs()
    for name in TEST_JOBS:
        job = graph[name]
        assert needs_of(job) == [PLANNING_JOB]
        strategy = job["strategy"]
        assert isinstance(strategy, dict)
        matrix = strategy["matrix"]
        assert isinstance(matrix, dict)
        assert f"needs.{PLANNING_JOB}.outputs." in str(matrix["include"])


def test_planning_job_is_the_only_job_with_outputs() -> None:
    """No second planning job feeds the tests: every needs output read comes from discover."""
    graph = jobs()
    with_outputs = [name for name, job in graph.items() if job.get("outputs")]
    assert with_outputs == [PLANNING_JOB]
    declared = graph[PLANNING_JOB]["outputs"]
    assert isinstance(declared, dict)
    references = set(NEEDS_OUTPUT.findall(WORKFLOW.read_text(encoding="utf-8")))
    assert references
    for job_id, output in references:
        assert job_id == PLANNING_JOB
        assert output in declared


def test_planning_job_needs_nothing_and_sets_up_once() -> None:
    """The planning job starts at once, with one checkout of the caller and one Python setup."""
    job = jobs()[PLANNING_JOB]
    assert needs_of(job) == []
    steps = steps_of(job)
    uses = [str(step.get("uses", "")) for step in steps]
    caller_checkouts = [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/checkout@")
        and "repository" not in (step.get("with") or {})
    ]
    assert len(caller_checkouts) == 1
    assert sum(entry.startswith("actions/setup-python@") for entry in uses) == 1
    assert not any(entry.startswith("astral-sh/setup-uv@") for entry in uses)
