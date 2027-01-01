"""The property test job in python-ci.yml and typescript-ci.yml, and the tooling behind it."""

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
TOOLING = ROOT / "tools" / "property-tests"
SHA = "0123abcd" + "e" * 32
PROPERTY_INPUTS = (
    "property_tests",
    "property_tests_profile",
    "property_tests_seed",
)
PASSING = '''
import pytest
from hypothesis import given, strategies as st


@pytest.mark.property
@given(st.integers())
def test_double_negation(value: int) -> None:
    """Negating twice is the identity."""
    assert -(-value) == value


def test_plain_example() -> None:
    """An example test the property job must not run."""
    raise AssertionError("example tests are not property tests")
'''
FAILING = '''
import pytest
from hypothesis import given, strategies as st


@pytest.mark.property
@given(st.integers())
def test_small(value: int) -> None:
    """Fails for every integer above 10."""
    assert value <= 10
'''
RECORDING = '''
from pathlib import Path

import pytest
from hypothesis import given, strategies as st


@pytest.mark.property
@given(st.integers())
def test_recorded(value: int) -> None:
    """Record every example drawn."""
    with Path("drawn.txt").open("a", encoding="utf-8") as handle:
        handle.write(f"{value}\\n")
'''
UNMARKED = '''
def test_plain_example() -> None:
    """An example test only."""
    assert True
'''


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


def resolve_settings(
    tmp_path: Path, **environment: str
) -> tuple[subprocess.CompletedProcess[str], str, str]:
    """Run property_settings.py as the workflow step does.

    Args:
        tmp_path: A scratch directory for the GITHUB_ENV and summary files.
        **environment: The step environment, PROFILE_INPUT, SEED_INPUT and the rest.

    Returns:
        The completed process, what it wrote to GITHUB_ENV, and the job summary.
    """
    github_env = tmp_path / "github_env"
    summary = tmp_path / "summary"
    github_env.write_text("", encoding="utf-8")
    summary.write_text("", encoding="utf-8")
    base = {"EVENT_NAME": "pull_request", "COMMIT_SHA": SHA, "RUN_ID": "987654321"}
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(TOOLING / "property_settings.py")],
        env={
            **os.environ,
            **base,
            **environment,
            "GITHUB_ENV": str(github_env),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return (
        result,
        github_env.read_text(encoding="utf-8"),
        summary.read_text(encoding="utf-8"),
    )


def test_pull_requests_get_the_ci_profile_seeded_from_the_commit(tmp_path: Path) -> None:
    """A pull request runs 200 examples with the seed from the first 8 hex digits of the sha."""
    result, exported, summary = resolve_settings(tmp_path)
    assert result.returncode == 0, result.stdout
    seed = int("0123abcd", 16)
    assert exported.splitlines() == [
        "WEBBPULSE_PROPERTY_PROFILE=ci",
        "WEBBPULSE_PROPERTY_EXAMPLES=200",
        f"WEBBPULSE_PROPERTY_SEED={seed}",
    ]
    assert f"seed {seed} from commit 0123abcd" in result.stdout
    assert f"| Seed | {seed} (commit 0123abcd) |" in summary


def test_scheduled_runs_get_the_deep_profile_seeded_from_the_run(tmp_path: Path) -> None:
    """A schedule event runs 5000 examples seeded from the run id."""
    result, exported, _ = resolve_settings(tmp_path, EVENT_NAME="schedule")
    assert result.returncode == 0, result.stdout
    assert "WEBBPULSE_PROPERTY_PROFILE=deep" in exported
    assert "WEBBPULSE_PROPERTY_EXAMPLES=5000" in exported
    assert "WEBBPULSE_PROPERTY_SEED=987654321" in exported
    assert "from run id 987654321" in result.stdout


def test_inputs_override_the_profile_and_the_seed(tmp_path: Path) -> None:
    """An explicit profile and seed win over the event and the sha."""
    result, exported, _ = resolve_settings(
        tmp_path, PROFILE_INPUT="deep", SEED_INPUT="42"
    )
    assert result.returncode == 0, result.stdout
    assert "WEBBPULSE_PROPERTY_PROFILE=deep" in exported
    assert "WEBBPULSE_PROPERTY_SEED=42" in exported
    assert "from the property_tests_seed input" in result.stdout


@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [
        ("PROFILE_INPUT", "thorough", "property_tests_profile"),
        ("SEED_INPUT", "-1", "property_tests_seed"),
        ("SEED_INPUT", "4294967296", "property_tests_seed"),
        ("SEED_INPUT", "12ab", "property_tests_seed"),
        ("COMMIT_SHA", "", "commit sha"),
    ],
)
def test_invalid_settings_fail_with_an_error_and_export_nothing(
    tmp_path: Path, variable: str, value: str, message: str
) -> None:
    """A bad input stops the job before the tests with an annotation naming it."""
    result, exported, _ = resolve_settings(tmp_path, **{variable: value})
    assert result.returncode == 1
    assert result.stdout.startswith("::error::")
    assert message in result.stdout
    assert exported == ""


def run_property_step(
    tmp_path: Path, source: str, seed: str = "1234"
) -> subprocess.CompletedProcess[str]:
    """Run python-ci.yml's property test step against a project of one test file.

    Args:
        tmp_path: A scratch directory holding the project and RUNNER_TEMP.
        source: The project's tests/test_properties.py.
        seed: The seed the settings step would have exported.

    Returns:
        The completed step.
    """
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (project / "tests" / "test_properties.py").write_text(source, encoding="utf-8")
    runner_temp = tmp_path / "runner"
    shutil.copytree(TOOLING, runner_temp / "property-tests")
    script = step(jobs_of("python-ci.yml")["property-tests"], "Run the property tests")["run"]
    assert isinstance(script, str)
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("PYTEST")
    }
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script],
        cwd=project,
        env={
            **environment,
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
            "RUNNER_TEMP": str(runner_temp),
            "WEBBPULSE_PROPERTY_SEED": seed,
            "WEBBPULSE_PROPERTY_EXAMPLES": "50",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_property_step_runs_only_marked_tests_and_records_the_seed(tmp_path: Path) -> None:
    """The step selects the property marker and prints the seed in the pytest header."""
    result = run_property_step(tmp_path, PASSING)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed, 1 deselected" in result.stdout
    assert "webbpulse property tests: profile webbpulse, 50 examples per property, seed 1234" in (
        result.stdout
    )
    assert not (tmp_path / "project" / ".hypothesis" / "examples").exists()


def test_failing_property_prints_the_shrunk_counterexample_and_the_seed(
    tmp_path: Path,
) -> None:
    """A failure shows the minimal falsifying example, its reproduction blob and the seed."""
    result = run_property_step(tmp_path, FAILING)
    assert result.returncode == 1
    assert "test_small(\n" in result.stdout
    assert "value=11,\n" in result.stdout
    assert "@reproduce_failure" in result.stdout
    assert "seed 1234" in result.stdout


def test_the_seed_decides_the_examples_under_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a CI runner one seed replays the same examples and another draws different ones."""
    monkeypatch.setenv("CI", "true")
    drawn: list[str] = []
    for run, seed in enumerate(("1234", "1234", "5678")):
        root = tmp_path / str(run)
        result = run_property_step(root, RECORDING, seed)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "has no effect" not in result.stdout + result.stderr
        drawn.append((root / "project" / "drawn.txt").read_text(encoding="utf-8"))
    assert drawn[0] == drawn[1]
    assert drawn[0] != drawn[2]


def test_property_step_fails_when_nothing_is_marked(tmp_path: Path) -> None:
    """Opting in without any marked test is an error rather than a silent pass."""
    result = run_property_step(tmp_path, UNMARKED)
    assert result.returncode == 5
    assert "::error::property_tests is on but no test under tests is marked property." in (
        result.stdout
    )


@pytest.mark.parametrize("name", ["python-ci.yml", "typescript-ci.yml"])
def test_property_inputs_default_to_off(name: str) -> None:
    """Every property input defaults to off or automatic."""
    inputs = inputs_of(name)
    assert inputs["property_tests"]["type"] == "boolean"
    assert inputs["property_tests"]["default"] is False
    assert inputs["property_tests_profile"]["default"] == ""
    assert inputs["property_tests_seed"]["default"] == ""


@pytest.mark.parametrize("name", ["python-ci.yml", "typescript-ci.yml"])
def test_off_input_changes_nothing_outside_the_property_job(name: str) -> None:
    """Only the gated Property tests job reads the property inputs."""
    jobs = jobs_of(name)
    job = jobs["property-tests"]
    assert job["name"] == "Property tests"
    condition = "inputs.property_tests"
    if name == "python-ci.yml":
        condition += " && inputs.run-tests"
    assert job["if"] == condition
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    assert isinstance(job["timeout-minutes"], int)
    assert "property-tests" in jobs["all-checks-passed"]["needs"]
    for job_id, other in jobs.items():
        if job_id == "property-tests":
            continue
        text = yaml.safe_dump(other)
        assert not any(f"inputs.{key}" in text for key in PROPERTY_INPUTS), job_id


@pytest.mark.parametrize("name", ["python-ci.yml", "typescript-ci.yml"])
def test_property_job_exports_the_settings_before_the_tests(name: str) -> None:
    """The settings step feeds the profile, seed and event to property_settings.py."""
    job = jobs_of(name)["property-tests"]
    names = [entry.get("name") for entry in job["steps"]]
    settings = step(job, "Resolve the property test settings")
    assert names.index("Resolve the property test settings") < names.index(
        "Run the property tests"
    )
    assert "property_settings.py" in str(settings["run"])
    environment = settings["env"]
    assert isinstance(environment, dict)
    assert environment["PROFILE_INPUT"] == "${{ inputs.property_tests_profile }}"
    assert environment["SEED_INPUT"] == "${{ inputs.property_tests_seed }}"
    assert environment["EVENT_NAME"] == "${{ github.event_name }}"


def test_python_property_job_runs_the_marked_tests_with_the_recorded_seed() -> None:
    """The pytest call selects the property marker and forces the exported seed."""
    run = str(step(jobs_of("python-ci.yml")["property-tests"], "Run the property tests")["run"])
    assert '--hypothesis-seed="$WEBBPULSE_PROPERTY_SEED"' in run
    assert "-m property" in run
    assert "-p webbpulse_hypothesis" in run


def test_typescript_property_job_runs_the_command_input() -> None:
    """The TypeScript job runs property_tests_command, defaulting to the @property Vitest tests."""
    inputs = inputs_of("typescript-ci.yml")
    assert inputs["property_tests_command"]["default"] == (
        "npx vitest run --testNamePattern @property"
    )
    job = jobs_of("typescript-ci.yml")["property-tests"]
    run_step = step(job, "Run the property tests")
    assert run_step["env"] == {"PROPERTY_TESTS_COMMAND": "${{ inputs.property_tests_command }}"}
    assert run_step["run"] == 'eval "$PROPERTY_TESTS_COMMAND"'
