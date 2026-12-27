"""PLAT-711: python-ci can run a small suite as one test job."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "python-ci.yml"
CHECK_DEFAULTS = {
    "SUMMARY_JOB": "true",
    "REQUIRED_WHEN_CHANGED": "",
    "AFFECTED_DOMAINS": "false",
    "DOMAINS_FILTER": "",
    "TEST_GROUPS": "domains",
    "PYTEST_SHARDS": "",
    "RUN_SHARED": "true",
}


def jobs() -> dict[str, dict[str, object]]:
    """Return python-ci.yml's jobs.

    Returns:
        The jobs by id.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document["jobs"]


def step(job: str, name: str) -> dict[str, object]:
    """Return one step of a python-ci job by name.

    Args:
        job: The job id.
        name: The step name.

    Returns:
        The step mapping.
    """
    return next(entry for entry in jobs()[job]["steps"] if entry.get("name") == name)


def run_bash(script: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run a step's bash script the way the runner does.

    Args:
        script: The step's run script.
        env: Extra environment for the step.
        cwd: The working directory.

    Returns:
        The finished process.
    """
    return subprocess.run(  # noqa: S603
        ["bash", "-c", script],  # noqa: S607
        env={"PATH": os.environ["PATH"], **env},
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def outputs(path: Path) -> dict[str, str]:
    """Parse a GITHUB_OUTPUT file of key=value lines.

    Args:
        path: The output file.

    Returns:
        The values by key.
    """
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)


def project(tmp_path: Path) -> Path:
    """Build a project with two test domains and a shared test.

    Args:
        tmp_path: A fresh directory.

    Returns:
        The project directory.
    """
    for relative in ("tests/domains/billing/test_billing.py", "tests/domains/users/test_users.py", "tests/test_app.py"):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")
    return tmp_path


def discover(tmp_path: Path, test_groups: str) -> dict[str, str]:
    """Run the discover job's domain step in a sample project.

    Args:
        tmp_path: A fresh directory.
        test_groups: The test-groups input.

    Returns:
        The step's outputs.
    """
    root = project(tmp_path)
    output = tmp_path / "output"
    output.touch()
    script = str(step("discover", "Discover the test domains")["run"])
    result = run_bash(script, {"DOMAINS_FILTER": "", "TEST_GROUPS": test_groups, "GITHUB_OUTPUT": str(output)}, root)
    assert result.returncode == 0, result.stderr
    return outputs(output)


def pytest_paths(tmp_path: Path, test_groups: str) -> list[str]:
    """Run the shared job's path selection in a sample project.

    Args:
        tmp_path: A fresh directory.
        test_groups: The test-groups input.

    Returns:
        The pytest arguments the step would pass.
    """
    root = project(tmp_path)
    script = str(step("shared-tests", "Pytest for everything outside the domain directories")["run"])
    selection = script[script.index("python3 - <<'PY'\n") : script.index("\nPY\n") + 4]
    result = run_bash(selection, {"TEST_GROUPS": test_groups}, root)
    assert result.returncode == 0, result.stderr
    return shlex.split(result.stdout)


def test_test_groups_defaults_to_one_job_per_domain() -> None:
    """test-groups is a string that defaults to the current matrix."""
    spec = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]["workflow_call"]["inputs"]["test-groups"]
    assert spec["type"] == "string"
    assert spec["default"] == "domains"
    assert spec["required"] is False


def test_default_discovery_keeps_the_domain_matrix(tmp_path: Path) -> None:
    """Without the input, every domain gets a job and the shared job skips the domain tree."""
    found = discover(tmp_path, "domains")
    assert found["has-domains"] == "true"
    assert json.loads(found["domains"]) == ["billing", "users"]
    assert '"label":"shared"' in found["shared-shards"]


def test_single_discovery_runs_one_job(tmp_path: Path) -> None:
    """test-groups single plans no domain jobs and one shared job labelled all."""
    found = discover(tmp_path, "single")
    assert found["has-domains"] == "false"
    assert found["domain-shards"] == "[]"
    assert found["shared-shards"] == '[{"domain":"all","shard":1,"shards":1,"label":"all","title":"all"}]'
    assert json.loads(found["domains"]) == ["billing", "users"]


def test_default_shared_job_ignores_the_domain_tree(tmp_path: Path) -> None:
    """The shared job leaves domain tests to the domain jobs."""
    assert pytest_paths(tmp_path, "domains") == ["tests", "--ignore=tests/domains"]


def test_single_job_runs_the_whole_test_root(tmp_path: Path) -> None:
    """The one job collects the domain tests too."""
    assert pytest_paths(tmp_path, "single") == ["tests"]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"TEST_GROUPS": "single", "PYTEST_SHARDS": '{"shared": 2}'}, "pytest-shards"),
        ({"TEST_GROUPS": "single", "SHARD_TARGET": "180"}, "pytest-shard-target-seconds"),
        ({"TEST_GROUPS": "single", "DOMAINS_FILTER": '["billing"]'}, "domains-filter or affected-domains"),
        ({"TEST_GROUPS": "single", "AFFECTED_DOMAINS": "true"}, "domains-filter or affected-domains"),
        ({"TEST_GROUPS": "single", "RUN_SHARED": "false"}, "would run no tests"),
        ({"TEST_GROUPS": "each"}, "must be domains or single"),
    ],
)
def test_input_check_rejects_single_with_a_narrowing_input(overrides: dict[str, str], message: str) -> None:
    """A single run never silently runs fewer tests than the whole suite."""
    script = str(step("discover", "Check the input combinations")["run"])
    result = run_bash(script, {**CHECK_DEFAULTS, **overrides}, ROOT)
    assert result.returncode == 1
    assert message in result.stdout


@pytest.mark.parametrize("test_groups", ["domains", "single"])
def test_input_check_accepts_both_groupings(test_groups: str) -> None:
    """Both groupings pass with the other inputs at their defaults."""
    script = str(step("discover", "Check the input combinations")["run"])
    assert run_bash(script, {**CHECK_DEFAULTS, "TEST_GROUPS": test_groups}, ROOT).returncode == 0


def test_both_steps_read_the_input() -> None:
    """The discover and shared pytest steps receive test-groups."""
    domains = next(entry for entry in jobs()["discover"]["steps"] if entry.get("id") == "domains")
    assert domains["env"]["TEST_GROUPS"] == "${{ inputs.test-groups }}"
    shared = step("shared-tests", "Pytest for everything outside the domain directories")
    assert shared["env"]["TEST_GROUPS"] == "${{ inputs.test-groups }}"
    assert step("discover", "Check the input combinations")["env"]["TEST_GROUPS"] == "${{ inputs.test-groups }}"
