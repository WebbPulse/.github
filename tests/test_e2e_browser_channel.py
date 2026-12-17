"""Behaviour of the browser-channel input on e2e.yml and e2e-local.yml."""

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
WORKFLOWS = ROOT / ".github" / "workflows"
NAMES = ("e2e.yml", "e2e-local.yml")
INSTALL_STEP = "Install the browser"
CACHE_STEP = "Restore the playwright browser cache"


@dataclass(frozen=True)
class Install:
    """The outcome of one run of the install step's script.

    Attributes:
        returncode: The script's exit status.
        calls: The argument list of each python invocation the script made.
        output: The script's combined stdout and stderr.
    """

    returncode: int
    calls: list[list[str]]
    output: str


def load(name: str) -> dict[str, object]:
    """Parse one of the shared e2e workflows.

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


def suite_job(name: str) -> dict[str, object]:
    """Find the job that installs the browser and runs the suite.

    Args:
        name: The workflow's file name.

    Returns:
        The job definition.
    """
    jobs = load(name)["jobs"]
    assert isinstance(jobs, dict)
    for job in jobs.values():
        steps = job.get("steps", [])
        if any(step.get("name") == INSTALL_STEP for step in steps):
            return cast("dict[str, object]", job)
    pytest.fail(f"{name} has no {INSTALL_STEP!r} step")


def step(name: str, step_name: str) -> dict[str, object]:
    """Find a named step in the suite job.

    Args:
        name: The workflow's file name.
        step_name: The step's name.

    Returns:
        The step definition.
    """
    steps = suite_job(name)["steps"]
    assert isinstance(steps, list)
    for candidate in steps:
        if candidate.get("name") == step_name:
            return cast("dict[str, object]", candidate)
    pytest.fail(f"{name} has no {step_name!r} step")


def run_install(tmp_path: Path, name: str, *, browser: str, channel: str) -> Install:
    """Run the install step's script with a python stub that records its arguments.

    Args:
        tmp_path: A scratch directory.
        name: The workflow's file name.
        browser: The value of the browser input.
        channel: The value of the browser-channel input.

    Returns:
        The finished install.
    """
    script = step(name, INSTALL_STEP)["run"]
    assert isinstance(script, str)
    tools = tmp_path / "bin"
    tools.mkdir()
    log = tmp_path / "calls.log"
    stub = tools / "python"
    stub.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\n', encoding="utf-8")
    stub.chmod(0o755)
    for binary in ("tr", "printf"):
        found = shutil.which(binary)
        if found:
            (tools / binary).symlink_to(found)
    bash = shutil.which("bash")
    assert bash
    result = subprocess.run(
        [bash, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": str(tools), "E2E_BROWSER": browser, "E2E_BROWSER_CHANNEL": channel, "HOME": os.environ.get("HOME", "")},
    )
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return Install(result.returncode, [line.split() for line in lines], result.stdout + result.stderr)


@pytest.mark.parametrize("name", NAMES)
def test_browser_channel_is_an_optional_empty_string_input(name: str) -> None:
    """An existing caller passes nothing and keeps today's behaviour."""
    channel = inputs(name)["browser-channel"]
    assert channel["type"] == "string"
    assert channel["required"] is False
    assert channel["default"] == ""


@pytest.mark.parametrize("name", NAMES)
def test_the_channel_reaches_the_suite_as_e2e_browser_channel(name: str) -> None:
    """The webbpulse.e2e fixture reads E2E_BROWSER_CHANNEL, so the job exports it."""
    env = suite_job(name)["env"]
    assert isinstance(env, dict)
    assert env["E2E_BROWSER_CHANNEL"] == "${{ inputs.browser-channel }}"


@pytest.mark.parametrize("name", NAMES)
def test_the_cache_key_is_unchanged_without_a_channel(name: str) -> None:
    """Callers without a channel keep hitting their existing browser cache."""
    with_block = step(name, CACHE_STEP)["with"]
    assert isinstance(with_block, dict)
    key = with_block["key"]
    assert key.startswith("ms-playwright-${{ runner.os }}-${{ steps.playwright-version.outputs.version }}-${{ inputs.browser }}")
    assert "inputs.browser-channel != '' && format('-{0}', inputs.browser-channel) || ''" in key


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("browser", ["chromium", "firefox", "webkit"])
def test_no_channel_installs_the_browser_as_before(tmp_path: Path, name: str, browser: str) -> None:
    """An empty channel runs the same install command the workflow always ran."""
    result = run_install(tmp_path, name, browser=browser, channel="")
    assert result.returncode == 0, result.output
    assert result.calls == [["-m", "playwright", "install", "--with-deps", browser]]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("channel", ["chromium", " Chromium "])
def test_the_chromium_channel_installs_the_full_chromium_build(tmp_path: Path, name: str, channel: str) -> None:
    """Chrome for Testing is Playwright's chromium download, normalised like the fixture does."""
    result = run_install(tmp_path, name, browser="chromium", channel=channel)
    assert result.returncode == 0, result.output
    assert result.calls == [["-m", "playwright", "install", "--with-deps", "chromium"]]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("channel", ["chrome", "msedge", "chrome-beta"])
def test_a_branded_channel_is_installed_by_name(tmp_path: Path, name: str, channel: str) -> None:
    """A branded channel is a browser outside Playwright's cache, so it is installed by name too."""
    result = run_install(tmp_path, name, browser="chromium", channel=channel)
    assert result.returncode == 0, result.output
    assert result.calls == [
        ["-m", "playwright", "install", "--with-deps", "chromium"],
        ["-m", "playwright", "install", "--with-deps", channel],
    ]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("browser", ["firefox", "webkit"])
def test_a_channel_for_another_engine_fails_before_installing(tmp_path: Path, name: str, browser: str) -> None:
    """A channel is a Chromium build, so pairing it with firefox or webkit fails fast."""
    result = run_install(tmp_path, name, browser=browser, channel="chrome")
    assert result.returncode == 1
    assert result.calls == []
    assert "::error::browser-channel is 'chrome'" in result.output
