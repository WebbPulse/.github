"""The allowlist loader and finding rendering shared by the repository checks."""

from __future__ import annotations

import datetime
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import checks_common
from checks_common import Finding, apply_allowlist, load_allowlist

TODAY = datetime.date(2026, 12, 9)
ALLOWABLE = frozenset({"markdown"})


def load(
    root: Path, text: str, max_days: int | None = None
) -> checks_common.Allowlist[str]:
    """Write an allowlist and load it.

    Args:
        root: The repository root.
        text: The allowlist's contents.
        max_days: The furthest an expiry may be, if limited.

    Returns:
        The loaded allowlist.

    """
    (root / "allow.toml").write_text(text, encoding="utf-8")
    return load_allowlist(
        root,
        "allow.toml",
        TODAY,
        allowable=ALLOWABLE,
        allowlist_rule="allowlist",
        remedy="fix it",
        max_days=max_days,
    )


def entry(expires: str, ticket: str = "PLAT-1", rule: str = "markdown") -> str:
    """Render one allowlist entry.

    Args:
        expires: The expiry date.
        ticket: The ticket.
        rule: The rule.

    Returns:
        The entry as TOML.

    """
    return (
        f'[[allow]]\nrule = "{rule}"\npath = "docs/*"\nticket = "{ticket}"\n'
        f"expires = {expires}\n"
    )


def test_missing_file_means_no_exceptions(tmp_path: Path) -> None:
    """A missing allowlist loads as empty.

    Args:
        tmp_path: The pytest temporary directory.

    """
    allowlist = load_allowlist(
        tmp_path,
        "absent.toml",
        TODAY,
        allowable=ALLOWABLE,
        allowlist_rule="allowlist",
        remedy="fix it",
    )
    assert allowlist.entries == ()
    assert allowlist.findings == ()


def test_valid_entry_allows_a_matching_finding(tmp_path: Path) -> None:
    """A live entry moves a matching finding from failing to allowed.

    Args:
        tmp_path: The pytest temporary directory.

    """
    allowlist = load(tmp_path, entry("2027-01-31"))
    finding = Finding("docs/a.md", 1, "markdown", "banned")
    outcome = apply_allowlist([finding], allowlist)
    assert outcome.failing == ()
    assert [allowed for allowed, _ in outcome.allowed] == [finding]


def test_expiry_beyond_the_limit_is_a_problem(tmp_path: Path) -> None:
    """With a limit, an expiry too far out is reported against its line.

    Args:
        tmp_path: The pytest temporary directory.

    """
    allowlist = load(tmp_path, entry("2027-06-01"), max_days=90)
    assert [(problem.line, problem.rule) for problem in allowlist.findings] == [
        (1, "allowlist")
    ]
    assert "at most 90 days out" in allowlist.findings[0].message


def test_expired_and_unticketed_entries_are_problems(tmp_path: Path) -> None:
    """Expired entries and entries without a ticket are problems.

    Args:
        tmp_path: The pytest temporary directory.

    """
    allowlist = load(
        tmp_path, entry("2026-12-01") + "\n" + entry("2027-01-01", ticket="x")
    )
    messages = [problem.message for problem in allowlist.findings]
    assert any("expired on 2026-12-01" in message for message in messages)
    assert any("`ticket`" in message for message in messages)


def test_render_without_a_path_names_only_the_rule() -> None:
    """A repository-level finding renders without a location."""
    assert Finding("", 0, "pr-title", "bad").render() == "pr-title: bad"
    assert Finding("a.py", 3, "comment", "bad").render() == "a.py:3: comment: bad"
    assert "file=" not in Finding("", 0, "pr-title", "bad").annotation("standards")
