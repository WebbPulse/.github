"""Dependabot bumps WebbPulse/.github SHA pins daily, grouped and without cooldown (PLAT-935)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TypedDict, cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIGS = [ROOT / "templates" / "dependabot.yml", ROOT / ".github" / "dependabot.yml"]
GROUP = "webbpulse-github"
PATTERN = "WebbPulse/.github*"
DEPENDENCY_NAMES = [
    "WebbPulse/.github",
    "WebbPulse/.github/.github/workflows/ci-python.yml",
    "WebbPulse/.github/actions/affected-domains",
]


class Update(TypedDict):
    """The fields of a Dependabot ``updates`` entry this test reads."""

    schedule: dict[str, str]
    cooldown: dict[str, object]
    groups: dict[str, dict[str, object]]


def actions_entry(path: Path) -> Update:
    """Return the single ``github-actions`` entry of a Dependabot config.

    Args:
        path: The dependabot.yml to read.

    Returns:
        The entry mapping.
    """
    document = cast("dict[str, list[dict[str, object]]]", yaml.safe_load(path.read_text(encoding="utf-8")))
    entries = [entry for entry in document["updates"] if entry["package-ecosystem"] == "github-actions"]
    assert len(entries) == 1, "Dependabot allows one github-actions entry per directory and target branch"
    return cast("Update", entries[0])


def matches(pattern: str, name: str) -> bool:
    """Match a dependency name the way Dependabot's WildcardMatcher does.

    Args:
        pattern: A pattern where ``*`` matches any run of characters, slashes included.
        name: The dependency name.

    Returns:
        Whether the name matches, ignoring case.
    """
    regex = ".*".join(re.escape(part) for part in pattern.lower().split("*"))
    return re.fullmatch(regex, name.lower()) is not None


@pytest.mark.parametrize("path", CONFIGS)
def test_github_actions_runs_daily(path: Path) -> None:
    """A new .github release is proposed the day it is tagged, not the next Monday."""
    assert actions_entry(path)["schedule"] == {"interval": "daily"}


@pytest.mark.parametrize("path", CONFIGS)
def test_webbpulse_github_group_comes_first_and_covers_every_reference(path: Path) -> None:
    """Dependabot puts a dependency in the first matching group, so ours must precede minor-patch."""
    groups = actions_entry(path)["groups"]
    assert next(iter(groups)) == GROUP
    group = groups[GROUP]
    assert group["patterns"] == [PATTERN]
    assert group["applies-to"] == "version-updates"
    assert "update-types" not in group
    for name in DEPENDENCY_NAMES:
        assert matches(PATTERN, name), name


@pytest.mark.parametrize("path", CONFIGS)
def test_webbpulse_github_skips_the_cooldown_and_third_party_keeps_it(path: Path) -> None:
    """Our own releases bump immediately; every other action still waits seven days."""
    cooldown = actions_entry(path)["cooldown"]
    assert cooldown["default-days"] == 7
    assert cooldown["exclude"] == [PATTERN]
    assert "include" not in cooldown
    assert not matches(PATTERN, "actions/checkout")
    assert not matches(PATTERN, "WebbPulse/other-repo")


def test_matcher_follows_dependabot_wildcards() -> None:
    """The local matcher treats ``*`` as any characters and ignores case, like dependabot-core."""
    assert matches("webbpulse/.GITHUB*", "WebbPulse/.github/actions/x")
    assert matches("a*c", "abc")
    assert not matches("a*c", "abd")
    assert matches("exact", "EXACT")
    assert not matches("exact", "exactly")
