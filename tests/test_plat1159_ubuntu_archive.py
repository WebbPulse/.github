"""Behaviour of the step that checks a runner's Ubuntu archive before installing browsers."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
CHECK = "Check the runner has the Ubuntu package archive"
INSTALLS = {
    "e2e-local.yml": ["Check the cached system packages", "Install the browser", "Install the extra browsers"],
    "e2e.yml": ["Install the browser"],
    "typescript-ci.yml": ["Install Playwright browsers"],
}
MICROSOFT = "deb [trusted=yes] https://packages.microsoft.com/ubuntu/24.04/prod {codename} main\n"
NEEDS_APT = pytest.mark.skipif(shutil.which("apt-get") is None, reason="needs a real apt-get")


@dataclass(frozen=True)
class Outcome:
    """The outcome of the check.

    Attributes:
        returncode: The script's exit status.
        text: Its combined stdout and stderr.
        waits: The seconds it asked to sleep, in order.
    """

    returncode: int
    text: str
    waits: list[str]


def job_steps(workflow: str) -> list[dict[str, str]]:
    """Read the steps of the job that holds the check.

    Args:
        workflow: The workflow's file name.

    Returns:
        The step definitions, in order.
    """
    jobs = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"]
    return next(
        job["steps"] for job in jobs.values() if any(step.get("name") == CHECK for step in job.get("steps", []))
    )


def script() -> str:
    """Read the check's script.

    Returns:
        The script `e2e-local.yml` runs.
    """
    return next(step["run"] for step in job_steps("e2e-local.yml") if step.get("name") == CHECK)


def write_command(directory: Path, name: str, body: str) -> None:
    """Write an executable that stands in for a system command.

    Args:
        directory: The directory placed first on PATH.
        name: The command's name.
        body: The shell script to run.
    """
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def run_check(tmp_path: Path, apt_get: str | None, apt_config: Path | None = None) -> Outcome:
    """Run the check without really waiting.

    Args:
        tmp_path: The test's own directory.
        apt_get: The stand-in `apt-get` script, or None to use the real one.
        apt_config: An apt configuration file to read, if any.

    Returns:
        What the script did.
    """
    commands = tmp_path / "bin"
    commands.mkdir()
    waits = tmp_path / "waits"
    write_command(commands, "sleep", f'echo "$1" >> "{waits}"')
    if apt_get is not None:
        write_command(commands, "lsb_release", "echo noble")
        write_command(commands, "apt-get", apt_get)
    env = {**os.environ, "PATH": f"{commands}:{os.environ['PATH']}"}
    if apt_config is not None:
        env["APT_CONFIG"] = str(apt_config)
    result = subprocess.run(["bash", "-c", script()], env=env, capture_output=True, text=True, check=False)
    slept = waits.read_text(encoding="utf-8").split() if waits.exists() else []
    return Outcome(result.returncode, result.stdout + result.stderr, slept)


@pytest.mark.parametrize("workflow", sorted(INSTALLS))
def test_every_workflow_runs_the_same_check_before_it_installs(workflow: str) -> None:
    """The three workflows share one script, and it runs before anything that installs packages."""
    steps = job_steps(workflow)
    names = [step.get("name") for step in steps]
    assert steps[names.index(CHECK)]["run"] == script()
    assert all(names.index(CHECK) < names.index(install) for install in INSTALLS[workflow])


@pytest.mark.parametrize("workflow", ["e2e-local.yml", "e2e.yml"])
def test_the_check_runs_exactly_when_a_browser_is_installed(workflow: str) -> None:
    """A job that installs no browser is never failed by the check."""
    conditions = {step.get("name"): step.get("if") for step in job_steps(workflow)}
    assert conditions[CHECK] == conditions["Install the browser"]


def test_a_configured_archive_passes_at_once(tmp_path: Path) -> None:
    """A healthy runner waits for nothing."""
    outcome = run_check(tmp_path, "echo 'MetaKey: universe/binary-amd64/Packages'")
    assert (outcome.returncode, outcome.waits) == (0, [])


def test_it_asks_for_the_runner_releases_universe_packages(tmp_path: Path) -> None:
    """Another vendor's source for the same release has no universe component, so it cannot pass."""
    asked = tmp_path / "asked"
    run_check(tmp_path, f'printf "%s\\n" "$@" > "{asked}"; echo found')
    assert asked.read_text(encoding="utf-8").splitlines() == [
        "indextargets",
        "Created-By: Packages",
        "Release: noble",
        "Component: universe",
    ]


def test_an_archive_that_appears_late_passes(tmp_path: Path) -> None:
    """The check waits for a source the runner is still writing."""
    calls = tmp_path / "calls"
    outcome = run_check(tmp_path, f'echo x >> "{calls}"; [ "$(wc -l < "{calls}")" -lt 3 ] || echo found')
    assert (outcome.returncode, outcome.waits) == (0, ["10", "10"])
    assert "::error::" not in outcome.text


@pytest.mark.parametrize("apt_get", ["exit 0", "echo 'E: broken' >&2; exit 100"])
def test_a_missing_archive_fails_with_one_clear_line(tmp_path: Path, apt_get: str) -> None:
    """It gives up after four checks, whether apt lists nothing or cannot read its sources."""
    outcome = run_check(tmp_path, apt_get)
    assert (outcome.returncode, outcome.waits) == (1, ["10", "10", "10"])
    errors = [line for line in outcome.text.splitlines() if line.startswith("::error::")]
    assert len(errors) == 1
    assert "no Ubuntu noble package archive" in errors[0]


@NEEDS_APT
def test_a_real_runner_passes(tmp_path: Path) -> None:
    """The real apt-get answers the query on a healthy runner."""
    outcome = run_check(tmp_path, None)
    assert (outcome.returncode, outcome.waits) == (0, []), outcome.text


@NEEDS_APT
def test_a_real_apt_with_only_another_vendor_fails(tmp_path: Path) -> None:
    """The failure seen in CI, where only Microsoft's source for the release was configured."""
    codename = subprocess.run(
        ["lsb_release", "--codename", "--short"], capture_output=True, text=True, check=True
    ).stdout.strip()
    sources = tmp_path / "sources.list"
    sources.write_text(MICROSOFT.format(codename=codename), encoding="utf-8")
    (tmp_path / "parts").mkdir()
    config = tmp_path / "apt.conf"
    config.write_text(
        f'Dir::Etc::sourcelist "{sources}";\nDir::Etc::sourceparts "{tmp_path / "parts"}";\n', encoding="utf-8"
    )
    listed = subprocess.run(
        ["apt-get", "indextargets", "Created-By: Packages"],
        env={**os.environ, "APT_CONFIG": str(config)},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "packages.microsoft.com" in listed
    outcome = run_check(tmp_path, None, config)
    assert outcome.returncode == 1, outcome.text
