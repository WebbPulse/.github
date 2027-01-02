"""Behaviour of the extra-browsers input and its browser cache on e2e-local.yml."""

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
RESTORE_BROWSERS = "Restore the cache of several browsers"
SAVE_BROWSERS = "Save the cache of several browsers"
BROWSERS_PREFIX = "playwright-browsers-ubuntu24-X64-1.50.0-chromium-with-webkit-"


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


def settings(name: str) -> dict[str, str]:
    """Read a step's `with` block.

    Args:
        name: The step's name.

    Returns:
        The action inputs.
    """
    return cast("dict[str, str]", step(name)["with"])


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


def read(tmp_path: Path, extra: str, *, version: str = "1.50.0", channel: str = "") -> Outcome:
    """Run the step that reads the input, with chromium as the main browser.

    Args:
        tmp_path: The test's scratch directory.
        extra: The extra-browsers input.
        version: The installed Playwright version, empty when it is missing.
        channel: The browser-channel input.

    Returns:
        The finished run.
    """
    return run(
        tmp_path,
        READ,
        {
            "BROWSER": "chromium",
            "CHANNEL": channel,
            "EXTRA_BROWSERS": extra,
            "PLAYWRIGHT_VERSION": version,
            "ImageOS": "ubuntu24",
            "RUNNER_ARCH": "X64",
        },
    )


def test_the_input_is_off_by_default() -> None:
    """A caller that passes nothing runs none of the new steps."""
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    extra = document.get("on", document.get(True))["workflow_call"]["inputs"]["extra-browsers"]
    assert (extra["type"], extra["required"], extra["default"]) == ("string", False, "")
    assert step(READ)["if"] == "inputs.extra-browsers != ''"
    for name in (RESTORE_BROWSERS, INSTALL):
        assert step(name)["if"] == "steps.extra-browsers.outputs.names != ''"


def test_the_combined_cache_step_is_skipped_with_extra_browsers() -> None:
    """That step saves in any run, so it serves only callers that name no extra browser."""
    condition = cast("str", step(BROWSER_CACHE)["if"])
    assert condition.endswith("&& steps.extra-browsers.outputs.names == ''")
    assert "extra-browsers" not in settings(BROWSER_CACHE)["key"]


@pytest.mark.parametrize("extra", ["webkit", " WebKit ", "chromium, webkit", "webkit\nwebkit"])
def test_names_are_normalised(tmp_path: Path, extra: str) -> None:
    """Case, separators, repeats and the main browser do not change what is installed."""
    result = read(tmp_path, extra)
    assert result.returncode == 0, result.text
    assert result.outputs == {"names": "webkit", "browsers-prefix": BROWSERS_PREFIX}


def test_the_order_of_names_does_not_change_the_keys(tmp_path: Path) -> None:
    """Two callers naming the same browsers share one cache."""
    first = read(tmp_path, "webkit,firefox", channel="chromium").outputs
    assert first == read(tmp_path, "firefox webkit", channel="chromium").outputs
    assert first["names"] == "firefox webkit"
    assert first["browsers-prefix"].endswith("-chromium-chromium-with-firefox+webkit-")


def test_one_selection_never_matches_the_cache_of_another(tmp_path: Path) -> None:
    """The cache is restored by prefix, so no prefix may begin another selection's key."""
    one = read(tmp_path, "firefox").outputs["browsers-prefix"]
    two = read(tmp_path, "firefox webkit").outputs["browsers-prefix"]
    assert not two.startswith(one)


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


def install(
    tmp_path: Path, *, install_status: int = 0, failed_launches: int = 0, matched: str = BROWSERS_PREFIX + "1-1"
) -> tuple[Outcome, list[str]]:
    """Run the install step with a python stand-in, over a browser folder restored from the cache.

    Args:
        tmp_path: The test's scratch directory.
        install_status: The exit status of every install.
        failed_launches: How many launch checks fail before one passes.
        matched: The key of the browser cache restored earlier, empty on a miss.

    Returns:
        The finished run and the arguments of each python call.
    """
    log = tmp_path / "calls"
    launches = tmp_path / "launches"
    restored = tmp_path / ".cache" / "ms-playwright"
    restored.mkdir(parents=True)
    (restored / "damaged").touch()
    stub(
        tmp_path,
        "python",
        f'''echo "$*" >> "{log}"
if [ "$1" = -m ]; then exit {install_status}; fi
cat > /dev/null
echo x >> "{launches}"
[ "$(wc -l < "{launches}")" -gt {failed_launches} ]''',
    )
    outcome = run(
        tmp_path, INSTALL, {"NAMES": "firefox webkit", "BROWSER": "chromium", "CHANNEL": "", "MATCHED_KEY": matched}
    )
    return outcome, log.read_text(encoding="utf-8").splitlines()


EXTRA_INSTALL = "-m playwright install --with-deps firefox webkit"
FULL_INSTALL = "-m playwright install --with-deps chromium firefox webkit"
LAUNCH = "- chromium firefox webkit"


def test_a_sound_cache_is_kept(tmp_path: Path) -> None:
    """Every browser launches, the main one included, so nothing is downloaded again."""
    outcome, calls = install(tmp_path)
    assert outcome.returncode == 0, outcome.text
    assert calls == [EXTRA_INSTALL, LAUNCH]
    assert outcome.outputs == {"save": "false"}
    assert (tmp_path / ".cache" / "ms-playwright" / "damaged").exists()


def test_a_damaged_cache_falls_back_to_a_clean_install(tmp_path: Path) -> None:
    """Playwright skips a browser marked as installed, so the folder is removed first."""
    outcome, calls = install(tmp_path, failed_launches=1)
    assert outcome.returncode == 0, outcome.text
    assert calls == [EXTRA_INSTALL, LAUNCH, FULL_INSTALL, LAUNCH]
    assert not (tmp_path / ".cache" / "ms-playwright").exists()
    assert "::warning::" in outcome.text
    assert BROWSERS_PREFIX + "1-1" in outcome.text


def test_a_push_saves_the_repaired_browsers_and_a_pull_request_does_not(tmp_path: Path) -> None:
    """The repair asks for a save, and the save step also needs a push."""
    outcome, _ = install(tmp_path, failed_launches=1)
    assert outcome.outputs == {"save": "true"}
    assert step(SAVE_BROWSERS)["if"] == "steps.extra-install.outputs.save == 'true' && github.event_name == 'push'"


def test_a_cache_miss_asks_for_a_save(tmp_path: Path) -> None:
    """The first push run fills the cache."""
    outcome, calls = install(tmp_path, matched="")
    assert outcome.outputs == {"save": "true"}
    assert calls == [EXTRA_INSTALL, LAUNCH]


def test_a_browser_that_never_launches_fails_the_job(tmp_path: Path) -> None:
    """A clean install gets one try, then the job fails."""
    outcome, calls = install(tmp_path, failed_launches=2)
    assert outcome.returncode != 0
    assert outcome.outputs == {}
    assert calls.count(LAUNCH) == 2


def test_a_failed_install_fails_the_job(tmp_path: Path) -> None:
    """A browser that cannot be downloaded is never skipped."""
    outcome, calls = install(tmp_path, install_status=1)
    assert outcome.returncode != 0
    assert calls == [EXTRA_INSTALL]
    assert "continue-on-error" not in step(INSTALL)


def test_the_launch_check_gives_the_main_browser_its_channel() -> None:
    """The main browser is launched as the suite launches it, and the program compiles."""
    script = cast("str", step(INSTALL)["run"])
    program = script.split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]
    compile(program, "launch-check", "exec")
    assert "launch(channel=channel if position == 0 else None)" in program
    assert cast("dict[str, str]", step(INSTALL)["env"])["CHANNEL"] == "${{ inputs.browser-channel }}"


def test_every_cache_step_for_extra_browsers_is_split() -> None:
    """The combined action saves at the end of any job, so only the older step may use it."""
    combined = [candidate for candidate in steps() if str(candidate.get("uses", "")).startswith("actions/cache@")]
    touching = [
        candidate.get("name")
        for candidate in combined
        if "playwright" in cast("dict[str, str]", candidate["with"])["path"]
    ]
    assert touching == [BROWSER_CACHE]
    assert cast("str", step(RESTORE_BROWSERS)["uses"]).startswith("actions/cache/restore@")
    assert cast("str", step(SAVE_BROWSERS)["uses"]).startswith("actions/cache/save@")
    assert settings(SAVE_BROWSERS)["path"] == settings(RESTORE_BROWSERS)["path"]


def test_no_system_package_is_cached() -> None:
    """Apt trusts a package already in its archive folder on size alone, so none may come from a cache."""
    cached = [
        cast("dict[str, str]", candidate["with"])["path"]
        for candidate in steps()
        if str(candidate.get("uses", "")).startswith("actions/cache")
    ]
    assert cached
    assert not [path for path in cached if "packages" in path or "/apt" in path]
    scripts = [str(candidate.get("run", "")) for candidate in steps()]
    assert not [script for script in scripts if "/var/cache/apt" in script or ".deb" in script]


def test_a_repaired_browser_cache_can_replace_a_damaged_one() -> None:
    """A saved cache cannot be overwritten, so each save has its own key and the newest is restored."""
    prefix = "${{ steps.extra-browsers.outputs.browsers-prefix }}"
    assert settings(RESTORE_BROWSERS)["restore-keys"] == prefix
    assert settings(SAVE_BROWSERS)["key"] == prefix + "${{ github.run_id }}-${{ github.run_attempt }}"


def test_the_steps_run_in_order() -> None:
    """The cache is restored before any install and saved after the launch check."""
    names = [candidate.get("name") for candidate in steps()]
    positions = [names.index(name) for name in (READ, RESTORE_BROWSERS, INSTALL_MAIN, INSTALL, SAVE_BROWSERS)]
    assert positions == sorted(positions)
