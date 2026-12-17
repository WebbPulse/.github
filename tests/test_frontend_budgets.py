"""Behaviour of the bundle-size and page-load budget gates in the shared frontend CI."""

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
BUNDLE_STEP = "Check the bundle budget"
PAGE_SETUP_STEP = "Resolve the page-load budget"
PAGE_GATE_STEP = "Check the page-load budget"
BUDGET = {"pages": {"home": {"max_requests": 10, "max_depth": 3}, "board": {"max_requests": 20, "max_depth": 4}}}


@dataclass(frozen=True)
class Outcome:
    """The result of running one step's script.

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


def find_step(name: str, step_name: str) -> dict[str, object]:
    """Find a named step in any job of a workflow.

    Args:
        name: The workflow's file name.
        step_name: The step's name.

    Returns:
        The step definition.
    """
    jobs = load(name)["jobs"]
    assert isinstance(jobs, dict)
    for job in jobs.values():
        for candidate in job.get("steps", []):
            if candidate.get("name") == step_name:
                return cast("dict[str, object]", candidate)
    pytest.fail(f"{name} has no {step_name!r} step")


def run_step(name: str, step_name: str, workdir: Path, tmp_path: Path, **env: str) -> Outcome:
    """Run a step's script the way the runner would, in bash with the GitHub files set.

    Args:
        name: The workflow's file name.
        step_name: The step's name.
        workdir: The working directory the step runs in.
        tmp_path: A scratch directory for the GitHub files.
        **env: The step's environment.

    Returns:
        The finished step.
    """
    script = find_step(name, step_name)["run"]
    assert isinstance(script, str)
    files = {key: tmp_path / f"{key.lower()}.txt" for key in ("GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")}
    for path in files.values():
        path.write_text("", encoding="utf-8")
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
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
            **env,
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


def install_cli(directory: Path, exit_code: int, log: Path) -> None:
    """Put a stub webbpulse-bundle-budget into a node_modules/.bin directory.

    Args:
        directory: The package directory whose node_modules receives the stub.
        exit_code: The status the stub exits with.
        log: A file the stub appends its arguments to.
    """
    bin_dir = directory / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    cli = bin_dir / "webbpulse-bundle-budget"
    cli.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\nexit {exit_code}\n', encoding="utf-8")
    cli.chmod(0o755)


def run_bundle(tmp_path: Path, *, exit_code: int | None, enforce: bool, with_config: bool = True, hoisted: bool = False) -> tuple[Outcome, list[str]]:
    """Run the bundle budget step in a fixture package.

    Args:
        tmp_path: A scratch directory.
        exit_code: The status the stub CLI exits with, or None to install no CLI.
        enforce: The enforce-bundle-budget input.
        with_config: Whether the package has a bundle-budget.json.
        hoisted: Whether the CLI sits in the workspace root's node_modules instead of the package's.

    Returns:
        The finished step and the argument lines the CLI was called with.
    """
    workspace = tmp_path / "workspace"
    package = workspace / "frontend"
    package.mkdir(parents=True)
    if with_config:
        (package / "bundle-budget.json").write_text('{"initial": "180 kB"}', encoding="utf-8")
    log = tmp_path / "cli.log"
    if exit_code is not None:
        install_cli(workspace if hoisted else package, exit_code, log)
    outcome = run_step(
        "typescript-ci.yml",
        BUNDLE_STEP,
        package,
        tmp_path,
        GITHUB_WORKSPACE=str(workspace),
        BUNDLE_BUDGET_CONFIG="bundle-budget.json",
        BUNDLE_BUDGET_DIST="dist",
        ENFORCE="true" if enforce else "false",
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return outcome, calls


def test_bundle_budget_inputs_default_to_off_and_warn_only() -> None:
    """A caller that passes nothing and has no budget file is unaffected."""
    declared = inputs("typescript-ci.yml")
    assert declared["bundle-budget-config"]["default"] == "bundle-budget.json"
    assert declared["bundle-budget-dist"]["default"] == "dist"
    assert declared["enforce-bundle-budget"]["type"] == "boolean"
    assert declared["enforce-bundle-budget"]["default"] is False


def test_bundle_budget_runs_after_the_build_only_when_there_is_one() -> None:
    """The CLI reads the manifest the build writes, so the step follows the build."""
    jobs = load("typescript-ci.yml")["jobs"]
    assert isinstance(jobs, dict)
    names = [step.get("name") for step in jobs["typescript-ci"]["steps"]]
    assert names.index(BUNDLE_STEP) == names.index("Build") + 1
    assert find_step("typescript-ci.yml", BUNDLE_STEP)["if"] == "inputs.build-command != ''"


def test_no_bundle_budget_file_skips_the_check(tmp_path: Path) -> None:
    """Without bundle-budget.json the CLI is never called, even when it is installed."""
    outcome, calls = run_bundle(tmp_path, exit_code=1, enforce=True, with_config=False)
    assert outcome.returncode == 0, outcome.output
    assert calls == []
    assert "skipped" in outcome.output


@pytest.mark.parametrize("enforce", [False, True])
def test_a_bundle_within_budget_passes(tmp_path: Path, enforce: bool) -> None:
    """A clean build passes and the CLI gets the agreed arguments."""
    outcome, calls = run_bundle(tmp_path, exit_code=0, enforce=enforce)
    assert outcome.returncode == 0, outcome.output
    assert calls == ["--config bundle-budget.json --dist dist --summary"]


def test_a_bundle_breach_warns_by_default(tmp_path: Path) -> None:
    """Warn-only is the default, so a breach is a warning and the job stays green."""
    outcome, _ = run_bundle(tmp_path, exit_code=1, enforce=False)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::The bundle is over its budget" in outcome.output


def test_a_bundle_breach_fails_when_enforced(tmp_path: Path) -> None:
    """With enforce-bundle-budget a breach fails the job."""
    outcome, _ = run_bundle(tmp_path, exit_code=1, enforce=True)
    assert outcome.returncode == 1
    assert "::error::The bundle is over its budget" in outcome.output


@pytest.mark.parametrize("enforce", [False, True])
def test_a_bad_bundle_config_always_fails(tmp_path: Path, enforce: bool) -> None:
    """Exit 2 is a broken config or a missing manifest, which fails even when warn-only."""
    outcome, _ = run_bundle(tmp_path, exit_code=2, enforce=enforce)
    assert outcome.returncode == 2
    assert "::error::webbpulse-bundle-budget exited 2" in outcome.output


def test_a_budget_file_without_the_cli_fails(tmp_path: Path) -> None:
    """A repo that adds a budget file but not the package gets a clear failure."""
    outcome, _ = run_bundle(tmp_path, exit_code=None, enforce=False)
    assert outcome.returncode == 2
    assert "webbpulse-bundle-budget is not installed" in outcome.output


def test_a_cli_hoisted_to_the_workspace_root_is_found(tmp_path: Path) -> None:
    """In a workspace the bin may live in the root node_modules, which is searched too."""
    outcome, calls = run_bundle(tmp_path, exit_code=0, enforce=True, hoisted=True)
    assert outcome.returncode == 0, outcome.output
    assert len(calls) == 1


def run_page_gate(
    tmp_path: Path,
    name: str,
    *,
    budget: object,
    results: list[dict[str, object]] | None,
    enforce: bool,
) -> Outcome:
    """Run the page-load budget gate step in a fixture e2e directory.

    Args:
        tmp_path: A scratch directory.
        name: The workflow's file name.
        budget: The page budget document written to page-budget.json.
        results: The reports the suite appended, or None for no results file.
        enforce: The enforce-page-budget input.

    Returns:
        The finished step.
    """
    workdir = tmp_path / "backend"
    workdir.mkdir()
    (workdir / "page-budget.json").write_text(json.dumps(budget), encoding="utf-8")
    results_path = tmp_path / "results.jsonl"
    if results is not None:
        results_path.write_text("".join(json.dumps(line) + "\n" for line in results), encoding="utf-8")
    return run_step(
        name,
        PAGE_GATE_STEP,
        workdir,
        tmp_path,
        PAGE_BUDGET_CONFIG="page-budget.json",
        PERF_RESULTS_PATH=str(results_path),
        ENFORCE="true" if enforce else "false",
    )


def report(page: str, requests: int, depth: int) -> dict[str, object]:
    """Build one suite measurement in the shape Standupless #1135 appends.

    Args:
        page: The page's name.
        requests: The request count.
        depth: The waterfall depth.

    Returns:
        The report line.
    """
    return {"page": page, "request_count": requests, "waterfall_depth": depth, "network": "none", "critical_path": []}


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_page_budget_inputs_default_to_off_and_warn_only(name: str) -> None:
    """A caller that passes nothing and has no budget file is unaffected."""
    declared = inputs(name)
    assert declared["page-budget-config"]["default"] == "page-budget.json"
    assert declared["enforce-page-budget"]["type"] == "boolean"
    assert declared["enforce-page-budget"]["default"] is False


def test_both_e2e_workflows_run_the_same_page_budget_gate() -> None:
    """The gate is copied into both workflows, so the copies must not drift."""
    scripts = {name: find_step(name, PAGE_GATE_STEP)["run"] for name in E2E_WORKFLOWS}
    assert scripts["e2e.yml"] == scripts["e2e-local.yml"]


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_no_page_budget_file_skips_the_check(tmp_path: Path, name: str) -> None:
    """Without page-budget.json the gate is disabled and no results path is exported."""
    workdir = tmp_path / "backend"
    workdir.mkdir()
    outcome = run_step(name, PAGE_SETUP_STEP, workdir, tmp_path, PAGE_BUDGET_CONFIG="page-budget.json")
    assert outcome.returncode == 0, outcome.output
    assert outcome.github_output == "enabled=false\n"
    assert outcome.github_env == ""
    assert "enabled == 'true'" in str(find_step(name, PAGE_GATE_STEP)["if"])


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_a_page_budget_file_exports_the_results_path(tmp_path: Path, name: str) -> None:
    """With a budget file the suite is told where to append its measurements."""
    workdir = tmp_path / "backend"
    workdir.mkdir()
    (workdir / "page-budget.json").write_text(json.dumps(BUDGET), encoding="utf-8")
    outcome = run_step(name, PAGE_SETUP_STEP, workdir, tmp_path, PAGE_BUDGET_CONFIG="page-budget.json")
    assert outcome.returncode == 0, outcome.output
    assert outcome.github_output == "enabled=true\n"
    assert outcome.github_env == f"PERF_RESULTS_PATH={tmp_path / 'runner-temp' / 'page-budget-results.jsonl'}\n"


def test_a_caller_results_path_is_kept(tmp_path: Path) -> None:
    """A product that already sets PERF_RESULTS_PATH keeps its own file."""
    workdir = tmp_path / "backend"
    workdir.mkdir()
    (workdir / "page-budget.json").write_text(json.dumps(BUDGET), encoding="utf-8")
    outcome = run_step(
        "e2e.yml", PAGE_SETUP_STEP, workdir, tmp_path, PAGE_BUDGET_CONFIG="page-budget.json", PERF_RESULTS_PATH="/x/perf.jsonl"
    )
    assert outcome.github_env == "PERF_RESULTS_PATH=/x/perf.jsonl\n"


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
@pytest.mark.parametrize("enforce", [False, True])
def test_pages_within_budget_pass(tmp_path: Path, name: str, enforce: bool) -> None:
    """Pages at or under their ceilings pass and land in the job summary."""
    outcome = run_page_gate(tmp_path, name, budget=BUDGET, results=[report("home", 10, 3), report("board", 5, 1)], enforce=enforce)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::" not in outcome.output
    assert "| home | 10 | 10 | 3 | 3 | within |" in outcome.summary


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_a_page_breach_warns_by_default(tmp_path: Path, name: str) -> None:
    """Warn-only is the default, so a breach is a warning and the step passes."""
    outcome = run_page_gate(tmp_path, name, budget=BUDGET, results=[report("home", 11, 3), report("board", 5, 1)], enforce=False)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::Page-load budget: home request count 11 is over its ceiling of 10." in outcome.output
    assert "| home | 11 | 10 | 3 | 3 | over |" in outcome.summary


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_a_page_breach_fails_when_enforced(tmp_path: Path, name: str) -> None:
    """With enforce-page-budget a deeper waterfall fails the step."""
    outcome = run_page_gate(tmp_path, name, budget=BUDGET, results=[report("home", 9, 3), report("board", 5, 5)], enforce=True)
    assert outcome.returncode == 1
    assert "::error::Page-load budget: board waterfall depth 5 is over its ceiling of 4." in outcome.output


def test_the_worst_reading_of_a_page_is_gated(tmp_path: Path) -> None:
    """A page measured under several network profiles is held to its worst reading."""
    results = [report("home", 4, 1), report("home", 12, 2), report("home", 6, 1), report("board", 5, 1)]
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 1
    assert "home request count 12" in outcome.output


def test_an_unmeasured_budgeted_page_fails_when_enforced(tmp_path: Path) -> None:
    """Deleting a page's test must not quietly pass an enforced gate."""
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=[report("home", 1, 1)], enforce=True)
    assert outcome.returncode == 1
    assert "::error::Page-load budget: board was not measured." in outcome.output


def test_no_results_file_warns_when_not_enforced(tmp_path: Path) -> None:
    """A suite that recorded nothing is reported, not failed, while warn-only."""
    outcome = run_page_gate(tmp_path, "e2e-local.yml", budget=BUDGET, results=None, enforce=False)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::Page-load budget: home was not measured." in outcome.output


def test_an_unbudgeted_page_is_listed_but_not_gated(tmp_path: Path) -> None:
    """A measured page with no ceiling shows in the summary without failing."""
    results = [report("home", 1, 1), report("board", 1, 1), report("triage", 99, 9)]
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "| triage | 99 | - | 9 | - | no budget |" in outcome.summary


@pytest.mark.parametrize(
    "budget",
    [
        [],
        {"pages": {}},
        {"pages": {"home": {"max_requests": 10}}},
        {"pages": {"home": {"max_requests": 10, "max_depth": 0}}},
        {"pages": {"home": {"max_requests": "10", "max_depth": 3}}},
        {"pages": {"home": {"max_requests": 10, "max_depth": 3, "max_ms": 900}}},
        {"pages": BUDGET["pages"], "extra": True},
    ],
)
@pytest.mark.parametrize("enforce", [False, True])
def test_a_bad_page_budget_always_fails(tmp_path: Path, budget: object, enforce: bool) -> None:
    """A malformed budget exits 2 even while warn-only, because it is a bug and not a regression."""
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=budget, results=[report("home", 1, 1)], enforce=enforce)
    assert outcome.returncode == 2
    assert "::error::Page-load budget:" in outcome.output


def test_a_malformed_results_line_fails(tmp_path: Path) -> None:
    """A report without integer measurements is a suite bug and fails the step."""
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=[{"page": "home", "request_count": "x"}], enforce=False)
    assert outcome.returncode == 2


def test_e2e_local_reports_an_enforced_page_breach_as_a_suite_failure() -> None:
    """e2e-local's suite step may fail without failing the job, so the gate folds into its outcome."""
    gate = find_step("e2e-local.yml", PAGE_GATE_STEP)
    assert gate["continue-on-error"] is True
    folded = "${{ steps.page-budget.outcome == 'failure' && 'failure' || steps.suite.outcome }}"
    for step_name in ("Publish the check run", "Report the suite outcome"):
        env = find_step("e2e-local.yml", step_name)["env"]
        assert isinstance(env, dict)
        assert env["SUITE_OUTCOME"] == folded


def test_e2e_fails_its_job_and_so_its_check_on_an_enforced_breach() -> None:
    """e2e.yml concludes its check from the job status, so the gate must fail the job."""
    gate = find_step("e2e.yml", PAGE_GATE_STEP)
    assert "continue-on-error" not in gate
    assert str(gate["if"]).startswith("always() && steps.deploy-recheck.outputs.yield != 'true'")
