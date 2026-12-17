"""PLAT-701: the shared e2e workflows never skip the page-load budget silently."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
E2E_WORKFLOWS = ("e2e.yml", "e2e-local.yml")
SETUP_STEP = "Resolve the page-load budget"
BUDGET = {"runs": 3, "pages": {"home": {"max_ready_ms": 1500, "max_lcp_ms": 2500}}}
REASON = "API-only suite: no pages to load."


@dataclass(frozen=True)
class Outcome:
    """The result of running the setup step's script.

    Attributes:
        returncode: The script's exit status.
        output: The script's combined stdout and stderr.
        github_env: What the script appended to GITHUB_ENV.
        github_output: What the script appended to GITHUB_OUTPUT.
        summary: What the script appended to GITHUB_STEP_SUMMARY.
    """

    returncode: int
    output: str
    github_env: str
    github_output: str
    summary: str


def load(name: str) -> dict[str, object]:
    """Parse one shared workflow.

    Args:
        name: The workflow's file name under .github/workflows.

    Returns:
        The parsed workflow document.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return cast("dict[str, object]", document)


def inputs(name: str) -> dict[str, dict[str, object]]:
    """Read a workflow's workflow_call inputs.

    Args:
        name: The workflow's file name.

    Returns:
        The inputs mapping.
    """
    document = load(name)
    trigger = document.get("on", document.get(True))
    assert isinstance(trigger, dict)
    call = trigger["workflow_call"]
    assert isinstance(call, dict)
    return cast("dict[str, dict[str, object]]", call["inputs"])


def setup_step(name: str) -> dict[str, object]:
    """Find the step that resolves the page-load budget.

    Args:
        name: The workflow's file name.

    Returns:
        The step definition.
    """
    jobs = load(name)["jobs"]
    assert isinstance(jobs, dict)
    for job in jobs.values():
        for candidate in job.get("steps", []):
            if candidate.get("name") == SETUP_STEP:
                return cast("dict[str, object]", candidate)
    pytest.fail(f"{name} has no {SETUP_STEP!r} step")


def run_setup(
    name: str,
    tmp_path: Path,
    *,
    budget: object | None = None,
    config: str = "page-budget.json",
    reason: str = "",
    require: bool = False,
    enforce: bool = True,
) -> Outcome:
    """Run the setup step's script the way the runner would, in a fixture working directory.

    Args:
        name: The workflow's file name.
        tmp_path: A scratch directory.
        budget: The page-budget.json content to write, or None for no file.
        config: The page-budget-config input.
        reason: The page-budget-opt-out-reason input.
        require: The require-page-budget input.
        enforce: The enforce-page-budget input.

    Returns:
        The finished step.
    """
    workdir = tmp_path / "backend"
    workdir.mkdir()
    if budget is not None:
        (workdir / "page-budget.json").write_text(json.dumps(budget), encoding="utf-8")
    files = {
        key: tmp_path / f"{key.lower()}.txt"
        for key in ("GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")
    }
    for path in files.values():
        path.write_text("", encoding="utf-8")
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    step = setup_step(name)
    script = step["run"]
    assert isinstance(script, str)
    environment = {
        "PAGE_BUDGET_CONFIG": config,
        "PAGE_BUDGET_OPT_OUT_REASON": reason,
        "REQUIRE_PAGE_BUDGET": str(require).lower(),
        "ENFORCE": str(enforce).lower(),
    }
    declared = step["env"]
    assert isinstance(declared, dict)
    assert set(declared) == set(environment)
    bash = shutil.which("bash")
    assert bash
    result = subprocess.run(
        [bash, "-e", "-c", script],
        cwd=workdir,
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": os.environ["PATH"],
            "HOME": os.environ.get("HOME", ""),
            "RUNNER_TEMP": str(runner_temp),
            **{key: str(path) for key, path in files.items()},
            **environment,
        },
    )
    read = {key: path.read_text(encoding="utf-8") for key, path in files.items()}
    return Outcome(
        result.returncode,
        result.stdout + result.stderr,
        read["GITHUB_ENV"],
        read["GITHUB_OUTPUT"],
        read["GITHUB_STEP_SUMMARY"],
    )


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_the_opt_out_and_require_inputs_are_declared(name: str) -> None:
    """The opt-out reason defaults empty, and requiring the budget stays off until every caller has one."""
    declared = inputs(name)
    assert declared["page-budget-opt-out-reason"]["type"] == "string"
    assert declared["page-budget-opt-out-reason"]["default"] == ""
    assert declared["require-page-budget"]["type"] == "boolean"
    assert declared["require-page-budget"]["default"] is False
    env = setup_step(name)["env"]
    assert isinstance(env, dict)
    assert (
        env["PAGE_BUDGET_OPT_OUT_REASON"] == "${{ inputs.page-budget-opt-out-reason }}"
    )
    assert env["REQUIRE_PAGE_BUDGET"] == "${{ inputs.require-page-budget }}"


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_a_missing_file_fails_when_the_budget_is_required(
    tmp_path: Path, name: str
) -> None:
    """No file and no opt-out fails the job, naming the absolute path it looked for."""
    outcome = run_setup(name, tmp_path, require=True)
    assert outcome.returncode == 1, outcome.output
    expected = tmp_path / "backend" / "page-budget.json"
    assert (
        f"::error::Page-load budget: no readable budget file at '{expected}'"
        in outcome.output
    )
    assert "page-budget-opt-out-reason" in outcome.output
    assert "did not run" in outcome.summary
    assert outcome.github_env == ""


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_a_missing_file_is_an_error_annotation_before_the_flip(
    tmp_path: Path, name: str
) -> None:
    """Until require-page-budget defaults on, a missing file is loud but does not fail the job."""
    outcome = run_setup(name, tmp_path)
    assert outcome.returncode == 0, outcome.output
    assert outcome.github_output == "enabled=false\n"
    assert "::error::Page-load budget: no readable budget file" in outcome.output
    assert "::warning::Page-load budget: require-page-budget is false" in outcome.output
    assert "did not run" in outcome.summary


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_an_unreadable_file_counts_as_missing(tmp_path: Path, name: str) -> None:
    """A directory where the budget file should be is reported, not silently skipped."""
    (tmp_path / "backend" / "page-budget.json").mkdir(parents=True)
    scratch = tmp_path / "fixture"
    scratch.mkdir()
    outcome = run_setup(
        name,
        scratch,
        config=str(tmp_path / "backend" / "page-budget.json"),
        require=True,
    )
    assert outcome.returncode == 1, outcome.output
    assert "no readable budget file" in outcome.output


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
@pytest.mark.parametrize("config", ["page-budget.json", ""])
def test_an_opt_out_with_a_reason_passes_with_a_notice(
    tmp_path: Path, name: str, config: str
) -> None:
    """A caller with no budget and a stated reason skips the gate, quoting the reason."""
    outcome = run_setup(
        name, tmp_path, config=config, reason=f"  {REASON}\n", require=True
    )
    assert outcome.returncode == 0, outcome.output
    assert outcome.github_output == "enabled=false\n"
    assert f"::notice::Page-load budget opted out: {REASON}" in outcome.output
    assert "::error::" not in outcome.output
    assert REASON in outcome.summary
    assert outcome.github_env == ""


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
@pytest.mark.parametrize("reason", ["", "   \n\t"])
def test_an_opt_out_with_no_reason_fails(
    tmp_path: Path, name: str, reason: str
) -> None:
    """An empty page-budget-config is an opt-out, and without a reason it fails."""
    outcome = run_setup(name, tmp_path, config="", reason=reason, require=True)
    assert outcome.returncode == 1, outcome.output
    assert (
        "::error::Page-load budget: page-budget-config is empty and page-budget-opt-out-reason gives no reason"
        in outcome.output
    )


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_an_opt_out_beside_a_budget_file_fails(tmp_path: Path, name: str) -> None:
    """A reason and a file contradict each other, so the caller must drop one."""
    outcome = run_setup(name, tmp_path, budget=BUDGET, reason=REASON)
    assert outcome.returncode == 1, outcome.output
    assert (
        "page-budget-opt-out-reason is set, but a budget file exists" in outcome.output
    )


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
@pytest.mark.parametrize("require", [True, False])
def test_an_existing_file_behaves_as_before(
    tmp_path: Path, name: str, require: bool
) -> None:
    """With a budget file the gate is enabled and the suite is told where to append and how many runs."""
    outcome = run_setup(name, tmp_path, budget=BUDGET, require=require)
    assert outcome.returncode == 0, outcome.output
    assert outcome.github_output == "enabled=true\n"
    assert outcome.github_env == (
        f"PERF_RESULTS_PATH={tmp_path / 'runner-temp' / 'page-budget-results.jsonl'}\nPERF_RUNS=3\n"
    )
    assert (
        f"Page-load budget file: '{tmp_path / 'backend' / 'page-budget.json'}'"
        in outcome.output
    )
    assert "::error::" not in outcome.output
    assert "::warning::" not in outcome.output


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_an_unenforced_budget_file_warns(tmp_path: Path, name: str) -> None:
    """A budget that only warns says so loudly and names the input that gates it."""
    outcome = run_setup(name, tmp_path, budget=BUDGET, enforce=False)
    assert outcome.returncode == 0, outcome.output
    assert outcome.github_output == "enabled=true\n"
    assert "::warning::Page-load budget:" in outcome.output
    assert "enforce-page-budget: true" in outcome.output
