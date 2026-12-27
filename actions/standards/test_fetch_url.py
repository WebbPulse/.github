"""Preset downloads retry transient failures and fail clearly on persistent ones."""

from __future__ import annotations

import sys
import urllib.error
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import floor

if TYPE_CHECKING:
    from collections.abc import Callable

URL = "https://raw.githubusercontent.com/WebbPulse/webbpulse-python/v1.0.0/ruff.toml"


def http_error(code: int) -> urllib.error.HTTPError:
    """Build an HTTP error response.

    Args:
        code: The HTTP status.

    Returns:
        The error urllib raises for that status.

    """
    return urllib.error.HTTPError(
        URL, code, "Backend.max_conn reached", Message(), None
    )


def scripted(
    outcomes: list[bytes | OSError],
) -> tuple[Callable[[str], bytes], list[str]]:
    """Build an opener that plays back a sequence of results.

    Args:
        outcomes: What each call returns, or raises when it is an error.

    Returns:
        The opener and the list of URLs it was called with.

    """
    calls: list[str] = []

    def opener(url: str) -> bytes:
        """Return or raise the next scripted outcome.

        Args:
            url: The URL requested.

        Returns:
            The scripted body.

        Raises:
            OSError: When the scripted outcome is an error.

        """
        calls.append(url)
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, OSError):
            raise outcome
        return outcome

    return opener, calls


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_a_transient_status_is_retried_until_it_succeeds(code: int) -> None:
    """A 429 or 5xx followed by a success returns the body after backing off.

    Args:
        code: The transient HTTP status.

    """
    opener, calls = scripted([http_error(code), http_error(code), b"preset"])
    waits: list[float] = []
    body = floor.fetch_url(URL, opener=opener, sleep=waits.append)
    assert body == b"preset"
    assert calls == [URL, URL, URL]
    assert waits == [2.0, 4.0]


def test_a_network_failure_is_retried() -> None:
    """A connection error is retried like a 5xx."""
    opener, calls = scripted([urllib.error.URLError("timed out"), b"preset"])
    assert floor.fetch_url(URL, opener=opener, sleep=lambda _: None) == b"preset"
    assert len(calls) == 2


def test_a_persistent_failure_gives_up_with_a_clear_message() -> None:
    """Every attempt failing raises one error naming the attempts and the last cause."""
    opener, calls = scripted([http_error(503)] * 3)
    with pytest.raises(OSError, match=r"gave up after 3 attempts: HTTP Error 503"):
        floor.fetch_url(URL, opener=opener, sleep=lambda _: None)
    assert len(calls) == 3


def test_a_missing_preset_is_not_retried() -> None:
    """A 404 means the version has no such preset, so it fails on the first attempt."""
    opener, calls = scripted([http_error(404)])
    with pytest.raises(urllib.error.HTTPError):
        floor.fetch_url(URL, opener=opener, sleep=lambda _: None)
    assert len(calls) == 1


def test_a_non_https_url_is_refused_before_any_attempt() -> None:
    """A plain http URL never reaches the network."""
    opener, calls = scripted([b"preset"])
    with pytest.raises(ValueError, match="non-https"):
        floor.fetch_url("http://example.com/ruff.toml", opener=opener)
    assert calls == []


def test_attempts_below_one_is_refused() -> None:
    """Zero attempts is a programming error, not a silent success."""
    opener, _ = scripted([b"preset"])
    with pytest.raises(ValueError, match="at least 1"):
        floor.fetch_url(URL, attempts=0, opener=opener)


def test_a_persistent_failure_still_fails_the_vendored_preset_check(
    tmp_path: Path,
) -> None:
    """The floor check reports the download failure rather than passing silently."""

    def failing(url: str) -> bytes:
        """Fail every download as an exhausted retry would.

        Args:
            url: The URL requested.

        Raises:
            OSError: Always.

        """
        message = f"gave up after 3 attempts: HTTP Error 503 for {url}"
        raise OSError(message)

    checker = floor.PythonFloor(floor.Tree(tmp_path, frozenset()), "1.0.0", failing)
    assert checker.canonical("ruff.toml") is None
    assert "gave up after 3 attempts" in checker.fetch_errors["ruff.toml"]
