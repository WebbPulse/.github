"""Behaviour of e2e.yml's opt-in signed-in read-only mode (PLAT-752)."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Literal

import pytest
from test_e2e import gate_steps, load_workflow, publish_check, suite_step

PASSWORD = "durable-secret"
EMAIL = "e2e@example.com"
TOKEN = re.compile(r"\s*(?:('(?:[^']|'')*')|(&&|\|\||==|!=|!|\(|\)|,)|([A-Za-z_][\w.-]*))")

Outcome = Literal["true", "false", ""]


def evaluate(expression: str, context: dict[str, str]) -> object:
    """Evaluate a GitHub Actions expression made of contexts, strings and logic operators.

    Args:
        expression: The expression, with or without the ${{ }} wrapper.
        context: Values for every context path the expression reads, such as inputs.user-email.

    Returns:
        The expression's value, with GitHub's short-circuit semantics.

    Raises:
        ValueError: If the expression holds a token this evaluator does not know.
    """
    body = expression.strip()
    if body.startswith("${{") and body.endswith("}}"):
        body = body[3:-2]
    pieces: list[str] = []
    position = 0
    body = body.strip()
    while position < len(body):
        match = TOKEN.match(body, position)
        if match is None:
            message = f"cannot evaluate {body[position:]!r}"
            raise ValueError(message)
        literal, operator, name = match.groups()
        position = match.end()
        if literal is not None:
            pieces.append(repr(literal[1:-1].replace("''", "'")))
        elif operator is not None:
            pieces.append({"&&": " and ", "||": " or ", "!": " not "}.get(operator, operator))
        elif name == "always":
            pieces.append("(lambda: True)")
        elif name in {"true", "false"}:
            pieces.append(str(name == "true"))
        else:
            pieces.append(repr(context.get(name, "")))
    return eval("".join(pieces), {"__builtins__": {}})  # noqa: S307


def suite_job() -> dict[str, object]:
    """Return the e2e suite job.

    Returns:
        The job mapping.
    """
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["e2e"]
    assert isinstance(job, dict)
    return job


def job_env(read_only: Outcome, signed_in: Outcome) -> dict[str, object]:
    """Evaluate the suite job's credential env for one gate decision.

    Args:
        read_only: The gate's read-only output.
        signed_in: The gate's read-only-signed-in output.

    Returns:
        The evaluated E2E_READ_ONLY_SIGNED_IN, E2E_USER_EMAIL and E2E_USER_PASSWORD.
    """
    environment = suite_job()["env"]
    assert isinstance(environment, dict)
    context = {
        "needs.gate.outputs.read-only": read_only,
        "needs.gate.outputs.read-only-signed-in": signed_in,
        "vars.E2E_USER_EMAIL": EMAIL,
        "secrets.E2E_USER_PASSWORD": PASSWORD,
    }
    names = ("E2E_READ_ONLY_SIGNED_IN", "E2E_USER_EMAIL", "E2E_USER_PASSWORD")
    return {name: evaluate(str(environment[name]), context) for name in names}


def signed_in_step() -> dict[str, object]:
    """Return the gate step that decides whether a read-only run signs in.

    Returns:
        The step whose id is signed-in.
    """
    return next(step for step in gate_steps() if step.get("id") == "signed-in")


def run_signed_in_gate(tmp_path: Path, **overrides: str) -> tuple[str, str]:
    """Run the signed-in decision step under bash.

    Args:
        tmp_path: A scratch directory for GITHUB_OUTPUT.
        **overrides: Step environment values on top of a qualifying push to main.

    Returns:
        The step's stdout and what it wrote to GITHUB_OUTPUT.
    """
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    values = {
        "READ_ONLY": "true",
        "ENVIRONMENT": "production",
        "REF": "refs/heads/main",
        "EVENT_NAME": "push",
        "REPOSITORY": "WebbPulse/Example",
        "HEAD_REPOSITORY": "",
        "HEAD_BRANCH": "",
        "TRIGGERING_EVENT": "",
        **overrides,
    }
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", str(signed_in_step()["run"])],
        env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output), **values},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout, output.read_text(encoding="utf-8")


def run_suite_step(tmp_path: Path, **values: str) -> str:
    """Run the suite step with a stub python that reports the e2e user it saw.

    Args:
        tmp_path: A scratch directory holding the stub.
        **values: The step environment.

    Returns:
        What the stub printed.
    """
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "python"
    stub.write_text(
        '#!/bin/bash\necho "password=${E2E_USER_PASSWORD:-}"\necho "leaked=${SIGNED_IN_READ_ONLY_PASSWORD:-}"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", str(suite_step("Run the suite")["run"])],
        env={"PATH": f"{stub_dir}:{os.environ['PATH']}", "E2E_DIRECTORY": "e2e", "PYTEST_ARGS": "", **values},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_input_is_an_opt_in_boolean() -> None:
    """Callers that never pass the input keep today's anonymous read-only run."""
    triggers = load_workflow()[True]
    assert isinstance(triggers, dict)
    spec = triggers["workflow_call"]["inputs"]["read-only-signed-in"]
    assert spec == {**spec, "type": "boolean", "required": False, "default": False}


def test_default_read_only_keeps_the_credentials_blank() -> None:
    """Without the opt-in a read-only run gets no email, no password and no signed-in flag."""
    assert job_env("true", "") == {"E2E_READ_ONLY_SIGNED_IN": "false", "E2E_USER_EMAIL": "", "E2E_USER_PASSWORD": ""}
    assert job_env("true", "false")["E2E_USER_EMAIL"] == ""


def test_full_runs_resolve_the_credentials_as_before() -> None:
    """A full run still signs in with the job-level email and password."""
    assert job_env("false", "") == {
        "E2E_READ_ONLY_SIGNED_IN": "false",
        "E2E_USER_EMAIL": EMAIL,
        "E2E_USER_PASSWORD": PASSWORD,
    }


def test_signed_in_read_only_passes_the_email_but_keeps_the_password_off_the_job() -> None:
    """The opt-in sets the flag and the email; the password never enters the job environment."""
    assert job_env("true", "true") == {
        "E2E_READ_ONLY_SIGNED_IN": "true",
        "E2E_USER_EMAIL": EMAIL,
        "E2E_USER_PASSWORD": "",
    }


def test_the_gate_decides_only_when_the_caller_opts_in() -> None:
    """The decision step runs only for the opt-in and its result is a gate output."""
    step = signed_in_step()
    assert step["if"] == "inputs.read-only-signed-in"
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    assert jobs["gate"]["outputs"]["read-only-signed-in"] == "${{ steps.signed-in.outputs.active }}"
    assert "${{" not in str(step["run"])


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"EVENT_NAME": "workflow_dispatch"},
        {"EVENT_NAME": "workflow_run", "HEAD_REPOSITORY": "WebbPulse/Example", "HEAD_BRANCH": "main", "TRIGGERING_EVENT": "push"},
    ],
    ids=["push", "dispatch", "workflow-run-from-main"],
)
def test_main_in_production_signs_in(tmp_path: Path, overrides: dict[str, str]) -> None:
    """A read-only run on main in production, from this repository, signs in."""
    stdout, output = run_signed_in_gate(tmp_path, **overrides)
    assert output == "active=true\n"
    assert "::notice::" not in stdout


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"REF": "refs/heads/staging"}, "github.ref is refs/heads/staging"),
        ({"EVENT_NAME": "pull_request_target"}, "a pull_request_target event never signs in"),
        ({"EVENT_NAME": "pull_request"}, "a pull_request event never signs in"),
        (
            {"EVENT_NAME": "workflow_run", "HEAD_REPOSITORY": "fork/Example", "HEAD_BRANCH": "main"},
            "came from fork/Example",
        ),
        (
            {
                "EVENT_NAME": "workflow_run",
                "HEAD_REPOSITORY": "WebbPulse/Example",
                "HEAD_BRANCH": "main",
                "TRIGGERING_EVENT": "pull_request",
            },
            "was a pull_request event",
        ),
        (
            {"EVENT_NAME": "workflow_run", "HEAD_REPOSITORY": "WebbPulse/Example", "HEAD_BRANCH": "feature"},
            "was on feature, not main",
        ),
        ({"ENVIRONMENT": "staging"}, "the staging Environment, not production"),
    ],
    ids=["not-main", "pull-request-target", "pull-request", "fork", "pr-workflow-run", "branch", "environment"],
)
def test_a_failed_condition_stays_anonymous_with_a_notice(
    tmp_path: Path, overrides: dict[str, str], reason: str
) -> None:
    """Each unmet condition keeps the run anonymous and says why."""
    stdout, output = run_signed_in_gate(tmp_path, **overrides)
    assert output == "active=false\n"
    assert "::notice::read-only-signed-in is set, but this read-only run stays anonymous" in stdout
    assert reason in stdout


def test_a_full_run_ignores_the_opt_in_quietly(tmp_path: Path) -> None:
    """A run that is not read only is unaffected and prints no notice."""
    stdout, output = run_signed_in_gate(tmp_path, READ_ONLY="false", ENVIRONMENT="staging")
    assert output == "active=false\n"
    assert "::notice::" not in stdout


def test_the_password_reaches_only_the_suite_and_the_junit_scan() -> None:
    """Only the suite and the scan that looks for it read the secret; checks see only whether it is set."""
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    readers = [
        step["name"]
        for step in steps
        if isinstance(step, dict)
        and "&& secrets.E2E_USER_PASSWORD ||" in str(step.get("env", ""))
    ]
    assert readers == ["Run the suite", "Upload the junit report"]


def test_the_suite_step_exports_the_password_only_when_signed_in(tmp_path: Path) -> None:
    """Signed in, pytest sees the password and never the carrier variable."""
    stdout = run_suite_step(tmp_path, E2E_READ_ONLY_SIGNED_IN="true", SIGNED_IN_READ_ONLY_PASSWORD=PASSWORD)
    assert stdout == f"password={PASSWORD}\nleaked=\n"


@pytest.mark.parametrize("signed_in", ["false", ""])
def test_the_suite_step_leaves_other_modes_alone(tmp_path: Path, signed_in: str) -> None:
    """Outside the mode, the job-level password passes through untouched."""
    stdout = run_suite_step(
        tmp_path, E2E_READ_ONLY_SIGNED_IN=signed_in, E2E_USER_PASSWORD="job-level", SIGNED_IN_READ_ONLY_PASSWORD=""
    )
    assert stdout == "password=job-level\nleaked=\n"


@pytest.mark.parametrize(
    ("read_only", "signed_in", "uploads"),
    [("true", "true", False), ("true", "", True), ("false", "", True), ("true", "false", True)],
)
def test_browser_artifacts_are_not_uploaded_when_signed_in(read_only: str, signed_in: str, *, uploads: bool) -> None:
    """No traces, videos, screenshots or storage state leave a signed-in read-only run."""
    condition = str(suite_step("Upload the browser artifacts")["if"])
    context = {
        "steps.tooling.outcome": "success",
        "steps.scrub.outcome": "success",
        "steps.deploy-recheck.outputs.yield": "",
        "needs.gate.outputs.read-only": read_only,
        "needs.gate.outputs.read-only-signed-in": signed_in,
    }
    assert bool(evaluate(condition, context)) is uploads


def test_required_values_demand_the_password_when_signed_in(tmp_path: Path) -> None:
    """A signed-in read-only run with no password secret fails before the suite."""
    from test_shared_workflows import E2E_RESOLVED, run_e2e_step  # noqa: PLC0415

    base = {**E2E_RESOLVED, "E2E_READ_ONLY": "true", "E2E_READ_ONLY_SIGNED_IN": "true", "E2E_USER_PASSWORD": ""}
    result, _ = run_e2e_step(
        tmp_path, "Check every required value resolved", {**base, "PRE_SUITE_COMMAND": "", "SIGNED_IN_PASSWORD_SET": "false"}
    )
    assert result.returncode != 0
    assert "::error::The E2E_USER_PASSWORD secret resolved empty" in result.stdout

    result, _ = run_e2e_step(
        tmp_path, "Check every required value resolved", {**base, "PRE_SUITE_COMMAND": "", "SIGNED_IN_PASSWORD_SET": "true"}
    )
    assert result.returncode == 0, result.stdout
    assert "runs read-only signed in" in result.stdout

    result, _ = run_e2e_step(
        tmp_path,
        "Check every required value resolved",
        {**base, "E2E_USER_EMAIL": "", "PRE_SUITE_COMMAND": "", "SIGNED_IN_PASSWORD_SET": "true"},
    )
    assert result.returncode != 0
    assert "E2E_USER_EMAIL" in result.stdout


@pytest.mark.parametrize(
    ("step", "named"),
    [
        ("Check every required value resolved", "E2E_USER_PASSWORD secret resolved empty"),
        ("Check the pre-suite command resolved the e2e user", "E2E_USER_PASSWORD secret resolved empty"),
    ],
)
def test_minting_does_not_lift_the_signed_in_requirement(tmp_path: Path, step: str, named: str) -> None:
    """A signed-in read-only run creates no user, so it needs the durable one even with minting on."""
    from test_shared_workflows import E2E_RESOLVED, run_e2e_step  # noqa: PLC0415

    values = {
        **E2E_RESOLVED,
        "E2E_READ_ONLY": "true",
        "E2E_READ_ONLY_SIGNED_IN": "true",
        "E2E_MINT_ENABLED": "true",
        "E2E_USER_PASSWORD": "",
        "PRE_SUITE_COMMAND": "",
        "SIGNED_IN_PASSWORD_SET": "false",
    }
    result, _ = run_e2e_step(tmp_path, step, values)
    assert result.returncode != 0
    assert named in result.stdout


@pytest.mark.parametrize(("password_set", "passes"), [("true", True), ("false", False)])
def test_pre_suite_check_demands_the_secret_when_signed_in(tmp_path: Path, password_set: str, *, passes: bool) -> None:
    """After a pre-suite command, a signed-in run still needs the password secret."""
    from test_shared_workflows import E2E_RESOLVED, run_e2e_step  # noqa: PLC0415

    values = {
        **E2E_RESOLVED,
        "E2E_READ_ONLY": "true",
        "E2E_READ_ONLY_SIGNED_IN": "true",
        "E2E_USER_PASSWORD": "",
        "SIGNED_IN_PASSWORD_SET": password_set,
    }
    result, _ = run_e2e_step(tmp_path, "Check the pre-suite command resolved the e2e user", values)
    assert (result.returncode == 0) is passes, result.stdout


def test_default_read_only_checks_are_unchanged(tmp_path: Path) -> None:
    """Without the flag, a read-only run still needs no e2e user and says it is anonymous."""
    from test_shared_workflows import E2E_RESOLVED, run_e2e_step  # noqa: PLC0415

    values = {**E2E_RESOLVED, "E2E_READ_ONLY": "true", "E2E_USER_EMAIL": "", "E2E_USER_PASSWORD": "", "PRE_SUITE_COMMAND": ""}
    result, _ = run_e2e_step(tmp_path, "Check every required value resolved", values)
    assert result.returncode == 0, result.stdout
    assert "runs read-only: anonymous" in result.stdout


def test_the_summary_describes_the_signed_in_mode(tmp_path: Path) -> None:
    """The check title and summary say the read-only run signed in."""
    check = publish_check(tmp_path, MODE="read-only", E2E_READ_ONLY_SIGNED_IN="true")
    output = check["output"]
    assert isinstance(output, dict)
    assert output["title"] == "e2e (staging): failure (read-only, signed in)"
    assert "signed in as the durable e2e user" in output["summary"]
    assert "is anonymous" not in output["summary"]


def test_the_summary_still_calls_default_read_only_anonymous(tmp_path: Path) -> None:
    """A default read-only run keeps its title and anonymous summary."""
    check = publish_check(tmp_path, MODE="read-only", E2E_READ_ONLY_SIGNED_IN="false")
    output = check["output"]
    assert isinstance(output, dict)
    assert output["title"] == "e2e (staging): failure (read-only)"
    assert "A read-only run is anonymous" in output["summary"]
