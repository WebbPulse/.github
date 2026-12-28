"""How e2e-local.yml pulls the floci image and reports a suite that never ran."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import TypedDict, cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "e2e-local.yml"
IMAGE = "floci/floci:2.2.0@sha256:e97cd0c1dc2aa14e7697fb5ef5018404c4d6345169dbd276315f0bed2c7b0520"
HARNESS = """\
const fs = require("fs");
const created = [];
const github = { rest: { checks: { create: async (request) => { created.push(request); } } } };
const core = { summary: { addRaw: () => ({ write: () => undefined }) } };
const context = { repo: { owner: "WebbPulse", repo: "Example" } };
const body = fs.readFileSync(process.argv[2], "utf8");
const run = new Function("require", "github", "core", "context", `return (async () => {\\n${body}\\n})();`);
run(require, github, core, context).then(() => process.stdout.write(JSON.stringify(created[0])));
"""

Step = TypedDict(
    "Step",
    {"name": str, "if": str, "run": str, "env": dict[str, str], "with": dict[str, str]},
)


class CheckOutput(TypedDict):
    """The text of a published check run.

    Attributes:
        title: The check run's title.
        summary: The check run's Markdown summary.
    """

    title: str
    summary: str


class CheckRequest(TypedDict):
    """The part of a check run create request these tests read.

    Attributes:
        conclusion: The check run's conclusion.
        output: The check run's text.
    """

    conclusion: str
    output: CheckOutput


def steps() -> list[Step]:
    """Load the steps of e2e-local.yml's one job.

    Returns:
        The step mappings, in order.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return cast("list[Step]", document["jobs"]["e2e-local"]["steps"])


def step(name: str) -> Step:
    """Find one step by name.

    Args:
        name: The step's name.

    Returns:
        The step mapping.
    """
    return next(entry for entry in steps() if entry.get("name") == name)


def stub(directory: Path, name: str, body: str) -> None:
    """Write one executable shell stub.

    Args:
        directory: Where to write it.
        name: The command it stands in for.
        body: The shell script after the shebang.
    """
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def pull(
    tmp_path: Path, failures: int, image: str = IMAGE
) -> tuple[int, str, list[str], list[str]]:
    """Run the pull step against a docker whose first pulls fail.

    Args:
        tmp_path: A scratch directory.
        failures: How many pulls answer 502 before one succeeds.
        image: The floci image.

    Returns:
        The exit code, the output, each docker call and each wait in seconds.
    """
    calls = tmp_path / "calls"
    waits = tmp_path / "waits"
    calls.touch()
    waits.touch()
    stub(
        tmp_path,
        "docker",
        f'echo "$*" >> "{calls}"\n'
        f'[ "$(wc -l < "{calls}")" -gt {failures} ] || {{ echo "502 Bad Gateway" >&2; exit 1; }}',
    )
    stub(tmp_path, "sleep", f'echo "$1" >> "{waits}"')
    stub(tmp_path, "timeout", 'shift\nexec "$@"')
    process = subprocess.run(
        ["bash", "-c", step("Pull the floci image")["run"]],
        env={"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "FLOCI_IMAGE": image},
        capture_output=True,
        text=True,
        check=False,
    )
    return (
        process.returncode,
        process.stdout + process.stderr,
        calls.read_text(encoding="utf-8").splitlines(),
        waits.read_text(encoding="utf-8").splitlines(),
    )


def test_the_image_is_pulled_before_floci_starts() -> None:
    """The pull is its own step, under the same condition, right before docker run."""
    names = [entry.get("name") for entry in steps()]
    assert names.index("Start floci") == names.index("Pull the floci image") + 1
    assert step("Pull the floci image")["if"] == step("Start floci")["if"]


@pytest.mark.parametrize(("failures", "waits"), [(0, []), (1, ["5"]), (3, ["5", "15", "30"])])
def test_a_transient_registry_error_is_retried(
    tmp_path: Path, failures: int, waits: list[str]
) -> None:
    """Up to three failed pulls are retried with growing waits and the step passes."""
    status, _, calls, waited = pull(tmp_path, failures)
    assert status == 0
    assert calls == [f"pull --quiet {IMAGE}"] * (failures + 1)
    assert waited == waits


def test_a_registry_that_stays_down_fails_as_a_setup_failure(tmp_path: Path) -> None:
    """The fourth failure ends the step and says the stack did not start."""
    status, output, calls, _ = pull(tmp_path, 99)
    assert status == 1
    assert len(calls) == 4
    assert "::error::Stack setup failure" in output


def test_an_image_without_a_digest_is_never_pulled(tmp_path: Path) -> None:
    """The start step refuses an unpinned image, so nothing is fetched for it."""
    status, _, calls, _ = pull(tmp_path, 0, "floci/floci:latest")
    assert status == 0
    assert calls == []


def publish(tmp_path: Path, suite: str, job: str) -> CheckRequest:
    """Run the publish step's script and return the check run it creates.

    Args:
        tmp_path: A scratch directory.
        suite: The suite step's outcome.
        job: The job's status.

    Returns:
        The create request.
    """
    node = shutil.which("node")
    assert node, "node is required to run the github-script step"
    script = tmp_path / "script.js"
    script.write_text(step("Publish the check run")["with"]["script"], encoding="utf-8")
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    process = subprocess.run(
        [node, str(harness), str(script)],
        env={
            "PATH": str(Path(node).parent),
            "SUITE_OUTCOME": suite,
            "JOB_STATUS": job,
            "CHECK_NAME": "e2e (local)",
            "JUNIT_PATH": str(tmp_path / "e2e-results.xml"),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    return cast("CheckRequest", json.loads(process.stdout))


def test_the_check_run_reports_a_suite_that_never_ran_as_a_setup_failure(tmp_path: Path) -> None:
    """A skipped suite fails the check and says no test ran."""
    check = publish(tmp_path, "skipped", "failure")
    assert check["conclusion"] == "failure"
    assert check["output"]["title"] == "e2e (local): stack setup failure (local)"
    assert "no test ran" in check["output"]["summary"]


@pytest.mark.parametrize(("suite", "job"), [("failure", "success"), ("skipped", "cancelled")])
def test_other_outcomes_are_not_called_setup_failures(tmp_path: Path, suite: str, job: str) -> None:
    """Failed tests and a cancelled job keep the plain outcome."""
    check = publish(tmp_path, suite, job)
    assert check["output"]["title"] == "e2e (local): failure (local)"
    assert f"Suite: {suite}." in check["output"]["summary"]


@pytest.mark.parametrize(
    ("suite", "job", "strict", "status", "message"),
    [
        ("skipped", "failure", "true", 1, "Stack setup failure"),
        ("skipped", "failure", "false", 1, "Stack setup failure"),
        ("skipped", "cancelled", "true", 1, "The suite concluded skipped"),
        ("failure", "success", "true", 1, "lists the failed tests"),
        ("failure", "success", "false", 0, "::warning::"),
        ("success", "success", "true", 0, "The suite passed"),
    ],
)
def test_the_last_step_names_what_failed(
    suite: str, job: str, strict: str, status: int, message: str
) -> None:
    """Only a suite that ran points at failed tests."""
    process = subprocess.run(
        ["bash", "-c", step("Report the suite outcome")["run"]],
        env={
            "PATH": os.environ["PATH"],
            "SUITE_OUTCOME": suite,
            "JOB_STATUS": job,
            "FAIL_ON_SUITE_FAILURE": strict,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == status
    assert message in process.stdout
