"""The coverage gate in python-ci.yml and typescript-ci.yml, and the script behind it."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
GATE = ROOT / "tools" / "coverage-gate"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "coverage-gate"
PROJECT = FIXTURES / "project"


def workflow(name: str) -> dict[str, object]:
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
        The inputs by name.
    """
    triggers = workflow(name)[True]
    assert isinstance(triggers, dict)
    return triggers["workflow_call"]["inputs"]


def jobs_of(name: str) -> dict[str, dict[str, object]]:
    """Return the jobs of a shared workflow.

    Args:
        name: The workflow file name.

    Returns:
        The jobs by id.
    """
    jobs = workflow(name)["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def step(job: dict[str, object], name: str) -> dict[str, object]:
    """Find a job's step by name.

    Args:
        job: The job.
        name: The step name.

    Returns:
        The step.
    """
    steps = job["steps"]
    assert isinstance(steps, list)
    matches = [entry for entry in steps if entry.get("name") == name]
    assert len(matches) == 1, name
    return matches[0]


def run_gate(*arguments: str, summary: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run coverage_gate.py.

    Args:
        arguments: The command line after the script path.
        summary: The job summary file, or None to leave GITHUB_STEP_SUMMARY unset.

    Returns:
        The completed process.
    """
    environment = {key: value for key, value in os.environ.items() if key != "GITHUB_STEP_SUMMARY"}
    if summary is not None:
        environment["GITHUB_STEP_SUMMARY"] = str(summary)
    return subprocess.run(  # noqa: S603
        [sys.executable, str(GATE / "coverage_gate.py"), *arguments],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("min_lines", "min_branches", "passes"),
    [
        ("79.99", "", True),
        ("80", "", True),
        ("80.0001", "", False),
        ("", "75", True),
        ("", "75.5", False),
        ("80", "75", True),
        ("80", "76", False),
        ("0", "0", True),
        ("100", "", False),
    ],
)
def test_python_gate_passes_at_or_above_and_fails_below(
    min_lines: str, min_branches: str, passes: bool
) -> None:
    """80/100 lines and 30/40 branches pass a threshold they meet and fail one they miss."""
    result = run_gate(
        "--format",
        "python",
        "--report",
        str(FIXTURES / "python-coverage.json"),
        "--min-lines",
        min_lines,
        "--min-branches",
        min_branches,
    )
    assert (result.returncode == 0) is passes, result.stdout
    assert ("::error::" in result.stdout) is not passes


@pytest.mark.parametrize(
    ("report", "min_lines", "min_branches", "passes"),
    [
        ("vitest-summary", "90", "75", True),
        ("vitest-summary", "90.1", "", False),
        ("vitest-summary", "", "76", False),
        ("vitest-final", "66.66", "33.33", True),
        ("vitest-final", "66.67", "", False),
        ("vitest-final", "", "33.34", False),
    ],
)
def test_vitest_gate_reads_the_summary_or_the_final_report(
    report: str, min_lines: str, min_branches: str, passes: bool
) -> None:
    """The summary gives 9/10 and 3/4; the istanbul final report gives 2/3 and 1/3."""
    result = run_gate(
        "--format",
        "vitest",
        "--report",
        str(FIXTURES / report),
        "--min-lines",
        min_lines,
        "--min-branches",
        min_branches,
    )
    assert (result.returncode == 0) is passes, result.stdout


def test_gate_writes_a_summary_table_of_the_totals(tmp_path: Path) -> None:
    """The job summary carries both totals, the minimum and the verdict."""
    summary = tmp_path / "summary.md"
    result = run_gate(
        "--format",
        "python",
        "--report",
        str(FIXTURES / "python-coverage.json"),
        "--min-lines",
        "90",
        "--title",
        "Python coverage",
        summary=summary,
    )
    assert result.returncode == 1
    text = summary.read_text(encoding="utf-8")
    assert "## Python coverage" in text
    assert "| Lines | 80 | 100 | 80.00% | 90% | fail |" in text
    assert "| Branches | 30 | 40 | 75.00% | not set | - |" in text
    assert "::error::lines coverage 80.00% (80/100) is below the 90% minimum" in result.stdout


def test_advisory_run_reports_a_miss_without_failing(tmp_path: Path) -> None:
    """A partial run notes the miss in the log and the summary but exits 0."""
    summary = tmp_path / "summary.md"
    result = run_gate(
        "--format",
        "python",
        "--report",
        str(FIXTURES / "python-coverage.json"),
        "--min-lines",
        "90",
        "--advisory",
        summary=summary,
    )
    assert result.returncode == 0
    assert "::notice::lines coverage" in result.stdout
    assert "::error::" not in result.stdout
    assert "below, not enforced" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("value", ["abc", "-1", "100.5", "nan", "inf"])
def test_gate_rejects_a_threshold_outside_0_to_100(value: str) -> None:
    """A threshold that is not a percentage fails with an error naming the input."""
    result = run_gate(
        "--format",
        "python",
        "--report",
        str(FIXTURES / "python-coverage.json"),
        "--min-lines",
        value,
    )
    assert result.returncode == 1
    assert "::error::coverage_min_lines must be a percentage" in result.stdout


def test_vitest_gate_fails_without_a_report(tmp_path: Path) -> None:
    """Gating with no coverage output is an error, not a silent pass."""
    result = run_gate("--format", "vitest", "--report", str(tmp_path), "--min-lines", "1")
    assert result.returncode == 1
    assert "neither coverage-summary.json nor coverage-final.json" in result.stdout


@pytest.mark.parametrize("name", ["python-ci.yml", "typescript-ci.yml"])
def test_coverage_inputs_default_to_off(name: str) -> None:
    """Both thresholds are optional strings that default to empty, so the gate is off."""
    inputs = inputs_of(name)
    for key in ("coverage_min_lines", "coverage_min_branches"):
        assert inputs[key]["type"] == "string"
        assert inputs[key]["required"] is False
        assert inputs[key]["default"] == ""
        assert "percentage" in str(inputs[key]["description"])


def test_python_shards_write_coverage_data_only_when_the_gate_is_on() -> None:
    """Each shard names its data file and adds --cov-branch only under a threshold."""
    jobs = jobs_of("python-ci.yml")
    for job_id, pytest_step in (
        ("domain-tests", "Pytest for this domain"),
        ("shared-tests", "Pytest for everything outside the domain directories"),
    ):
        entry = step(jobs[job_id], pytest_step)
        environment = entry["env"]
        assert isinstance(environment, dict)
        assert "inputs.coverage_min_lines != ''" in environment["COVERAGE_FILE"]
        assert "coverage-{0}.data" in environment["COVERAGE_FILE"]
        assert environment["COV_BRANCH"] == (
            "${{ inputs.coverage_min_branches != '' && '--cov-branch' || '' }}"
        )
        assert "${COV_BRANCH:-}" in str(entry["run"])
        upload = step(jobs[job_id], "Upload the coverage report")
        assert "coverage-${{ matrix.label }}.data" in str(upload["with"]["path"])


def test_python_coverage_gate_job_is_bounded_and_gated() -> None:
    """The gate job runs only under a threshold and after every shard passed, and blocks the gate."""
    jobs = jobs_of("python-ci.yml")
    job = jobs["coverage-gate"]
    assert job["needs"] == ["domain-tests", "shared-tests"]
    condition = str(job["if"])
    assert "always()" in condition
    assert "inputs.coverage_min_lines != '' || inputs.coverage_min_branches != ''" in condition
    assert "!contains(needs.*.result, 'failure')" in condition
    assert "!contains(needs.*.result, 'cancelled')" in condition
    assert job["permissions"] == {"contents": "read"}
    assert isinstance(job["timeout-minutes"], int)
    install = step(job, "Install coverage.py from its hashed lockfile")
    assert "--require-hashes" in str(install["run"])
    assert "coverage-gate" in jobs["all-checks-passed"]["needs"]


def test_typescript_gate_runs_after_the_unit_tests_only_when_set() -> None:
    """The Vitest gate step follows the unit tests and is skipped without a threshold."""
    job = jobs_of("typescript-ci.yml")["typescript-ci"]
    names = [entry.get("name") for entry in job["steps"]]
    unit = names.index("Unit tests")
    assert names[unit + 1] == "Gate the unit test coverage"
    condition = str(step(job, "Gate the unit test coverage")["if"])
    assert "steps.unit.outcome == 'success'" in condition
    assert "inputs.test-command != ''" in condition
    assert "inputs.coverage_min_lines != '' || inputs.coverage_min_branches != ''" in condition


def test_typescript_tooling_checkout_fetches_the_gate_with_the_setup_action() -> None:
    """One tooling checkout serves the setup action, madge and the gate, and madge installs only for its check."""
    job = jobs_of("typescript-ci.yml")["typescript-ci"]
    checkout = step(job, "Check out the CI tooling")
    assert "if" not in checkout
    assert str(checkout["with"]["sparse-checkout"]).split() == [
        "/actions/typescript-ci-setup/",
        "/tools/madge/",
        "/tools/coverage-gate/",
        "/tools/test-shards/",
        "/tools/affected-tests/",
    ]
    assert checkout["with"]["sparse-checkout-cone-mode"] is False
    move = step(job, "Move the check tooling out of the workspace")
    assert "if" not in move
    assert 'mv .typescript-ci-tooling/tools/coverage-gate "$RUNNER_TEMP/coverage-gate"' in str(move["run"])
    install = step(job, "Install madge from its lockfile")
    assert "inputs.circular-imports-path != ''" in str(install["if"])


def run_shard(tmp_path: Path, shard: str, call: str, environment: dict[str, str]) -> Path:
    """Measure one test shard of the fixture project with branch coverage.

    Args:
        tmp_path: A scratch directory.
        shard: The shard's name.
        call: The Python statement the shard runs against the `app` package.
        environment: The process environment.

    Returns:
        The shard's coverage data file.
    """
    shards = tmp_path / "runner" / "coverage-shards"
    shards.mkdir(parents=True, exist_ok=True)
    data = shards / f"coverage-{shard}.data"
    driver = tmp_path / f"shard_{shard}.py"
    driver.write_text(f"import app\n\napp.{call}\n", encoding="utf-8")
    subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "coverage",
            "run",
            "--branch",
            "--source=app",
            f"--data-file={data}",
            str(driver),
        ],
        cwd=PROJECT,
        env={**environment, "PYTHONPATH": str(PROJECT)},
        check=True,
        capture_output=True,
    )
    return data


@pytest.fixture
def gate_environment(tmp_path: Path) -> dict[str, str]:
    """Lay out a runner temp directory with the gate tool and a `python` on the PATH.

    Args:
        tmp_path: A scratch directory.

    Returns:
        The environment the workflow steps run with.
    """
    pytest.importorskip("coverage")
    runner = tmp_path / "runner"
    runner.mkdir()
    shutil.copytree(GATE, runner / "coverage-gate")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    wrapper = binaries / "python"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return {
        **os.environ,
        "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "RUNNER_TEMP": str(runner),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "PARTIAL_RUN": "false",
    }


def run_workflow_step(
    name: str, environment: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one step of python-ci.yml's coverage-gate job in the fixture project.

    Args:
        name: The step name.
        environment: The process environment, holding the step's env values.

    Returns:
        The completed process.
    """
    script = str(step(jobs_of("python-ci.yml")["coverage-gate"], name)["run"])
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script],
        cwd=PROJECT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("min_lines", "min_branches", "passes"),
    [
        ("75", "75", True),
        ("75.01", "", False),
        ("", "75.01", False),
    ],
)
def test_python_gate_combines_every_shard_before_gating(
    tmp_path: Path,
    gate_environment: dict[str, str],
    min_lines: str,
    min_branches: str,
    passes: bool,
) -> None:
    """Two shards reach 4/8 and 5/8 lines alone; the gate sees their union, 6/8 and 3/4."""
    run_shard(tmp_path, "negative", "sign(-1)", gate_environment)
    run_shard(tmp_path, "zero", "sign(0)", gate_environment)
    combined = run_workflow_step("Combine the shard coverage data", gate_environment)
    assert combined.returncode == 0, combined.stdout + combined.stderr
    assert "combined=true" in Path(gate_environment["GITHUB_OUTPUT"]).read_text(encoding="utf-8")
    gated = run_workflow_step(
        "Gate the combined coverage",
        {**gate_environment, "MIN_LINES": min_lines, "MIN_BRANCHES": min_branches},
    )
    assert (gated.returncode == 0) is passes, gated.stdout + gated.stderr
    summary = Path(gate_environment["GITHUB_STEP_SUMMARY"]).read_text(encoding="utf-8")
    assert "| Lines | 6 | 8 | 75.00% |" in summary
    assert "| Branches | 3 | 4 | 75.00% |" in summary


@pytest.mark.parametrize(("partial", "passes"), [("true", True), ("false", False)])
def test_python_gate_without_shards_fails_only_on_a_full_run(
    gate_environment: dict[str, str], partial: str, passes: bool
) -> None:
    """No shard data is fine when no shard was meant to run, and an error otherwise."""
    combined = run_workflow_step(
        "Combine the shard coverage data", {**gate_environment, "PARTIAL_RUN": partial}
    )
    assert (combined.returncode == 0) is passes, combined.stdout + combined.stderr
