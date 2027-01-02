"""One run of the shared language CI reports every failed check (PLAT-1132)."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Literal

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
TOKEN = re.compile(
    r"\s*(?:('(?:[^']|'')*')|(&&|\|\||==|!=|!|\(|\))|(\d+)|([A-Za-z_][\w.-]*)(\(\))?)"
)
OPERATORS = {"&&": " and ", "||": " or ", "!": " not "}
SUMMARY = "List the failed checks"
PUT_BACK = "Put the CI tooling back for the post steps"
TYPESCRIPT_CHECKS = [
    "Check circular imports",
    "Lint",
    "Format check",
    "Type check",
    "Unit tests",
    "Gate the unit test coverage",
    "Build",
    "Check the bundle budget",
]
PYTHON_CHECKS = [
    "Ruff check",
    "Ruff format check",
    "Extra lint commands",
    "Type check",
    "Security scans",
]
TYPESCRIPT_INPUTS: dict[str, str] = {
    "affected-tests": "off",
    "audit-level": "high",
    "codeartifact-domain": "webbpulse",
    "circular-imports-path": "src/",
    "lint-command": "lint",
    "format-check-command": "format",
    "typecheck-command": "typecheck",
    "test-command": "test",
    "vitest-shards": "1",
    "vitest-shard-target-seconds": "",
    "coverage_min_lines": "80",
    "coverage_min_branches": "",
    "build-command": "build",
}
PYTHON_INPUTS: dict[str, str] = {
    "ruff-target": ".",
    "lint-commands": "check",
    "combine-static-checks": "true",
    "typecheck-command": "pyright",
    "security-commands": "bandit",
}

Outcome = Literal["success", "failure", "skipped", "cancelled"]
Step = dict[str, object]


@cache
def job_steps(workflow: str, job: str) -> list[Step]:
    """Return the steps of one job.

    Args:
        workflow: The workflow's file name.
        job: The job's key.

    Returns:
        The step mappings in order.
    """
    document = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    return document["jobs"][job]["steps"]


def find_step(workflow: str, job: str, name: str) -> Step:
    """Return one step by name.

    Args:
        workflow: The workflow's file name.
        job: The job's key.
        name: The step's name.

    Returns:
        The step mapping.
    """
    return next(step for step in job_steps(workflow, job) if step.get("name") == name)


def evaluate(expression: str, context: dict[str, str], functions: dict[str, bool]) -> object:
    """Evaluate a GitHub Actions expression.

    Args:
        expression: The expression, with or without the ${{ }} wrapper.
        context: Values by context path, where a missing path is empty.
        functions: The value of each status function.

    Returns:
        The expression's value.

    Raises:
        ValueError: If the expression holds a token this evaluator does not know.
    """
    body = expression.strip().removeprefix("${{").removesuffix("}}").strip()
    pieces: list[str] = []
    position = 0
    while position < len(body):
        match = TOKEN.match(body, position)
        if match is None:
            message = f"cannot evaluate {body[position:]!r}"
            raise ValueError(message)
        literal, operator, number, name, call = match.groups()
        position = match.end()
        if literal is not None:
            pieces.append(repr(literal[1:-1].replace("''", "'")))
        elif operator is not None:
            pieces.append(OPERATORS.get(operator, operator))
        elif number is not None:
            pieces.append(repr(number))
        elif call:
            pieces.append(repr(functions[name]))
        else:
            pieces.append(repr(context.get(name, "")))
    return eval("".join(pieces), {"__builtins__": {}})  # noqa: S307


@dataclass
class Run:
    """The simulated result of one job.

    Attributes:
        outcomes: Each step's outcome by name, the last one winning for a repeated name.
        context: The expression context after the last step.
        red: Whether the job failed.
    """

    outcomes: dict[str, Outcome] = field(default_factory=dict)
    context: dict[str, str] = field(default_factory=dict)
    red: bool = False

    def ran(self, names: list[str]) -> list[str]:
        """Return which of the named steps ran.

        Args:
            names: Step names.

        Returns:
            The names that were not skipped, in the order given.
        """
        return [name for name in names if self.outcomes[name] != "skipped"]


def simulate(
    steps: list[Step],
    inputs: dict[str, str],
    *,
    failing: frozenset[str] = frozenset(),
    skipped: frozenset[str] = frozenset(),
    cancelled_at: str | None = None,
) -> Run:
    """Walk a job's steps the way the runner does, honouring every step condition.

    Args:
        steps: The job's steps.
        inputs: The workflow inputs by name.
        failing: Names of the steps that fail when they run.
        skipped: Names of the steps the runner skips whatever their condition says.
        cancelled_at: The step during which the run is cancelled.

    Returns:
        The job's simulated result.
    """
    run = Run(context={f"inputs.{name}": value for name, value in inputs.items()})
    cancelled = False
    for step in steps:
        name = str(step.get("name"))
        condition = str(step.get("if", "success()"))
        functions = {
            "always": True,
            "cancelled": cancelled,
            "failure": run.red and not cancelled,
            "success": not run.red and not cancelled,
        }
        explicit = any(f"{function}()" in condition for function in functions)
        due = bool(evaluate(condition, run.context, functions))
        due = due and (explicit or functions["success"]) and name not in skipped
        outcome: Outcome = "skipped"
        if due:
            outcome = "failure" if name in failing else "success"
        if due and name == cancelled_at:
            outcome = "cancelled"
            cancelled = True
        if outcome == "failure" and not step.get("continue-on-error"):
            run.red = True
        run.outcomes[name] = outcome
        if "id" in step:
            run.context[f"steps.{step['id']}.outcome"] = outcome
    return run


def typescript(
    *,
    failing: frozenset[str] = frozenset(),
    skipped: frozenset[str] = frozenset(),
    cancelled_at: str | None = None,
    **inputs: str,
) -> Run:
    """Simulate the main job of typescript-ci.yml.

    Args:
        failing: Names of the steps that fail when they run.
        skipped: Names of the steps the runner skips whatever their condition says.
        cancelled_at: The step during which the run is cancelled.
        **inputs: Input overrides, with underscores for hyphens.

    Returns:
        The job's simulated result.
    """
    overrides = {name.replace("_", "-"): value for name, value in inputs.items()}
    return simulate(
        job_steps("typescript-ci.yml", "typescript-ci"),
        TYPESCRIPT_INPUTS | overrides,
        failing=failing,
        skipped=skipped,
        cancelled_at=cancelled_at,
    )


def python_lint(*, failing: frozenset[str] = frozenset(), cancelled_at: str | None = None) -> Run:
    """Simulate the lint job of python-ci.yml.

    Args:
        failing: Names of the steps that fail when they run.
        cancelled_at: The step during which the run is cancelled.

    Returns:
        The job's simulated result.
    """
    return simulate(
        job_steps("python-ci.yml", "lint"),
        PYTHON_INPUTS,
        failing=failing,
        cancelled_at=cancelled_at,
    )


def run_script(
    step: Step, tmp_path: Path, env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run a step's script as the runner's default shell does.

    Args:
        step: The step to run.
        tmp_path: A directory for the job summary.
        env: The step's environment.

    Returns:
        The finished process and the job summary it wrote.
    """
    summary = tmp_path / "summary.md"
    summary.touch()
    process = subprocess.run(  # noqa: S603
        ["/bin/bash", "-e", "-c", str(step["run"])],
        env={"PATH": os.environ["PATH"], "GITHUB_STEP_SUMMARY": str(summary), **env},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return process, summary.read_text(encoding="utf-8")


def listed_failures(workflow: str, job: str, run: Run, tmp_path: Path) -> list[str]:
    """Run the summary step for a simulated job and return the checks it lists.

    Args:
        workflow: The workflow's file name.
        job: The job's key.
        run: The simulated job.
        tmp_path: A directory for the job summary.

    Returns:
        The listed check names in order.
    """
    step = find_step(workflow, job, SUMMARY)
    env = step["env"]
    assert isinstance(env, dict)
    outcomes = re.sub(
        r"\$\{\{ (.*?) \}\}",
        lambda match: run.context.get(match[1], ""),
        str(env["OUTCOMES"]),
    )
    process, summary = run_script(step, tmp_path, {"OUTCOMES": outcomes})
    assert process.returncode == 0, process.stderr
    return [line.removeprefix("- ") for line in summary.splitlines() if line.startswith("- ")]


def test_a_green_typescript_run_runs_every_check() -> None:
    """With nothing failing, every check runs, the job is green and no summary is written."""
    run = typescript()
    assert run.ran(TYPESCRIPT_CHECKS) == TYPESCRIPT_CHECKS
    assert not run.red
    assert run.outcomes[SUMMARY] == "skipped"


def test_two_failed_typescript_checks_are_both_reported(tmp_path: Path) -> None:
    """A lint failure does not hide a type error, and the job is red and names both."""
    run = typescript(failing=frozenset({"Lint", "Type check"}))
    assert run.ran(TYPESCRIPT_CHECKS) == TYPESCRIPT_CHECKS
    assert run.red
    listed = listed_failures("typescript-ci.yml", "typescript-ci", run, tmp_path)
    assert listed == ["Lint", "Type check"]


@pytest.mark.parametrize("check", TYPESCRIPT_CHECKS)
def test_any_failed_typescript_check_turns_the_job_red(check: str, tmp_path: Path) -> None:
    """No check's failure is swallowed, and each one is listed."""
    run = typescript(failing=frozenset({check}))
    assert run.red
    assert listed_failures("typescript-ci.yml", "typescript-ci", run, tmp_path) == [check]


@pytest.mark.parametrize(
    "setup_step",
    [
        "Check out the repository",
        "Move the check tooling out of the workspace",
        "Set up Node.js and install dependencies",
        "Move the CI tooling out of the workspace",
    ],
)
def test_no_typescript_check_runs_after_a_failed_setup(setup_step: str) -> None:
    """A failed install or tooling move leaves the job red with no check run."""
    run = typescript(failing=frozenset({setup_step, "Confirm the setup finished"}))
    assert run.ran(TYPESCRIPT_CHECKS) == []
    assert run.red


@pytest.mark.parametrize("how", ["failing", "skipped"])
def test_no_typescript_check_runs_unless_the_npm_login_is_removed(
    how: Literal["failing", "skipped"], tmp_path: Path
) -> None:
    """The gate step fails on a logout that failed or was skipped, and no check runs."""
    logout = frozenset({"Remove the npm login"})
    gate = frozenset({"Confirm the setup finished"})
    run = (
        typescript(failing=logout | gate)
        if how == "failing"
        else typescript(failing=gate, skipped=logout)
    )
    process = run_gate(tmp_path, logout=run.outcomes["Remove the npm login"])
    assert process.returncode == 1
    assert "The npm login was not removed" in process.stdout
    assert run.ran(TYPESCRIPT_CHECKS) == []
    assert run.red


def run_gate(
    tmp_path: Path,
    *,
    moved: str = "success",
    affected: str = "skipped",
    login_used: str = "true",
    logout: str = "success",
) -> subprocess.CompletedProcess[str]:
    """Run the setup gate's script.

    Args:
        tmp_path: A working directory.
        moved: The outcome of the tooling move.
        affected: The outcome of the affected-tests input check.
        login_used: Whether the job logged in to CodeArtifact.
        logout: The outcome of the npm logout.

    Returns:
        The finished process.
    """
    step = find_step("typescript-ci.yml", "typescript-ci", "Confirm the setup finished")
    env = {
        "TOOLING_MOVED": moved,
        "AFFECTED_INPUT": affected,
        "NPM_LOGIN_USED": login_used,
        "NPM_LOGOUT": logout,
    }
    assert isinstance(step["env"], dict)
    assert set(step["env"]) == set(env)
    return run_script(step, tmp_path, env)[0]


@pytest.mark.parametrize(
    ("outcomes", "passes"),
    [
        ({}, True),
        ({"login_used": "false", "logout": "skipped"}, True),
        ({"logout": "skipped"}, False),
        ({"logout": "failure"}, False),
        ({"logout": ""}, False),
        ({"login_used": "", "logout": "skipped"}, False),
        ({"moved": "failure"}, False),
        ({"moved": "skipped"}, False),
        ({"moved": ""}, False),
        ({"affected": "failure"}, False),
    ],
)
def test_the_setup_gate_fails_closed(
    tmp_path: Path, outcomes: dict[str, str], *, passes: bool
) -> None:
    """Only a finished move and a finished or unneeded logout open the gate."""
    assert (run_gate(tmp_path, **outcomes).returncode == 0) is passes


def test_a_failed_audit_still_removes_the_login_and_runs_the_checks(tmp_path: Path) -> None:
    """A vulnerable dependency neither hides the checks nor leaves the npm token behind."""
    audit = "Audit dependencies for vulnerabilities"
    run = typescript(failing=frozenset({audit}))
    assert run.outcomes["Remove the npm login"] == "success"
    assert run.ran(TYPESCRIPT_CHECKS) == TYPESCRIPT_CHECKS
    assert run.red
    assert listed_failures("typescript-ci.yml", "typescript-ci", run, tmp_path) == [audit]


AFFECTED_SELECTION = "Select the affected tests"


def test_the_affected_selection_runs_after_the_setup_gate() -> None:
    """The selection loads the caller's test config, so it waits for the npm logout."""
    names = [str(step.get("name")) for step in job_steps("typescript-ci.yml", "typescript-ci")]
    assert names.index("Remove the npm login") < names.index("Confirm the setup finished")
    assert names.index("Confirm the setup finished") < names.index(AFFECTED_SELECTION)
    assert names.index(AFFECTED_SELECTION) < names.index("Unit tests")
    assert typescript(affected_tests="report").outcomes[AFFECTED_SELECTION] == "success"


@pytest.mark.parametrize("how", ["failing", "skipped"])
def test_the_affected_selection_needs_the_npm_login_removed(
    how: Literal["failing", "skipped"],
) -> None:
    """A logout that failed or was skipped closes the gate, and the selection never runs."""
    logout = frozenset({"Remove the npm login"})
    gate = frozenset({"Confirm the setup finished"})
    run = (
        typescript(failing=logout | gate, affected_tests="report")
        if how == "failing"
        else typescript(failing=gate, skipped=logout, affected_tests="report")
    )
    assert run.outcomes[AFFECTED_SELECTION] == "skipped"
    assert run.red


def test_a_failed_audit_still_selects_the_affected_tests() -> None:
    """The selection is independent of the audit result, like the checks."""
    audit = frozenset({"Audit dependencies for vulnerabilities"})
    run = typescript(failing=audit, affected_tests="report")
    assert run.outcomes[AFFECTED_SELECTION] == "success"
    assert run.red


def test_checks_run_without_a_codeartifact_login() -> None:
    """A caller with no CodeArtifact domain skips the logout and still runs every check."""
    run = typescript(codeartifact_domain="")
    assert run.outcomes["Remove the npm login"] == "skipped"
    assert run.ran(TYPESCRIPT_CHECKS) == TYPESCRIPT_CHECKS


@pytest.mark.parametrize(
    ("failed", "dependent"),
    [
        ("Install madge from its lockfile", "Check circular imports"),
        ("Unit tests", "Gate the unit test coverage"),
        ("Apply the build environment", "Build"),
        ("Build", "Check the bundle budget"),
    ],
)
def test_real_dependencies_are_kept(failed: str, dependent: str) -> None:
    """A step that needs another one's result is skipped when that one fails."""
    run = typescript(failing=frozenset({failed}))
    assert run.outcomes[dependent] == "skipped"
    assert run.red


def test_nothing_typescript_runs_after_cancellation() -> None:
    """Cancelling during lint stops every later check and the summary."""
    run = typescript(cancelled_at="Lint")
    later = TYPESCRIPT_CHECKS[TYPESCRIPT_CHECKS.index("Lint") + 1 :]
    assert run.ran([*later, SUMMARY]) == []


def test_empty_inputs_skip_their_checks() -> None:
    """A check whose command is empty stays skipped and leaves the job green."""
    run = typescript(lint_command="", build_command="", test_command="", circular_imports_path="")
    assert run.ran(TYPESCRIPT_CHECKS) == ["Format check", "Type check"]
    assert not run.red


def test_two_failed_python_checks_are_both_reported(tmp_path: Path) -> None:
    """A ruff finding does not hide a later security finding in the combined job."""
    run = python_lint(failing=frozenset({"Ruff check", "Security scans"}))
    assert run.ran(PYTHON_CHECKS) == PYTHON_CHECKS
    assert run.red
    listed = listed_failures("python-ci.yml", "lint", run, tmp_path)
    assert listed == ["Ruff check", "Security scans"]


@pytest.mark.parametrize(
    "setup_step",
    ["Set up uv and install dependencies", "Move the CI tooling out of the workspace"],
)
def test_no_python_check_runs_after_a_failed_setup(setup_step: str, tmp_path: Path) -> None:
    """A failed install or tooling move leaves the job red with no check run."""
    run = python_lint(failing=frozenset({setup_step}))
    assert run.ran(PYTHON_CHECKS) == []
    assert run.red
    assert listed_failures("python-ci.yml", "lint", run, tmp_path) == []
    assert "Setup failed, so no check ran." in (tmp_path / "summary.md").read_text("utf-8")


def test_nothing_python_runs_after_cancellation() -> None:
    """Cancelling during ruff check stops the other checks and the summary."""
    run = python_lint(cancelled_at="Ruff check")
    assert run.ran([*PYTHON_CHECKS[1:], SUMMARY]) == []


@pytest.mark.parametrize(
    ("workflow", "job"), [("typescript-ci.yml", "typescript-ci"), ("python-ci.yml", "lint")]
)
def test_the_summary_reads_outcomes_only_and_runs_before_the_put_back(
    workflow: str, job: str
) -> None:
    """The summary never touches step outputs, which hold credentials, and every check has a line."""
    names = [step.get("name") for step in job_steps(workflow, job)]
    assert names[-2:] == [SUMMARY, PUT_BACK]
    step = find_step(workflow, job, SUMMARY)
    assert isinstance(step["env"], dict)
    lines = str(step["env"]["OUTCOMES"]).splitlines()
    assert list(step["env"]) == ["OUTCOMES"]
    assert all(re.fullmatch(r"\$\{\{ steps\.[a-z-]+\.outcome \}\} \S.*", line) for line in lines)
    by_id = {step["id"]: step["name"] for step in job_steps(workflow, job) if "id" in step}
    for line in lines:
        match = re.fullmatch(r"\$\{\{ steps\.([a-z-]+)\.outcome \}\} (.*)", line)
        assert match is not None
        assert by_id[match[1]] == match[2]


@pytest.mark.parametrize("workflow", ["typescript-ci.yml", "python-ci.yml"])
def test_no_check_uses_continue_on_error(workflow: str) -> None:
    """A tolerated failure would turn a red check green."""
    job, checks = (
        ("typescript-ci", TYPESCRIPT_CHECKS)
        if workflow == "typescript-ci.yml"
        else ("lint", PYTHON_CHECKS)
    )
    for name in checks:
        assert "continue-on-error" not in find_step(workflow, job, name)


COMMAND_STEPS = [
    (job, str(step["name"]), variable)
    for job in ("lint", "security")
    for step in job_steps("python-ci.yml", job)
    for variable in ("LINT_COMMANDS", "SECURITY_COMMANDS")
    if isinstance(env := step.get("env"), dict) and variable in env
]


def test_both_command_lists_are_covered() -> None:
    """The command list tests below reach the lint and the security commands."""
    assert {variable for _, _, variable in COMMAND_STEPS} == {
        "LINT_COMMANDS",
        "SECURITY_COMMANDS",
    }


@pytest.mark.parametrize(("job", "name", "variable"), COMMAND_STEPS)
def test_every_command_line_runs_and_each_failure_is_named(
    tmp_path: Path, job: str, name: str, variable: str
) -> None:
    """Two failing lines are both named, the lines between them run, and the step fails."""
    commands = "echo one; exit 3\n\necho two\necho three && false\n"
    step = find_step("python-ci.yml", job, name)
    process, summary = run_script(step, tmp_path, {variable: commands})
    assert process.returncode == 1
    assert [line for line in process.stdout.splitlines() if line in {"one", "two", "three"}] == [
        "one",
        "two",
        "three",
    ]
    assert "::error::Exit code 3 from: echo one; exit 3" in process.stdout
    assert "::error::Exit code 1 from: echo three && false" in process.stdout
    assert "### Failed commands (2)" in summary


@pytest.mark.parametrize(("job", "name", "variable"), COMMAND_STEPS)
@pytest.mark.parametrize("command", ["false; true", "false | cat", 'echo "$UNSET_VARIABLE"'])
def test_errors_stay_strict_inside_a_line(
    tmp_path: Path, job: str, name: str, variable: str, command: str
) -> None:
    """A failure in the middle of a line, or of a pipe, still fails the step."""
    step = find_step("python-ci.yml", job, name)
    process, _ = run_script(step, tmp_path, {variable: f"{command}\ntrue"})
    assert process.returncode == 1


@pytest.mark.parametrize(("job", "name", "variable"), COMMAND_STEPS)
def test_passing_commands_pass_and_cannot_swallow_later_lines(
    tmp_path: Path, job: str, name: str, variable: str
) -> None:
    """A command that reads stdin gets none of the remaining lines."""
    step = find_step("python-ci.yml", job, name)
    process, summary = run_script(step, tmp_path, {variable: "cat\necho last"})
    assert process.returncode == 0, process.stdout + process.stderr
    assert "last" in process.stdout.splitlines()
    assert summary == ""
