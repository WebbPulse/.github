"""PLAT-714: the shared e2e workflow seeds a staging profile before the suite, never production."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "e2e.yml"
SEED_STEP = "Seed the staging profile"
PROFILE = "e2e.seed:PROFILE"
REPORT = (
    "| reads | writes | skipped | elapsed |\n|---|---|---|---|\n| 1 | 0 | 40 | 0.4s |\n"
)
FAKE_PYTHON = """#!/usr/bin/env bash
if [ "$1" = "-c" ]; then
  exit "${FAKE_IMPORT_STATUS:-0}"
fi
printf 'ENVIRONMENT=%s\\n' "${ENVIRONMENT:-}" >> "$FAKE_CALLS"
printf '%s\\n' "$*" >> "$FAKE_CALLS"
report=""
while [ "$#" -gt 0 ]; do
  if [ "$1" = "--report" ]; then
    report="$2"
  fi
  shift
done
if [ -n "$report" ] && [ -n "${FAKE_REPORT:-}" ]; then
  printf '%s' "$FAKE_REPORT" > "$report"
fi
exit "${FAKE_SEED_STATUS:-0}"
"""


@dataclass(frozen=True)
class Outcome:
    """The result of running the seed step's script.

    Attributes:
        returncode: The script's exit status.
        output: The script's combined stdout and stderr.
        calls: What the fake python recorded for each webbpulse.seed invocation.
        summary: What the script appended to GITHUB_STEP_SUMMARY.
    """

    returncode: int
    output: str
    calls: str
    summary: str


def suite_job() -> dict[str, object]:
    """Read the e2e workflow's suite job.

    Returns:
        The job definition.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    jobs = document["jobs"]
    assert isinstance(jobs, dict)
    return cast("dict[str, object]", jobs["e2e"])


def step_names() -> list[str]:
    """List the suite job's step names in order.

    Returns:
        The step names.
    """
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    return [str(cast("dict[str, object]", step).get("name", "")) for step in steps]


def seed_step() -> dict[str, object]:
    """Find the seed step in the suite job.

    Returns:
        The step definition.
    """
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    for step in steps:
        candidate = cast("dict[str, object]", step)
        if candidate.get("name") == SEED_STEP:
            return candidate
    pytest.fail(f"e2e.yml has no {SEED_STEP!r} step")


def run_seed(
    tmp_path: Path,
    *,
    environment: str = "staging",
    profile: str = PROFILE,
    seed_status: int = 0,
    import_status: int = 0,
    report: str = REPORT,
) -> Outcome:
    """Run the seed step's script the way the runner would, with a fake python on PATH.

    Args:
        tmp_path: A scratch directory.
        environment: The E2E_ENVIRONMENT the job exports.
        profile: The seed-profile input.
        seed_status: The exit status the fake webbpulse.seed returns.
        import_status: The exit status of the fake import probe.
        report: The Markdown the fake CLI writes to --report, or empty for none.

    Returns:
        The finished step.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "python"
    fake.write_text(FAKE_PYTHON, encoding="utf-8")
    fake.chmod(0o755)
    workdir = tmp_path / "backend"
    workdir.mkdir()
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    calls = tmp_path / "calls.txt"
    calls.write_text("", encoding="utf-8")
    step = seed_step()
    script = step["run"]
    assert isinstance(script, str)
    declared = step["env"]
    assert isinstance(declared, dict)
    step_env = {key: str(value) for key, value in declared.items()}
    step_env["SEED_PROFILE"] = profile
    bash = shutil.which("bash")
    assert bash
    result = subprocess.run(
        [bash, "-e", "-c", script],
        cwd=workdir,
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": os.environ.get("HOME", ""),
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_STEP_SUMMARY": str(summary),
            "E2E_ENVIRONMENT": environment,
            "FAKE_CALLS": str(calls),
            "FAKE_SEED_STATUS": str(seed_status),
            "FAKE_IMPORT_STATUS": str(import_status),
            "FAKE_REPORT": report,
            **step_env,
        },
    )
    return Outcome(
        result.returncode,
        result.stdout + result.stderr,
        calls.read_text(encoding="utf-8"),
        summary.read_text(encoding="utf-8"),
    )


def test_the_input_is_optional_and_off_by_default() -> None:
    """seed-profile is an optional string that defaults empty, which means no seeding."""
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    trigger = document.get("on", document.get(True))
    declared = trigger["workflow_call"]["inputs"]["seed-profile"]
    assert declared["type"] == "string"
    assert declared["required"] is False
    assert declared["default"] == ""


def test_the_step_runs_only_for_a_set_profile_on_staging() -> None:
    """The workflow-level condition skips the step for an empty profile and for any environment but staging."""
    condition = seed_step()["if"]
    assert isinstance(condition, str)
    assert "inputs.seed-profile != ''" in condition
    assert "needs.gate.outputs.environment == 'staging'" in condition
    assert "steps.deploy-recheck.outputs.yield != 'true'" in condition
    assert "||" not in condition


def test_the_step_sits_after_the_wait_credentials_and_install_and_before_the_suite() -> (
    None
):
    """Seeding runs under the assumed role in the installed environment, before anything measures staging."""
    names = step_names()
    seed = names.index(SEED_STEP)
    for earlier in (
        "Wait for the Terraform runs on the deployed commit",
        "Configure AWS credentials",
        "Install the e2e dependency group",
        "Activate the project environment",
    ):
        assert names.index(earlier) < seed
    for later in ("Install the browser", "Run the pre-suite command", "Run the suite"):
        assert seed < names.index(later)


def test_only_the_seed_step_reads_the_input() -> None:
    """With the input unset every other step behaves exactly as before."""
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    readers = [
        cast("dict[str, object]", step)["name"]
        for step in steps
        if "seed-profile" in yaml.safe_dump(step)
    ]
    assert readers == [SEED_STEP]


def test_a_staging_seed_runs_the_cli_and_writes_the_report_to_the_summary(
    tmp_path: Path,
) -> None:
    """The CLI runs with ENVIRONMENT=staging and the profile, and its report lands in the job summary."""
    outcome = run_seed(tmp_path)
    assert outcome.returncode == 0, outcome.output
    assert "ENVIRONMENT=staging" in outcome.calls
    assert f"-m webbpulse.seed --profile {PROFILE} --report " in outcome.calls
    assert f"### Seed profile {PROFILE}" in outcome.summary
    assert REPORT in outcome.summary


@pytest.mark.parametrize("environment", ["production", "", "prod"])
def test_the_script_refuses_any_environment_but_staging(
    tmp_path: Path, environment: str
) -> None:
    """Even if the condition were bypassed, the script never calls the CLI outside staging."""
    outcome = run_seed(tmp_path, environment=environment)
    assert outcome.returncode != 0
    assert outcome.calls == ""
    assert "only runs against staging" in outcome.output


def test_a_guard_refusal_fails_the_job_with_its_own_message(tmp_path: Path) -> None:
    """Exit 2 from the library's production guard fails the step and says so."""
    outcome = run_seed(tmp_path, seed_status=2, report="")
    assert outcome.returncode == 2
    assert "production guard" in outcome.output
    assert outcome.summary == ""


def test_a_failed_seed_fails_the_job_and_keeps_its_report(tmp_path: Path) -> None:
    """Any other nonzero exit fails the step, and a partial report still reaches the summary."""
    outcome = run_seed(tmp_path, seed_status=1)
    assert outcome.returncode == 1
    assert "failed with exit status 1" in outcome.output
    assert REPORT in outcome.summary


def test_a_missing_seed_module_fails_before_seeding(tmp_path: Path) -> None:
    """An environment without webbpulse.seed fails with the version it needs, and writes nothing."""
    outcome = run_seed(tmp_path, import_status=1)
    assert outcome.returncode == 1
    assert outcome.calls == ""
    assert "webbpulse[dynamodb]>=0.189.0" in outcome.output


@pytest.mark.parametrize(
    "profile", ["e2e/seed.py", "e2e.seed", "e2e.seed:PROFILE; rm -rf /", ":PROFILE"]
)
def test_a_malformed_profile_reference_fails_before_seeding(
    tmp_path: Path, profile: str
) -> None:
    """Only a module:object reference reaches the CLI."""
    outcome = run_seed(tmp_path, profile=profile)
    assert outcome.returncode == 1
    assert outcome.calls == ""
    assert "module:object" in outcome.output
