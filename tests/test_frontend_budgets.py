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
CI_BASELINE = {
    "run_id": 12345,
    "runner": "ubuntu24",
    "date": "2026-12-17",
    "pages": {"home": {"ready_ms": 1200, "lcp_ms": 1100, "inp_ms": None}, "board": {"ready_ms": 1600, "lcp_ms": 2400, "inp_ms": 150}},
}
UNBASELINED_BUDGET = {
    "runs": 3,
    "pages": {
        "home": {"max_ready_ms": 1500, "max_lcp_ms": 2500, "max_requests": 10, "max_depth": 3},
        "board": {"max_ready_ms": 2000, "max_lcp_ms": 3000, "max_inp_ms": 200},
    },
}
BUDGET = {**UNBASELINED_BUDGET, "baseline": CI_BASELINE}
LEGACY_BUDGET = {"pages": {"home": {"max_requests": 10, "max_depth": 3}, "board": {"max_requests": 20, "max_depth": 4}}}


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
    assert "Deprecated" in str(declared["enforce-bundle-budget"]["description"])


def test_bundle_budget_runs_after_the_build_only_when_there_is_one() -> None:
    """The CLI reads the manifest the build writes, so the step follows the build."""
    jobs = load("typescript-ci.yml")["jobs"]
    assert isinstance(jobs, dict)
    names = [step.get("name") for step in jobs["typescript-ci"]["steps"]]
    assert names.index(BUNDLE_STEP) == names.index("Build") + 1
    assert find_step("typescript-ci.yml", BUNDLE_STEP)["if"] == (
        "${{ !cancelled() && steps.build.outcome == 'success' }}"
    )


def test_no_bundle_budget_file_skips_the_check(tmp_path: Path) -> None:
    """Without bundle-budget.json the CLI is never called, even when it is installed."""
    outcome, calls = run_bundle(tmp_path, exit_code=1, enforce=False, with_config=False)
    assert outcome.returncode == 0, outcome.output
    assert calls == []
    assert "skipped" in outcome.output


@pytest.mark.parametrize("enforce", [False, True])
def test_a_bundle_within_budget_passes(tmp_path: Path, enforce: bool) -> None:
    """A clean build passes and the CLI gets the agreed arguments."""
    outcome, calls = run_bundle(tmp_path, exit_code=0, enforce=enforce)
    assert outcome.returncode == 0, outcome.output
    assert calls == ["--config bundle-budget.json --dist dist --summary"]


@pytest.mark.parametrize("enforce", [False, True])
def test_a_bundle_breach_is_reported_and_never_fails(tmp_path: Path, enforce: bool) -> None:
    """Bundle bytes are a proxy, so a breach is a warning even with enforce-bundle-budget."""
    outcome, _ = run_bundle(tmp_path, exit_code=1, enforce=enforce)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::The bundle is over its budget" in outcome.output
    assert "::error::" not in outcome.output


def test_enforce_bundle_budget_emits_a_deprecation_notice(tmp_path: Path) -> None:
    """The input is still accepted, but says it has no effect."""
    outcome, _ = run_bundle(tmp_path, exit_code=0, enforce=True)
    assert "::notice::enforce-bundle-budget is deprecated and has no effect." in outcome.output
    quiet, _ = run_bundle(tmp_path / "quiet", exit_code=0, enforce=False)
    assert "deprecated" not in quiet.output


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
    run_id: str = "",
) -> Outcome:
    """Run the page-load budget gate step in a fixture e2e directory.

    Args:
        tmp_path: A scratch directory.
        name: The workflow's file name.
        budget: The page budget document written to page-budget.json.
        results: The reports the suite appended, or None for no results file.
        enforce: The enforce-page-budget input.
        run_id: The GITHUB_RUN_ID the runner sets, empty for none.

    Returns:
        The finished step.
    """
    workdir = tmp_path / "backend"
    workdir.mkdir(parents=True)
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
        GITHUB_RUN_ID=run_id,
        ImageOS="ubuntu24",
    )


def report(
    page: str,
    run: int,
    ready: float | None = 1000,
    lcp: float | None = 1200,
    inp: float | None = None,
    *,
    requests: int = 5,
    depth: int = 2,
) -> dict[str, object]:
    """Build one suite measurement in the shape webbpulse.e2e.page_budget (PLAT-624) appends.

    Args:
        page: The page's name.
        run: The run's number.
        ready: Milliseconds until the page was ready, or None to leave it out.
        lcp: The largest contentful paint in milliseconds, or None to leave it out.
        inp: The interaction to next paint in milliseconds, or None when not measured.
        requests: The request count.
        depth: The waterfall depth.

    Returns:
        The report line.
    """
    line: dict[str, object] = {
        "page": page,
        "run": run,
        "inp_ms": inp,
        "request_count": requests,
        "waterfall_depth": depth,
        "network": "slow4g",
    }
    if ready is not None:
        line["ready_ms"] = ready
    if lcp is not None:
        line["lcp_ms"] = lcp
    return line


def runs(page: str, ready: list[float], lcp: float = 1200, inp: float | None = 100, **counts: int) -> list[dict[str, object]]:
    """Build one report per run of a page.

    Args:
        page: The page's name.
        ready: The ready time of each run.
        lcp: The LCP of every run.
        inp: The INP of every run.
        **counts: requests and depth for every run.

    Returns:
        The report lines, one per run.
    """
    return [report(page, number, value, lcp, inp, **counts) for number, value in enumerate(ready, start=1)]


def legacy_report(page: str, requests: int, depth: int) -> dict[str, object]:
    """Build one measurement in the count-only shape Standupless #1135 appends.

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
    for step_name in (PAGE_SETUP_STEP, PAGE_GATE_STEP):
        scripts = {name: find_step(name, step_name)["run"] for name in E2E_WORKFLOWS}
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
@pytest.mark.parametrize(("budget", "expected_runs"), [(BUDGET, 3), (LEGACY_BUDGET, 5), ({"runs": "x"}, 5)])
def test_a_page_budget_file_exports_the_results_path_and_runs(tmp_path: Path, name: str, budget: object, expected_runs: int) -> None:
    """With a budget file the suite is told where to append and how many runs to make, 5 by default."""
    workdir = tmp_path / "backend"
    workdir.mkdir()
    (workdir / "page-budget.json").write_text(json.dumps(budget), encoding="utf-8")
    outcome = run_step(name, PAGE_SETUP_STEP, workdir, tmp_path, PAGE_BUDGET_CONFIG="page-budget.json")
    assert outcome.returncode == 0, outcome.output
    assert outcome.github_output == "enabled=true\n"
    assert outcome.github_env == (
        f"PERF_RESULTS_PATH={tmp_path / 'runner-temp' / 'page-budget-results.jsonl'}\nPERF_RUNS={expected_runs}\n"
    )


def test_a_caller_results_path_is_kept(tmp_path: Path) -> None:
    """A product that already sets PERF_RESULTS_PATH keeps its own file."""
    workdir = tmp_path / "backend"
    workdir.mkdir()
    (workdir / "page-budget.json").write_text(json.dumps(BUDGET), encoding="utf-8")
    outcome = run_step(
        "e2e.yml", PAGE_SETUP_STEP, workdir, tmp_path, PAGE_BUDGET_CONFIG="page-budget.json", PERF_RESULTS_PATH="/x/perf.jsonl"
    )
    assert outcome.github_env.startswith("PERF_RESULTS_PATH=/x/perf.jsonl\n")


def summary_tables(summary: str) -> list[list[str]]:
    """Split the gate's job summary into its Markdown tables.

    Args:
        summary: What the gate appended to GITHUB_STEP_SUMMARY.

    Returns:
        Each table's page rows in order, without its header and divider.
    """
    tables: list[list[str]] = []
    for line in summary.splitlines():
        if line.startswith("| Page |"):
            tables.append([])
        elif line.startswith("| ") and tables:
            tables[-1].append(line)
    return tables


def table_rows(summary: str) -> list[str]:
    """Pick the page rows out of the gate's medians table.

    Args:
        summary: What the gate appended to GITHUB_STEP_SUMMARY.

    Returns:
        The medians table's page rows in order, without the header and divider.
    """
    return summary_tables(summary)[0]


def spread_rows(summary: str) -> list[str]:
    """Pick the page rows out of the gate's spread table.

    Args:
        summary: What the gate appended to GITHUB_STEP_SUMMARY.

    Returns:
        The spread table's page rows in order, without the header and divider.
    """
    return summary_tables(summary)[1]

def passing_results() -> list[dict[str, object]]:
    """Build three runs of both budgeted pages, all within their timing thresholds.

    Returns:
        The report lines.
    """
    return runs("home", [1400, 900, 1500], requests=10, depth=3) + runs("board", [1800, 1900, 1700])


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
@pytest.mark.parametrize("enforce", [False, True])
def test_pages_within_their_timing_thresholds_pass(tmp_path: Path, name: str, enforce: bool) -> None:
    """Medians at or under their thresholds pass and land in the job summary with the counts."""
    outcome = run_page_gate(tmp_path, name, budget=BUDGET, results=passing_results(), enforce=enforce)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::" not in outcome.output
    assert "| home | 3 | slow4g | 1400 / 1500 | 1200 / 2500 | 100 / - | 10 / 10 | 3 / 3 | within |" in outcome.summary
    assert "| board | 3 | slow4g | 1800 / 2000 | 1200 / 3000 | 100 / 200 | 5 / - | 2 / - | within |" in outcome.summary
    assert "Medians of 3 runs" in outcome.summary


def test_the_median_not_the_worst_run_is_gated(tmp_path: Path) -> None:
    """One slow outlier run does not fail a page whose median is within its threshold."""
    results = runs("home", [900, 9000, 1000, 1100, 950]) + runs("board", [1000, 1000, 1000])
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "| home | 5 | slow4g | 1000 / 1500 |" in outcome.summary


def test_an_even_number_of_runs_averages_the_middle_two(tmp_path: Path) -> None:
    """The median of an even run count is the mean of its middle readings."""
    results = runs("home", [1000, 1601, 1600, 1000]) + runs("board", [1000, 1000, 1000])
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "| home | 4 | slow4g | 1300 / 1500 |" in outcome.summary


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_a_timing_breach_warns_by_default(tmp_path: Path, name: str) -> None:
    """Warn-only is the default, so a slow median is a warning and the step passes."""
    results = runs("home", [1600, 1700, 1400]) + runs("board", [1000, 1000, 1000])
    outcome = run_page_gate(tmp_path, name, budget=BUDGET, results=results, enforce=False)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::Page-load budget: home median ready 1600 ms is over its threshold of 1500 ms." in outcome.output
    assert "| home | 3 | slow4g | 1600 / 1500 |" in outcome.summary
    assert table_rows(outcome.summary)[-1].endswith("| within |")


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
@pytest.mark.parametrize(
    ("results", "message"),
    [
        (runs("home", [1000] * 3, lcp=2600) + runs("board", [1000] * 3), "home median LCP 2600 ms is over its threshold of 2500 ms"),
        (runs("home", [1000] * 3) + runs("board", [1000] * 3, inp=250), "board median INP 250 ms is over its threshold of 200 ms"),
    ],
)
def test_a_timing_breach_fails_when_enforced(tmp_path: Path, name: str, results: list[dict[str, object]], message: str) -> None:
    """With enforce-page-budget a slow LCP or INP median fails the step."""
    outcome = run_page_gate(tmp_path, name, budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 1
    assert f"::error::Page-load budget: {message}." in outcome.output


@pytest.mark.parametrize("budget", [BUDGET, LEGACY_BUDGET])
def test_counts_over_their_ceilings_never_fail(tmp_path: Path, budget: dict[str, object]) -> None:
    """Request count and waterfall depth are proxies, reported next to the medians and never enforced."""
    results = runs("home", [1000] * 3, requests=99, depth=9) + runs("board", [1000] * 3, requests=99, depth=9)
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=budget, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "::error::" not in outcome.output
    warnings = [line for line in outcome.output.splitlines() if line.startswith("::warning::")]
    assert all('no "baseline" measured on the CI runner' in line for line in warnings), warnings
    assert "::notice::Page-load budget (not enforced): home median request count 99 is over its reported ceiling of 10." in outcome.output
    assert "99 / 10 | 9 / 3 |" in outcome.summary


def test_a_legacy_count_only_budget_is_report_only(tmp_path: Path) -> None:
    """A v3.98.0 count-only budget with count-only results still runs, and only reports."""
    results = [legacy_report("home", 40, 8), legacy_report("home", 12, 2), legacy_report("board", 5, 1)]
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=LEGACY_BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "| home | 2 | none | - / - | - / - | - / - | 26 / 10 | 5 / 3 | report only |" in outcome.summary


def test_a_legacy_budget_with_no_results_is_report_only(tmp_path: Path) -> None:
    """An unmeasured page with only count ceilings is listed, never a problem."""
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=LEGACY_BUDGET, results=None, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "| home | 0 | - | - / - | - / - | - / - | - / 10 | - / 3 | not measured |" in outcome.summary


def test_an_unmeasured_timed_page_fails_when_enforced(tmp_path: Path) -> None:
    """Deleting a page's test must not quietly pass an enforced gate."""
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=runs("home", [1000] * 3), enforce=True)
    assert outcome.returncode == 1
    assert "::error::Page-load budget: board was not measured." in outcome.output


def test_a_timing_never_measured_is_reported_and_does_not_fail(tmp_path: Path) -> None:
    """INP is null in every run today, so a gated INP threshold is reported as not measured."""
    results = runs("home", [1000] * 3) + runs("board", [1000] * 3, inp=None)
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "::notice::Page-load budget (not enforced): board INP was not measured in any run" in outcome.output
    assert "| board | 3 | slow4g | 1000 / 2000 | 1200 / 3000 | - / 200 | 5 / - | 2 / - | within, INP not measured |" in outcome.summary


def test_a_page_with_no_timing_samples_is_not_measured(tmp_path: Path) -> None:
    """A page whose every gated timing is null is reported as not measured and does not fail."""
    budget = {"runs": 3, "pages": {"home": {"max_lcp_ms": 2500}}}
    results = [report("home", number, 1000, None) for number in (1, 2, 3)]
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=budget, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert table_rows(outcome.summary)[-1].endswith("| not measured |")


def test_null_samples_are_left_out_of_the_median(tmp_path: Path) -> None:
    """A run with no LCP sample does not count towards the LCP median."""
    budget = {"runs": 3, "pages": {"home": {"max_lcp_ms": 2500}}}
    results = [report("home", 1, 1000, 2000), report("home", 2, 1000, None), report("home", 3, 1000, 2600)]
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=budget, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "| home | 3 | slow4g | 1000 / - | 2300 / 2500 |" in outcome.summary


def test_fewer_runs_than_configured_fails_when_enforced(tmp_path: Path) -> None:
    """A median over fewer runs than the budget asks for is too noisy to pass."""
    results = runs("home", [1000, 1000]) + runs("board", [1000] * 3)
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 1
    assert "::error::Page-load budget: home was measured in 2 of 3 runs." in outcome.output


def test_no_results_file_warns_when_not_enforced(tmp_path: Path) -> None:
    """A suite that recorded nothing is reported, not failed, while warn-only."""
    outcome = run_page_gate(tmp_path, "e2e-local.yml", budget=BUDGET, results=None, enforce=False)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::Page-load budget: home was not measured." in outcome.output


def test_an_unbudgeted_page_is_listed_but_not_gated(tmp_path: Path) -> None:
    """A measured page with no budget shows in the summary without failing."""
    results = passing_results() + runs("triage", [9000] * 3, requests=99, depth=9)
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "| triage | 3 | slow4g | 9000 / - | 1200 / - | 100 / - | 99 / - | 9 / - | no budget |" in outcome.summary


@pytest.mark.parametrize(
    "budget",
    [
        [],
        {"pages": {}},
        {"runs": 5},
        {"runs": 0, "pages": BUDGET["pages"]},
        {"runs": True, "pages": BUDGET["pages"]},
        {"pages": {"home": 900}},
        {"pages": {"home": {"max_requests": 10, "max_depth": 0}}},
        {"pages": {"home": {"max_ready_ms": "900"}}},
        {"pages": {"home": {"max_ready_ms": 900.5}}},
        {"pages": {"home": {"max_inp_ms": None}}},
        {**UNBASELINED_BUDGET, "baseline": "run 12345"},
        {**UNBASELINED_BUDGET, "baseline": {**CI_BASELINE, "run_id": "12345"}},
        {**UNBASELINED_BUDGET, "baseline": {**CI_BASELINE, "runner": " "}},
        {**UNBASELINED_BUDGET, "baseline": {**CI_BASELINE, "date": "17/12/2026"}},
        {**UNBASELINED_BUDGET, "baseline": {**CI_BASELINE, "pages": []}},
        {**UNBASELINED_BUDGET, "baseline": {**CI_BASELINE, "pages": {"home": {"ready_ms": "fast"}}}},
    ],
)
@pytest.mark.parametrize("enforce", [False, True])
def test_a_bad_page_budget_always_fails(tmp_path: Path, budget: object, enforce: bool) -> None:
    """A malformed budget exits 2 even while warn-only, because it is a bug and not a regression."""
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=budget, results=runs("home", [1000] * 3), enforce=enforce)
    assert outcome.returncode == 2
    assert "::error::Page-load budget:" in outcome.output


def test_unknown_budget_keys_are_ignored(tmp_path: Path) -> None:
    """Keys the gate does not read, at the top or on a page, are left alone."""
    budget = {"runs": 3, "owner": "STUP", "pages": {"home": {"max_ready_ms": 1500, "note": "baseline"}, "board": {}}}
    results = runs("home", [1000] * 3) + runs("board", [1000] * 3)
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=budget, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "| board | 3 | slow4g | 1000 / - | 1200 / - | 100 / - | 5 / - | 2 / - | report only |" in outcome.summary


def test_extra_results_fields_are_ignored(tmp_path: Path) -> None:
    """The helper adds diagnostics such as browser and critical_path, which the gate does not reject."""
    extras = {"browser": "chromium", "duplicates": [], "fan_outs": 2, "critical_path": ["/api"], "server_wait_ms": 40}
    results = [{**line, **extras} for line in passing_results()]
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output


def test_enforced_timing_on_an_unthrottled_network_warns(tmp_path: Path) -> None:
    """Gating on network none measures a machine, not a user, so the gate says so."""
    results = [{**line, "network": "none"} for line in passing_results()]
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::Page-load budget: timing is enforced, but board, home ran with network none." in outcome.output
    assert "| home | 3 | none |" in outcome.summary
    relaxed = run_page_gate(tmp_path / "relaxed", "e2e.yml", budget=BUDGET, results=results, enforce=False)
    assert "network none" not in relaxed.output


@pytest.mark.parametrize(
    "line",
    [
        {"page": "home", "request_count": "x", "waterfall_depth": 1},
        {"page": "home", "request_count": 1},
        {"request_count": 1, "waterfall_depth": 1},
        {"page": "home", "run": "1", "request_count": 1, "waterfall_depth": 1},
        {"page": "home", "ready_ms": "fast", "request_count": 1, "waterfall_depth": 1},
        {"page": "home", "lcp_ms": -1, "request_count": 1, "waterfall_depth": 1},
        {"page": "home", "inp_ms": True, "request_count": 1, "waterfall_depth": 1},
        {"page": "home", "network": 4, "request_count": 1, "waterfall_depth": 1},
    ],
)
@pytest.mark.parametrize("enforce", [False, True])
def test_a_malformed_results_line_always_fails(tmp_path: Path, line: dict[str, object], enforce: bool) -> None:
    """A report with mistyped measurements is a suite bug and fails the step."""
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=[line], enforce=enforce)
    assert outcome.returncode == 2
    assert "::error::Page-load budget:" in outcome.output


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


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_an_enforced_budget_without_a_ci_baseline_reports_and_passes(tmp_path: Path, name: str) -> None:
    """Thresholds set by hand or on a laptop gate nothing until a CI run's medians are recorded (PLAT-726)."""
    results = runs("home", [1600, 1700, 1400], lcp=2600) + runs("board", [1000] * 2)
    outcome = run_page_gate(tmp_path, name, budget=UNBASELINED_BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "::error::" not in outcome.output
    assert 'enforce-page-budget is true, but page-budget.json has no "baseline" measured on the CI runner' in outcome.output
    assert "::warning::Page-load budget: home median ready 1600 ms is over its threshold of 1500 ms." in outcome.output
    assert "::warning::Page-load budget: board was measured in 2 of 3 runs." in outcome.output
    assert "### Page-load budget (report-only, no CI baseline)" in outcome.summary
    assert "| home | 3 | slow4g | 1600 / 1500 | 2600 / 2500 |" in outcome.summary


def test_the_summary_prints_the_measured_baseline_to_copy_in(tmp_path: Path) -> None:
    """The measured medians come out in the budget file's own baseline shape, and validate as one."""
    results = runs("home", [1400, 900, 1500], lcp=1250.4, inp=None) + runs("board", [1800, 1900, 1700])
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=UNBASELINED_BUDGET, results=results, enforce=True, run_id="987654")
    block = outcome.summary.split("```json\n", 1)[1].split("\n```", 1)[0]
    baseline = json.loads("{" + block + "}")["baseline"]
    assert baseline["run_id"] == 987654
    assert baseline["runner"] == "ubuntu24"
    assert baseline["pages"] == {
        "home": {"ready_ms": 1400, "lcp_ms": 1250, "inp_ms": None},
        "board": {"ready_ms": 1800, "lcp_ms": 1200, "inp_ms": 100},
    }
    copied = run_page_gate(tmp_path / "copied", "e2e.yml", budget={**UNBASELINED_BUDGET, "baseline": baseline}, results=results, enforce=True)
    assert copied.returncode == 0, copied.output
    assert "### Page-load budget (enforced)" in copied.summary
    assert "CI baseline: run 987654 on ubuntu24" in copied.summary


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_an_enforced_budget_with_a_ci_baseline_fails_on_a_breach(tmp_path: Path, name: str) -> None:
    """With a CI baseline recorded, a slow ready median fails the step as it always has."""
    results = runs("home", [1600, 1700, 1400]) + runs("board", [1000] * 3)
    outcome = run_page_gate(tmp_path, name, budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 1
    assert "::error::Page-load budget: home median ready 1600 ms is over its threshold of 1500 ms." in outcome.output
    assert 'no "baseline"' not in outcome.output
    assert "### Page-load budget (enforced)" in outcome.summary


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_an_enforced_budget_with_a_ci_baseline_passes_within_budget(tmp_path: Path, name: str) -> None:
    """With a CI baseline recorded and every median within its threshold, the enforced step passes cleanly."""
    outcome = run_page_gate(tmp_path, name, budget=BUDGET, results=passing_results(), enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::" not in outcome.output
    assert "### Page-load budget (enforced)" in outcome.summary


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_the_inputs_document_the_ci_baseline(name: str) -> None:
    """Callers learn the baseline's shape and that enforcement waits for it from the input descriptions."""
    declared = inputs(name)
    assert '"baseline": {"run_id": <int>' in str(declared["page-budget-config"]["description"])
    assert "report-only" in str(declared["enforce-page-budget"]["description"])


def calibrated(lines: list[dict[str, object]], benchmarks: list[float], rates: list[float]) -> list[dict[str, object]]:
    """Add the harness's CPU calibration readings to each report line in turn.

    Args:
        lines: The report lines.
        benchmarks: The cpu_benchmark_ms of each line, cycled.
        rates: The cpu_rate of each line, cycled.

    Returns:
        The report lines with cpu_benchmark_ms and cpu_rate set.
    """
    return [
        {**line, "cpu_benchmark_ms": benchmarks[index % len(benchmarks)], "cpu_rate": rates[index % len(rates)]}
        for index, line in enumerate(lines)
    ]


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_the_summary_reports_the_spread_over_the_runs(tmp_path: Path, name: str) -> None:
    """Each page's ready and LCP spread is a second table under the medians, in budget order then unbudgeted."""
    results = (
        [report("home", number, ready, lcp) for number, (ready, lcp) in enumerate([(1400, 1000), (900, 1100), (1500, 1300)], start=1)]
        + runs("board", [1000, 1200, 1100, 2000, 1300])
        + runs("triage", [700])
    )
    outcome = run_page_gate(tmp_path, name, budget=BUDGET, results=results, enforce=False)
    assert outcome.returncode == 0, outcome.output
    assert "Spread over the runs" in outcome.summary
    assert (
        "| Page | Runs | Ready min / p50 / p90 / max | LCP min / p50 / p90 / max | CPU benchmark ms (median) | CPU throttle rate (median) |"
        in outcome.summary
    )
    assert spread_rows(outcome.summary) == [
        "| home | 3 | 900 / 1400 / 1480 / 1500 | 1000 / 1100 / 1260 / 1300 | - | - |",
        "| board | 5 | 1000 / 1200 / 1720 / 2000 | 1200 / 1200 / 1200 / 1200 | - | - |",
        "| triage | 1 | 700 / 700 / 700 / 700 | 1200 / 1200 / 1200 / 1200 | - | - |",
    ]
    assert "Spread over the runs:" in outcome.output
    assert "| home | 3 | 900 / 1400 / 1480 / 1500 |" in outcome.output
    assert table_rows(outcome.summary)[0].startswith("| home | 3 | slow4g | 1400 / 1500 |")


def test_the_spread_lists_an_unmeasured_page_with_dashes(tmp_path: Path) -> None:
    """A budgeted page the suite never measured shows zero runs and no spread."""
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=runs("home", [1000] * 3), enforce=False)
    assert spread_rows(outcome.summary)[1] == "| board | 0 | - | - | - | - |"


def test_the_spread_skips_null_samples(tmp_path: Path) -> None:
    """A page with no LCP sample in any run shows a dash for its LCP spread."""
    results = [report("home", number, 1000, None) for number in (1, 2, 3)] + runs("board", [1000] * 3)
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=False)
    assert spread_rows(outcome.summary)[0] == "| home | 3 | 1000 / 1000 / 1000 / 1000 | - | - | - |"


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_the_cpu_calibration_medians_are_reported_and_never_gated(tmp_path: Path, name: str) -> None:
    """cpu_benchmark_ms and cpu_rate show as medians in the spread table and never fail an enforced gate."""
    results = calibrated(passing_results(), [80, 120.5, 100], [4, 2.5, 3.5])
    outcome = run_page_gate(tmp_path, name, budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "::warning::" not in outcome.output
    assert spread_rows(outcome.summary)[0].endswith("| 100 | 3.5 |")
    assert spread_rows(outcome.summary)[1].endswith("| 100 | 3.5 |")
    assert table_rows(outcome.summary)[0] == "| home | 3 | slow4g | 1400 / 1500 | 1200 / 2500 | 100 / - | 10 / 10 | 3 / 3 | within |"


def test_extreme_cpu_calibration_does_not_change_the_gate(tmp_path: Path) -> None:
    """A slow benchmark or high rate never turns a breach into a pass or a pass into a breach."""
    breach = runs("home", [1600, 1700, 1400]) + runs("board", [1000] * 3)
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=calibrated(breach, [9000], [20]), enforce=True)
    assert outcome.returncode == 1
    assert "::error::Page-load budget: home median ready 1600 ms is over its threshold of 1500 ms." in outcome.output
    assert spread_rows(outcome.summary)[0].endswith("| 9000 | 20 |")


def test_null_cpu_calibration_readings_are_left_out(tmp_path: Path) -> None:
    """A null cpu_benchmark_ms or cpu_rate is allowed and does not count towards its median."""
    lines = passing_results()
    results = [{**line, "cpu_benchmark_ms": None, "cpu_rate": None} for line in lines[:1]] + calibrated(lines[1:], [50], [2])
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert spread_rows(outcome.summary)[0].endswith("| 50 | 2 |")


@pytest.mark.parametrize(
    "extra",
    [
        {"cpu_benchmark_ms": "fast"},
        {"cpu_benchmark_ms": -1},
        {"cpu_benchmark_ms": True},
        {"cpu_rate": "4x"},
        {"cpu_rate": -0.5},
        {"cpu_rate": False},
        {"cpu_rate": [4]},
    ],
)
@pytest.mark.parametrize("enforce", [False, True])
def test_a_malformed_cpu_calibration_reading_always_fails(tmp_path: Path, extra: dict[str, object], enforce: bool) -> None:
    """A mistyped CPU calibration reading is a harness bug and fails the step like any other field."""
    results = [{**line, **extra} for line in passing_results()]
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=BUDGET, results=results, enforce=enforce)
    assert outcome.returncode == 2
    field_name = next(iter(extra))
    assert f"::error::Page-load budget: {tmp_path / 'results.jsonl'} line 1 {field_name} must be a non-negative number or null." in outcome.output


def test_the_cpu_benchmark_target_budget_key_is_ignored_by_the_gate(tmp_path: Path) -> None:
    """cpu_benchmark_target_ms configures the harness, so the gate accepts it and gates as before."""
    budget = {**BUDGET, "cpu_benchmark_target_ms": 100}
    outcome = run_page_gate(tmp_path, "e2e.yml", budget=budget, results=passing_results(), enforce=True)
    assert outcome.returncode == 0, outcome.output
    assert "### Page-load budget (enforced)" in outcome.summary


@pytest.mark.parametrize("name", E2E_WORKFLOWS)
def test_the_inputs_document_the_cpu_calibration(name: str) -> None:
    """Callers learn about cpu_benchmark_target_ms and the reported CPU fields from the input description."""
    description = str(inputs(name)["page-budget-config"]["description"])
    assert '"cpu_benchmark_target_ms": <positive number>' in description
    assert '"cpu_benchmark_ms" and "cpu_rate"' in description
