"""Behaviour of the extra-browsers input on e2e-local.yml."""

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
WORKFLOW = ROOT / ".github" / "workflows" / "e2e-local.yml"
READ = "Read the extra browsers"
BROWSER_CACHE = "Restore the playwright browser cache"
INSTALL_MAIN = "Install the browser"
INSTALL = "Install the extra browsers"


@dataclass(frozen=True)
class Outcome:
    """The outcome of one step script.

    Attributes:
        returncode: The script's exit status.
        outputs: The step outputs it wrote.
        text: Its combined stdout and stderr.
    """

    returncode: int
    outputs: dict[str, str]
    text: str


def steps() -> list[dict[str, object]]:
    """Read the steps of the job that installs the browsers.

    Returns:
        The step definitions, in order.
    """
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    for job in jobs.values():
        found = job.get("steps", [])
        if any(step.get("name") == INSTALL for step in found):
            return cast("list[dict[str, object]]", found)
    pytest.fail(f"no job has a {INSTALL!r} step")


def step(name: str) -> dict[str, object]:
    """Find a step by name.

    Args:
        name: The step's name.

    Returns:
        The step definition.
    """
    return next(candidate for candidate in steps() if candidate.get("name") == name)


def stub(tmp_path: Path, name: str, body: str) -> None:
    """Put a stand-in command ahead of the real ones.

    Args:
        tmp_path: The test's scratch directory.
        name: The command's name.
        body: The shell script it runs.
    """
    tools = tmp_path / "bin"
    tools.mkdir(exist_ok=True)
    path = tools / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def run(tmp_path: Path, name: str, env: dict[str, str]) -> Outcome:
    """Run a step's script under bash.

    Args:
        tmp_path: The test's scratch directory, used as the home and temp directory.
        name: The step's name.
        env: The step's environment.

    Returns:
        The finished run.
    """
    script = step(name)["run"]
    assert isinstance(script, str)
    (tmp_path / "bin").mkdir(exist_ok=True)
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    bash = shutil.which("bash")
    assert bash
    result = subprocess.run(
        [bash, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(output),
            **env,
        },
    )
    pairs = [line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()]
    return Outcome(result.returncode, {key: value for key, value in pairs}, result.stdout + result.stderr)


def read(tmp_path: Path, extra: str, *, version: str = "1.50.0") -> Outcome:
    """Run the step that reads the input, with chromium as the main browser.

    Args:
        tmp_path: The test's scratch directory.
        extra: The extra-browsers input.
        version: The installed Playwright version, empty when it is missing.

    Returns:
        The finished run.
    """
    return run(
        tmp_path,
        READ,
        {
            "BROWSER": "chromium",
            "EXTRA_BROWSERS": extra,
            "PLAYWRIGHT_VERSION": version,
        },
    )


def test_the_input_is_off_by_default() -> None:
    """A caller that passes nothing runs none of the new steps."""
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    extra = document.get("on", document.get(True))["workflow_call"]["inputs"]["extra-browsers"]
    assert (extra["type"], extra["required"], extra["default"]) == ("string", False, "")
    assert step(READ)["if"] == "inputs.extra-browsers != ''"
    assert step(INSTALL)["if"] == "steps.extra-browsers.outputs.names != ''"


@pytest.mark.parametrize("extra", ["webkit", " WebKit ", "chromium, webkit", "webkit\nwebkit"])
def test_names_are_normalised(tmp_path: Path, extra: str) -> None:
    """Case, separators, repeats and the main browser do not change what is installed."""
    result = read(tmp_path, extra)
    assert result.returncode == 0, result.text
    assert result.outputs == {"names": "webkit"}


def test_several_names_are_all_installed(tmp_path: Path) -> None:
    """Every named browser is kept, in a fixed order."""
    assert read(tmp_path, "webkit,firefox").outputs == {"names": "firefox webkit"}


def test_naming_only_the_main_browser_adds_nothing(tmp_path: Path) -> None:
    """The main browser is installed by its own step."""
    result = read(tmp_path, "chromium")
    assert result.returncode == 0
    assert result.outputs == {}


@pytest.mark.parametrize("extra", ["safari", "webkit --force", "webkit;id", "*"])
def test_an_unknown_name_fails_the_job(tmp_path: Path, extra: str) -> None:
    """Only Playwright's three browsers reach the install command."""
    result = read(tmp_path, extra)
    assert result.returncode == 1
    assert "::error::" in result.text
    assert result.outputs == {}


def test_a_missing_playwright_fails_the_job(tmp_path: Path) -> None:
    """Skipping the install would let the browser's tests skip and the job pass."""
    result = read(tmp_path, "webkit", version="")
    assert result.returncode == 1
    assert "::error::" in result.text


def install(tmp_path: Path, *, install_status: int = 0, launch_status: int = 0) -> tuple[Outcome, list[str]]:
    """Run the install step with a python stand-in.

    Args:
        tmp_path: The test's scratch directory.
        install_status: The exit status of the install.
        launch_status: The exit status of the launch check.

    Returns:
        The finished run and the arguments of each python call.
    """
    log = tmp_path / "calls"
    stub(
        tmp_path,
        "python",
        f'''echo "$*" >> "{log}"
if [ "$1" = -m ]; then exit {install_status}; fi
cat > /dev/null
exit {launch_status}''',
    )
    outcome = run(tmp_path, INSTALL, {"NAMES": "firefox webkit", "BROWSER": "chromium", "CHANNEL": ""})
    return outcome, log.read_text(encoding="utf-8").splitlines()


EXTRA_INSTALL = "-m playwright install --with-deps firefox webkit"
LAUNCH = "- chromium firefox webkit"


def test_every_browser_is_launched_after_the_install(tmp_path: Path) -> None:
    """The main browser is launched too, since the suite uses it."""
    outcome, calls = install(tmp_path)
    assert outcome.returncode == 0, outcome.text
    assert calls == [EXTRA_INSTALL, LAUNCH]


def test_a_browser_that_does_not_launch_fails_the_job(tmp_path: Path) -> None:
    """Its tests would otherwise skip and the job would pass without them."""
    outcome, _ = install(tmp_path, launch_status=1)
    assert outcome.returncode != 0
    assert "continue-on-error" not in step(INSTALL)


def test_a_failed_install_fails_the_job(tmp_path: Path) -> None:
    """A browser that cannot be downloaded is never skipped."""
    outcome, calls = install(tmp_path, install_status=1)
    assert outcome.returncode != 0
    assert calls == [EXTRA_INSTALL]


def test_the_launch_check_gives_the_main_browser_its_channel() -> None:
    """The main browser is launched as the suite launches it, and the program compiles."""
    script = cast("str", step(INSTALL)["run"])
    program = script.split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]
    compile(program, "launch-check", "exec")
    assert "launch(channel=channel if position == 0 else None)" in program
    assert cast("dict[str, str]", step(INSTALL)["env"])["CHANNEL"] == "${{ inputs.browser-channel }}"


def test_nothing_is_cached_with_extra_browsers() -> None:
    """Caching made these jobs slower, and apt trusts a package in its archive folder on size alone."""
    touching = [
        candidate
        for candidate in steps()
        if str(candidate.get("uses", "")).startswith("actions/cache")
        and any(
            word in cast("dict[str, str]", candidate["with"])["path"] for word in ("playwright", "packages", "/apt")
        )
    ]
    assert [candidate.get("name") for candidate in touching] == [BROWSER_CACHE]
    assert cast("str", touching[0]["if"]).endswith("&& steps.extra-browsers.outputs.names == ''")
    scripts = [str(candidate.get("run", "")) for candidate in steps()]
    assert not [script for script in scripts if "/var/cache/apt" in script or ".deb" in script]


def test_the_steps_run_in_order() -> None:
    """The input is read before any install, and the main browser is installed before the launch check."""
    names = [candidate.get("name") for candidate in steps()]
    positions = [names.index(name) for name in (READ, INSTALL_MAIN, INSTALL)]
    assert positions == sorted(positions)
