"""Tests for the e2e.yml step that masks the access gate value in the public log."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_e2e import GATE_KEY_ID_AWS, suite_job, suite_step

STEP = "Mask the access gate value"
PARAMETER = "/example/staging/access-gate/origin-verify"
VALUE = "0123456789abcdef-origin-verify"


def run_mask(tmp_path: Path, ssm_answer: str, parameter: str = PARAMETER) -> subprocess.CompletedProcess[str]:
    """Run the mask step's script with aws stubbed.

    Args:
        tmp_path: A scratch directory; the aws calls are logged to `aws.log` in it.
        ssm_answer: What the stubbed get-parameter prints, or ``<denied>`` for a refused call.
        parameter: The gate parameter name the job carries.

    Returns:
        The finished process.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    stub = tmp_path / "aws.py"
    stub.write_text(GATE_KEY_ID_AWS, encoding="utf-8")
    aws = tools / "aws"
    aws.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "$@"\n', encoding="utf-8")
    aws.chmod(0o755)
    for name in ("aws.log", "env", "output"):
        (tmp_path / name).write_text("", encoding="utf-8")
    bash = shutil.which("bash")
    assert bash is not None
    script = suite_step(STEP)["run"]
    assert isinstance(script, str)
    return subprocess.run(  # noqa: S603
        [bash, "-c", script],
        env={
            "PATH": f"{tools}:/usr/bin:/bin",
            "AWS_LOG": str(tmp_path / "aws.log"),
            "SSM_ANSWER": ssm_answer,
            "GITHUB_ENV": str(tmp_path / "env"),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "E2E_GATE_SSM_PARAMETER": parameter,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_the_gate_value_is_only_ever_printed_as_a_mask(tmp_path: Path) -> None:
    """The value appears once, in the mask command, and is exported nowhere."""
    result = run_mask(tmp_path, VALUE)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == f"::add-mask::{VALUE}"
    assert (result.stdout + result.stderr).count(VALUE) == 1
    assert (tmp_path / "aws.log").read_text(encoding="utf-8") == (
        f"ssm get-parameter --name {PARAMETER} --with-decryption --query Parameter.Value --output text\n"
    )
    assert (tmp_path / "env").read_text(encoding="utf-8") == ""
    assert (tmp_path / "output").read_text(encoding="utf-8") == ""


def test_every_line_of_a_multiline_value_is_masked(tmp_path: Path) -> None:
    """The runner masks one line per command, so no line is printed bare."""
    result = run_mask(tmp_path, "first-line\nsecond%0Aline")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:2] == ["::add-mask::first-line", "::add-mask::second%250Aline"]


@pytest.mark.parametrize(("answer", "message"), [("<denied>", "Could not read"), ("", "is empty")])
def test_a_value_that_cannot_be_masked_stops_the_job(tmp_path: Path, answer: str, message: str) -> None:
    """The suite never runs against the gate with its value unmasked."""
    result = run_mask(tmp_path, answer)
    assert result.returncode == 1
    assert "::error::" in result.stdout
    assert message in result.stdout
    assert "::add-mask::" not in result.stdout


def test_a_run_without_a_gate_reads_nothing(tmp_path: Path) -> None:
    """Production sets no gate parameter, so the step passes without calling aws."""
    result = run_mask(tmp_path, VALUE, parameter="")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "aws.log").read_text(encoding="utf-8") == ""


def test_the_mask_is_the_first_step_after_the_role() -> None:
    """Nothing can read the parameter before the role, and nothing after it runs unmasked."""
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    names = [step.get("name") for step in steps if isinstance(step, dict)]
    assert names.index(STEP) == names.index("Configure AWS credentials") + 1
    step = suite_step(STEP)
    assert "${{" not in str(step["run"])
    assert step["if"] == suite_step("Run the pre-suite command")["if"].split(" && ")[0]
