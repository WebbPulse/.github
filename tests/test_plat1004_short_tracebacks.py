"""Tests that every shared pytest run prints short tracebacks unless its caller asks otherwise."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from test_e2e import publish_check

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
FLAG = "--tb=short"
INVOCATIONS = {"e2e.yml": 2, "e2e-local.yml": 2, "python-ci.yml": 3}
LOCAL_FRAME = "LOCAL_SOURCE_MARKER"


def invocations(workflow: str) -> list[str]:
    """Every pytest command in a workflow's steps, each with its continuation lines.

    Args:
        workflow: The workflow's file name.

    Returns:
        One joined command line per invocation.
    """
    document = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    commands: list[str] = []
    for job in document["jobs"].values():
        for step in job.get("steps", []):
            script = str(step.get("run", "")).replace("\\\n", " ")
            commands.extend(line for line in script.splitlines() if "python -m pytest" in line)
    return commands


def run_local_suite(workspace: Path, pytest_args: str) -> str:
    """Run e2e-local.yml's suite step against one failing test and return its output.

    Args:
        workspace: A scratch project directory.
        pytest_args: The caller's `pytest-args`.

    Returns:
        What the step printed.
    """
    (workspace / "e2e").mkdir()
    (workspace / "pytest.ini").write_text("[pytest]\naddopts = --tb=short\n", encoding="utf-8")
    (workspace / "e2e" / "test_failing.py").write_text(
        f"def test_it():\n    kept = 1  # {LOCAL_FRAME}\n    assert kept == 2\n", encoding="utf-8"
    )
    document = yaml.safe_load((WORKFLOWS / "e2e-local.yml").read_text(encoding="utf-8"))
    (script,) = (
        step["run"]
        for job in document["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == "Run the suite"
    )
    bash = shutil.which("bash")
    assert bash
    wrapper = f'python() {{ "{sys.executable}" "$@"; }}\n{script}'
    result = subprocess.run(  # noqa: S603
        [bash, "-c", wrapper],
        cwd=workspace,
        env={"PATH": "/usr/bin:/bin", "E2E_DIRECTORY": "e2e", "PYTEST_ARGS": pytest_args},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 1, result.stderr
    return result.stdout + (workspace / "e2e-results.xml").read_text(encoding="utf-8")


@pytest.mark.parametrize(("workflow", "count"), INVOCATIONS.items())
def test_every_pytest_run_asks_for_short_tracebacks_before_the_callers_arguments(workflow: str, count: int) -> None:
    """The flag is on every invocation, and first, so a caller's own `--tb` wins."""
    commands = invocations(workflow)
    assert len(commands) == count
    for command in commands:
        assert command.count(FLAG) == 1
        for caller in ('"$@"', "$PYTEST_ARGS"):
            if caller in command:
                assert command.index(FLAG) < command.index(caller)


def test_no_other_workflow_runs_pytest_for_a_caller() -> None:
    """A new shared workflow that takes `pytest-args` has to be added to the list above."""
    taking = {path.name for path in WORKFLOWS.glob("*.yml") if "PYTEST_ARGS:" in path.read_text(encoding="utf-8")}
    assert taking == set(INVOCATIONS)


def test_clearing_addopts_keeps_short_tracebacks(tmp_path: Path) -> None:
    """`-o addopts=` drops the project's own flags but not the workflow's."""
    assert LOCAL_FRAME not in run_local_suite(tmp_path, "-o addopts=")


def test_a_caller_can_still_ask_for_long_tracebacks(tmp_path: Path) -> None:
    """The workflow's flag is a default, not a rule."""
    assert LOCAL_FRAME in run_local_suite(tmp_path, "-o addopts= --tb=long")


@pytest.mark.parametrize("outcome", ["cancelled", "skipped", ""])
def test_failed_tests_are_named_only_after_a_successful_scrub(tmp_path: Path, outcome: str) -> None:
    """A scrub that never finished leaves the report unscrubbed, so the check repeats none of its ids."""
    junit = tmp_path / "e2e-results.xml"
    junit.write_text(
        '<testsuite tests="1" failures="1" errors="0" skipped="0">'
        '<testcase classname="c" name="unscrubbed-id"><failure message="m">x</failure></testcase></testsuite>',
        encoding="utf-8",
    )
    output = publish_check(tmp_path, JUNIT_PATH=str(junit), SCRUB_OUTCOME=outcome)["output"]
    assert isinstance(output, dict)
    assert "failures: 1" in output["summary"]
    assert "unscrubbed-id" not in output["summary"]
    assert "The artifact scrub failed" not in output["summary"]


def test_failed_tests_are_named_after_a_successful_scrub(tmp_path: Path) -> None:
    """A scrubbed report's ids still reach the check."""
    junit = tmp_path / "e2e-results.xml"
    junit.write_text(
        '<testsuite tests="1" failures="1" errors="0" skipped="0">'
        '<testcase classname="c" name="scrubbed-id"><failure message="m">x</failure></testcase></testsuite>',
        encoding="utf-8",
    )
    output = publish_check(tmp_path, JUNIT_PATH=str(junit), SCRUB_OUTCOME="success", JUNIT_SCAN_CLEAN="true")["output"]
    assert isinstance(output, dict)
    assert "scrubbed-id" in output["summary"]
