"""Tests that the public organisation profile names WebbPulse and no individual."""

from __future__ import annotations

from pathlib import Path

import pytest

PROFILE = Path(__file__).resolve().parent.parent / "profile" / "README.md"


@pytest.mark.parametrize("mention", ["tyler", "linkedin.com/in/", "founder", "one person"])
def test_profile_names_no_individual(mention: str) -> None:
    """The profile carries no personal name, address, profile link or solo-builder claim.

    Args:
        mention: Lowercase text that would point at a person.
    """
    assert mention not in PROFILE.read_text(encoding="utf-8").lower()


def test_profile_contact_is_the_support_address() -> None:
    """The contact section gives the business support address."""
    contact = PROFILE.read_text(encoding="utf-8").partition("## Contact")[2]
    assert "support@webbpulse.com" in contact
