"""Invariants every shared workflow in .github/workflows must hold."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
FLOCI_DIGEST = "sha256:e97cd0c1dc2aa14e7697fb5ef5018404c4d6345169dbd276315f0bed2c7b0520"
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


def typescript_ci_steps() -> list[dict[str, object]]:
    """Return the steps of typescript-ci.yml's main job.

    Returns:
        The job's step mappings in order.
    """
    workflow = parse((WORKFLOWS / "typescript-ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["typescript-ci"]
    assert isinstance(job, dict)
    return load_steps(job)


def test_typescript_ci_installs_madge_from_a_hashed_lockfile() -> None:
    """The madge dependency tree comes from the tools/madge lockfile, not npx."""
    runs = [str(step.get("run", "")) for step in typescript_ci_steps()]
    assert not any("npx" in run and "madge" in run for run in runs)
    assert any('npm ci --prefix "$RUNNER_TEMP/madge"' in run for run in runs)
    lock = json.loads(
        (ROOT / "tools" / "madge" / "package-lock.json").read_text(encoding="utf-8")
    )
    packages = lock["packages"]
    assert packages["node_modules/madge"]["version"] == "8.0.0"
    assert all(
        entry.get("integrity", "").startswith("sha512-")
        for name, entry in packages.items()
        if name
    )


def test_ci_runs_the_circular_imports_check_on_the_fixture() -> None:
    """CI exercises the madge install on the pnpm caller fixture."""
    jobs = parse((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["typescript-ci-pnpm"]
    assert isinstance(job, dict)
    inputs = job["with"]
    assert isinstance(inputs, dict)
    assert inputs["circular-imports-path"] == "src/"
    assert any((FIXTURE / "src").glob("*.ts"))


def start_floci_script() -> str:
    """Return the Python program e2e-local.yml's Start floci step runs.

    Returns:
        The heredoc body, dedented.
    """
    workflow = parse((WORKFLOWS / "e2e-local.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        for step in load_steps(job):
            if step.get("name") == "Start floci":
                run = str(step["run"])
                body = run.split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]
                return textwrap.dedent(body)
    message = "e2e-local.yml has no Start floci step"
    raise AssertionError(message)


@pytest.mark.parametrize(
    ("image", "status", "annotation"),
    [
        (f"floci/floci:2.2.0@{FLOCI_DIGEST}", 0, None),
        (f"floci/floci@{FLOCI_DIGEST}", 0, None),
        ("floci/floci:2.2.0", 0, "::warning::"),
        ("floci/floci:2.2.0@sha256:abc", 1, "::error::"),
        ("floci/floci:latest", 1, "::error::"),
        ("floci/floci", 1, "::error::"),
    ],
)
def test_floci_image_wants_a_digest_and_warns_on_a_bare_tag(
    tmp_path: Path, image: str, status: int, annotation: str | None
) -> None:
    """Digests run quietly, exact tags still run with a warning, the rest fail."""
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    docker.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "FLOCI_IMAGE": image,
        "FLOCI_PORT": "4566",
        "FLOCI_SERVICES_JSON": "{}",
    }
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", start_floci_script()],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == status
    if annotation is None:
        assert "::" not in result.stdout
    else:
        assert annotation in result.stdout
