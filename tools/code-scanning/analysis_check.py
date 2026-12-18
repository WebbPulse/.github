"""Fail a code-scanning.yml job when GitHub could not turn its SARIF upload into an analysis.

upload-sarif and analyze wait for processing by polling the SARIF upload, and that upload can
report `processing_status: complete` with no errors while the analysis it produced carries
`error: "Unknown Error"` and no results. On webbpulse-python #405 that left the Semgrep OSS
check queued for over an hour with nothing in CI noticing. This script reads the analyses
for one SARIF id, waiting a bounded time while the list is still empty, and exits non-zero
only when an analysis names an error. An analysis that never appears, or an API read that
keeps failing, prints a warning and exits zero, so the check cannot become a flaky gate.
It uses only the standard library, so the workflow runs it with the runner's Python.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, cast

DEFAULT_TIMEOUT_SECONDS = 120
DEFAULT_INTERVAL_SECONDS = 10
DEFAULT_API_URL = "https://api.github.com"
USER_AGENT = "webbpulse-code-scanning-analysis-check"

State = Literal["pass", "fail", "pending", "warn"]
Fetcher = Callable[[], object]
Clock = Callable[[], float]
Sleeper = Callable[[float], None]
Logger = Callable[[str], None]


class AnalysesNotFoundError(Exception):
    """GitHub answered 404: no analysis exists for the SARIF id yet."""


class FetchError(Exception):
    """The analyses could not be read this time."""


@dataclass(frozen=True)
class Verdict:
    """The outcome of the check.

    Attributes:
        state: pass when every analysis is clean, fail when one carries an error, pending
            when none exists yet, warn when the check could not decide.
        lines: Workflow command or log lines that explain the outcome.
    """

    state: State
    lines: tuple[str, ...]


def _escape_data(value: str) -> str:
    """Escape the message of a workflow command.

    Args:
        value: The raw message text.

    Returns:
        The text with `%`, carriage returns and newlines percent-encoded.
    """
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def evaluate(analyses: object, sarif_id: str) -> Verdict:
    """Decide what one read of the analyses for a SARIF id means.

    Args:
        analyses: The parsed response of the list analyses endpoint.
        sarif_id: The SARIF id the analyses were filtered by.

    Returns:
        fail when any analysis has a non-empty `error`, pending when the list is empty,
        warn when the response is not a list, otherwise pass.
    """
    if not isinstance(analyses, list):
        return Verdict(
            "warn",
            (f"::warning::Code scanning returned an unexpected response for SARIF upload {sarif_id}; not checked.",),
        )
    items = cast("list[object]", analyses)
    if not items:
        return Verdict("pending", ())
    failures: list[str] = []
    passes: list[str] = []
    for item in items:
        analysis = cast("Mapping[str, object]", item) if isinstance(item, dict) else {}
        error = analysis.get("error")
        analysis_id = analysis.get("id", "unknown")
        category = analysis.get("category", "")
        if isinstance(error, str) and error.strip():
            failures.append(
                "::error::Code scanning analysis "
                f"{analysis_id} (category {category}) for SARIF upload {sarif_id} failed: "
                f"{_escape_data(error.strip())}"
            )
        else:
            passes.append(
                f"Code scanning analysis {analysis_id} (category {category}) for SARIF upload {sarif_id} has no error."
            )
    if failures:
        return Verdict("fail", tuple(failures))
    return Verdict("pass", tuple(passes))


def check(
    fetch: Fetcher,
    sarif_id: str,
    timeout_seconds: float,
    interval_seconds: float,
    clock: Clock = time.monotonic,
    sleep: Sleeper = time.sleep,
) -> Verdict:
    """Read the analyses until one exists or the wait runs out.

    A 404 or an empty list counts as not there yet. Any other read failure is retried
    until the deadline, then reported as a warning with the last error.

    Args:
        fetch: Reads the analyses for the SARIF id; raises AnalysesNotFoundError on a 404
            and FetchError on any other failure.
        sarif_id: The SARIF id, for the messages.
        timeout_seconds: How long to keep reading while no analysis exists.
        interval_seconds: Seconds between reads.
        clock: Returns the current monotonic time in seconds.
        sleep: Waits the given number of seconds.

    Returns:
        A pass, fail or warn verdict; never pending.
    """
    deadline = clock() + timeout_seconds
    last_error = ""
    while True:
        try:
            verdict = evaluate(fetch(), sarif_id)
            last_error = ""
        except AnalysesNotFoundError:
            verdict = Verdict("pending", ())
            last_error = ""
        except FetchError as error:
            verdict = Verdict("pending", ())
            last_error = str(error)
        if verdict.state != "pending":
            return verdict
        if clock() + interval_seconds > deadline:
            break
        sleep(interval_seconds)
    if last_error:
        reason = f"the analyses could not be read: {_escape_data(last_error)}"
    else:
        reason = f"no analysis appeared within {timeout_seconds:g} seconds"
    return Verdict("warn", (f"::warning::SARIF upload {sarif_id} was not checked for analysis errors: {reason}.",))


def github_fetcher(api_url: str, repository: str, sarif_id: str, token: str) -> Fetcher:
    """Build a reader for the code scanning analyses of one SARIF upload.

    Args:
        api_url: The GitHub REST API base URL.
        repository: The repository as owner/name.
        sarif_id: The SARIF id upload-sarif or analyze returned.
        token: A token with security-events read on the repository.

    Returns:
        A function that returns the parsed analyses list.
    """
    query = urllib.parse.urlencode({"sarif_id": sarif_id, "per_page": "100"})
    url = f"{api_url.rstrip('/')}/repos/{repository}/code-scanning/analyses?{query}"

    def fetch() -> object:
        """Read the analyses once.

        Returns:
            The parsed JSON response.

        Raises:
            AnalysesNotFoundError: GitHub answered 404.
            FetchError: Any other HTTP, network or JSON failure.
        """
        request = urllib.request.Request(  # noqa: S310
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": USER_AGENT,
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                body = cast("bytes", response.read())
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise AnalysesNotFoundError from error
            message = f"HTTP {error.code} {error.reason}"
            raise FetchError(message) from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise FetchError(str(error)) from error
        try:
            parsed: object = json.loads(body)
        except ValueError as error:
            message = f"invalid JSON: {error}"
            raise FetchError(message) from error
        return parsed

    return fetch


def main(argv: Sequence[str] | None = None, log: Logger = print) -> int:
    """Check the analyses of one SARIF upload and return the step's exit status.

    Args:
        argv: Command line arguments, without the program name. None reads sys.argv.
        log: Writes one output line.

    Returns:
        1 when an analysis for the upload carries an error, otherwise 0.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True, help="The repository as owner/name.")
    parser.add_argument("--sarif-id", required=True, help="The sarif-id output of the upload.")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS)
    args = parser.parse_args(argv)
    repository = cast("str", args.repository)
    sarif_id = cast("str", args.sarif_id).strip()
    timeout_seconds = cast("float", args.timeout)
    interval_seconds = cast("float", args.interval)

    if not sarif_id:
        log("::warning::No SARIF id was given, so the analysis was not checked for errors.")
        return 0
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        log(f"::warning::No GITHUB_TOKEN, so SARIF upload {sarif_id} was not checked for analysis errors.")
        return 0
    api_url = os.environ.get("GITHUB_API_URL", DEFAULT_API_URL)
    verdict = check(
        github_fetcher(api_url, repository, sarif_id, token),
        sarif_id,
        timeout_seconds,
        interval_seconds,
    )
    for line in verdict.lines:
        log(line)
    return 1 if verdict.state == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
