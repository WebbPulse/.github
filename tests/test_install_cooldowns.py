"""Install-time release-age cooldowns in the baseline uv, npm and pnpm templates (PLAT-555)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"
PYPROJECT = TEMPLATES / "pyproject.toml"
NPMRC = TEMPLATES / ".npmrc"
PNPM_WORKSPACE = TEMPLATES / "pnpm-workspace.yaml"
DEPENDABOT = TEMPLATES / "dependabot.yml"
COOLDOWN_DAYS = 7
MINUTES_PER_DAY = 24 * 60
CODEARTIFACT_NPM = "https://webbpulse-432410731887.d.codeartifact.us-west-2.amazonaws.com/npm/npm/"


def uv_settings() -> dict[str, object]:
    """Read the ``[tool.uv]`` table of the baseline pyproject template.

    Returns:
        The table as parsed by tomllib.
    """
    document = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    tool = cast("dict[str, object]", document["tool"])
    return cast("dict[str, object]", tool["uv"])


def npmrc_entries() -> list[tuple[str, str]]:
    """Parse the baseline .npmrc into its key and value pairs, in file order.

    Returns:
        Each non-blank line split at its first ``=``.
    """
    entries: list[tuple[str, str]] = []
    for line in NPMRC.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        key, _, value = stripped.partition("=")
        entries.append((key.strip(), value.strip()))
    return entries


def pnpm_settings() -> dict[str, object]:
    """Read the baseline pnpm-workspace.yaml.

    Returns:
        The YAML mapping.
    """
    return cast("dict[str, object]", yaml.safe_load(PNPM_WORKSPACE.read_text(encoding="utf-8")))


def uv_duration_days(duration: str) -> int:
    """Convert a uv relative ``exclude-newer`` duration such as ``7 days`` to whole days.

    Args:
        duration: The duration string as written in ``[tool.uv]``.

    Returns:
        The number of days.

    Raises:
        ValueError: If the string is not a whole number of days or weeks.
    """
    match = re.fullmatch(r"(\d+)\s*(day|days|week|weeks)", duration.strip())
    if match is None:
        message = f"not a relative day or week duration: {duration!r}"
        raise ValueError(message)
    count = int(match.group(1))
    return count * 7 if match.group(2).startswith("week") else count


def dependabot_default_days() -> list[tuple[str, int]]:
    """List each Dependabot template entry with its cooldown ``default-days``.

    Returns:
        ``(ecosystem directory, default-days)`` for every ``updates`` entry.
    """
    document = cast("dict[str, object]", yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8")))
    updates = cast("list[dict[str, object]]", document["updates"])
    found: list[tuple[str, int]] = []
    for entry in updates:
        cooldown = cast("dict[str, int]", entry["cooldown"])
        where = f"{entry['package-ecosystem']} {entry.get('directory', entry.get('directories'))}"
        found.append((where, cooldown["default-days"]))
    return found


def test_uv_template_excludes_releases_newer_than_seven_days() -> None:
    """uv refuses to lock a release younger than the shared 7-day window."""
    assert uv_duration_days(cast("str", uv_settings()["exclude-newer"])) == COOLDOWN_DAYS


def test_uv_template_exempts_the_webbpulse_package() -> None:
    """Our own CodeArtifact package can be locked the day it is released."""
    assert uv_settings()["exclude-newer-package"] == {"webbpulse": False}


def test_uv_template_requires_a_uv_that_reads_relative_durations() -> None:
    """Relative ``exclude-newer`` needs uv 0.9.17 or later, so the floor is pinned above it."""
    assert uv_settings()["required-version"] == ">=0.13"


def test_npmrc_template_sets_a_seven_day_minimum_release_age() -> None:
    """npm 11.10 and later refuse to resolve a release younger than 7 days."""
    assert ("min-release-age", str(COOLDOWN_DAYS)) in npmrc_entries()


def test_npmrc_template_exempts_the_webbpulse_scope() -> None:
    """``@webbpulse/*`` resolves its newest release immediately, from CodeArtifact."""
    entries = npmrc_entries()
    assert ("min-release-age-exclude[]", "@webbpulse/*") in entries
    assert ("@webbpulse:registry", CODEARTIFACT_NPM) in entries


def test_npmrc_template_carries_no_credentials() -> None:
    """The copied .npmrc never holds a token; ``aws codeartifact login`` writes that per user."""
    keys = {key for key, _ in npmrc_entries()}
    assert not {key for key in keys if "_auth" in key or "token" in key.lower()}


def test_pnpm_template_sets_a_seven_day_minimum_release_age() -> None:
    """pnpm reads ``minimumReleaseAge`` in minutes; the template sets exactly 7 days."""
    assert pnpm_settings()["minimumReleaseAge"] == COOLDOWN_DAYS * MINUTES_PER_DAY


def test_pnpm_template_exempts_the_webbpulse_scope() -> None:
    """pnpm resolves ``@webbpulse/*`` without waiting out the window."""
    assert pnpm_settings()["minimumReleaseAgeExclude"] == ["@webbpulse/*"]


@pytest.mark.parametrize(("where", "days"), dependabot_default_days())
def test_dependabot_cooldown_is_at_least_the_install_cooldown(where: str, days: int) -> None:
    """A Dependabot bump younger than the install window would fail ``uv lock`` and ``npm install``."""
    assert days >= COOLDOWN_DAYS, where


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on PATH")
def test_uv_locks_the_template_and_records_the_window(tmp_path: Path) -> None:
    """uv accepts the template's settings and writes the 7-day span and exemption into uv.lock."""
    project = tmp_path / "pyproject.toml"
    header = '[project]\nname = "probe"\nversion = "0.0.0"\nrequires-python = ">=3.12"\ndependencies = []\n\n'
    project.write_text(header + PYPROJECT.read_text(encoding="utf-8"), encoding="utf-8")
    uv = shutil.which("uv")
    assert uv is not None
    subprocess.run(
        [uv, "lock", "--offline", "--no-cache"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env={**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "config")},
    )
    lock = tomllib.loads((tmp_path / "uv.lock").read_text(encoding="utf-8"))
    options = cast("dict[str, object]", lock["options"])
    assert options["exclude-newer-span"] == f"P{COOLDOWN_DAYS}D"
    assert options["exclude-newer-package"] == {"webbpulse": False}
