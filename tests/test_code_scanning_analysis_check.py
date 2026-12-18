"""Behaviour of tools/code-scanning/analysis_check.py and its wiring in code-scanning.yml (PLAT-825)."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "code-scanning"))

import analysis_check  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "code-scanning.yml"
SARIF_ID = "6f1c2a3b-0000-4000-8000-000000000405"
CLEAN = {"id": 101, "category": "semgrep", "error": "", "results_count": 3}
BROKEN = {"id": 102, "category": "semgrep", "error": "Unknown Error", "results_count": 0}


class FakeTime:
    """A clock and sleeper that advance together without waiting."""

    def __init__(self) -> None:
        """Start the clock at zero with no sleeps recorded."""
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        """Return the current fake time.

        Returns:
            Seconds since the fake epoch.
        """
        return self.now

    def sleep(self, seconds: float) -> None:
        """Advance the fake time.

        Args:
            seconds: How far to advance.
        """
        self.sleeps.append(seconds)
        self.now += seconds


def sequence_fetcher(responses: list[object]) -> Callable[[], object]:
    """Build a fetcher that replays responses, raising any that are exceptions.

    Args:
        responses: One entry per read; the last repeats once the rest are used.

    Returns:
        The fetcher.
    """
    remaining = list(responses)

    def fetch() -> object:
        """Return or raise the next response.

        Returns:
            The next response.

        Raises:
            Exception: The next response, when it is an exception.
        """
        response = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(response, Exception):
            raise response
        return response

    return fetch


def run_check(
    responses: list[object], timeout: float = 60, interval: float = 10
) -> tuple[analysis_check.Verdict, FakeTime]:
    """Run the check against replayed responses on a fake clock.

    Args:
        responses: The responses the fetcher replays.
        timeout: The bounded wait in seconds.
        interval: Seconds between reads.

    Returns:
        The verdict and the fake clock.
    """
    fake = FakeTime()
    verdict = analysis_check.check(
        sequence_fetcher(responses), SARIF_ID, timeout, interval, clock=fake.clock, sleep=fake.sleep
    )
    return verdict, fake


def test_an_analysis_error_fails_naming_the_sarif_id_and_the_error() -> None:
    """The #405 shape, an analysis with error Unknown Error, fails the check."""
    verdict, _ = run_check([[CLEAN, BROKEN]])

    assert verdict.state == "fail"
    assert len(verdict.lines) == 1
    line = verdict.lines[0]
    assert line.startswith("::error::")
    assert SARIF_ID in line
    assert "Unknown Error" in line


def test_an_empty_error_passes() -> None:
    """An analysis whose error is empty is a normal upload."""
    verdict, fake = run_check([[CLEAN]])

    assert verdict.state == "pass"
    assert fake.sleeps == []
    assert not any(line.startswith("::") for line in verdict.lines)


def test_a_missing_or_whitespace_error_passes() -> None:
    """Only a non-empty error string fails."""
    verdict = analysis_check.evaluate([{"id": 1}, {"id": 2, "error": "  "}, {"id": 3, "error": None}], SARIF_ID)

    assert verdict.state == "pass"


def test_waits_while_the_list_is_empty_then_decides() -> None:
    """An empty list or a 404 means not there yet; the check reads again."""
    verdict, fake = run_check([[], analysis_check.AnalysesNotFoundError(), [BROKEN]])

    assert verdict.state == "fail"
    assert fake.sleeps == [10, 10]


def test_an_analysis_that_never_appears_warns_after_the_bounded_wait() -> None:
    """The check gives up with a warning, not a failure, once the wait runs out."""
    verdict, fake = run_check([[]], timeout=60, interval=10)

    assert verdict.state == "warn"
    assert fake.now <= 60
    assert verdict.lines[0].startswith("::warning::")
    assert SARIF_ID in verdict.lines[0]


def test_an_api_error_warns() -> None:
    """A read that keeps failing warns with the last error instead of failing."""
    verdict, _ = run_check([analysis_check.FetchError("HTTP 502 Bad Gateway")])

    assert verdict.state == "warn"
    assert verdict.lines[0].startswith("::warning::")
    assert "HTTP 502 Bad Gateway" in verdict.lines[0]


def test_a_transient_api_error_is_retried() -> None:
    """One failed read is retried within the wait and the real answer wins."""
    verdict, _ = run_check([analysis_check.FetchError("HTTP 500"), [CLEAN]])

    assert verdict.state == "pass"


def test_an_unexpected_response_warns() -> None:
    """A response that is not a list cannot be judged, so it warns."""
    verdict, _ = run_check([{"message": "odd"}])

    assert verdict.state == "warn"


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        (analysis_check.Verdict("fail", ("::error::x",)), 1),
        (analysis_check.Verdict("pass", ()), 0),
        (analysis_check.Verdict("warn", ("::warning::x",)), 0),
    ],
)
def test_main_fails_only_on_an_analysis_error(
    monkeypatch: pytest.MonkeyPatch, verdict: analysis_check.Verdict, expected: int
) -> None:
    """The exit status is non-zero only for a fail verdict."""
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")

    def fake_check(*_args: object, **_kwargs: object) -> analysis_check.Verdict:
        """Return the parametrised verdict.

        Args:
            _args: Ignored.
            _kwargs: Ignored.

        Returns:
            The verdict under test.
        """
        return verdict

    monkeypatch.setattr(analysis_check, "check", fake_check)
    lines: list[str] = []

    status = analysis_check.main(["--repository", "WebbPulse/x", "--sarif-id", SARIF_ID], log=lines.append)

    assert status == expected
    assert lines == list(verdict.lines)


def test_main_warns_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no token the check cannot read, so it warns and passes."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    lines: list[str] = []

    status = analysis_check.main(["--repository", "WebbPulse/x", "--sarif-id", SARIF_ID], log=lines.append)

    assert status == 0
    assert lines[0].startswith("::warning::")


def job_steps(job: str) -> list[dict[str, object]]:
    """Return the steps of one code-scanning.yml job.

    Args:
        job: The job id.

    Returns:
        The job's steps.
    """
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"][job]["steps"]
    assert isinstance(steps, list)
    return steps


@pytest.mark.parametrize(
    ("job", "upload_id", "check_name"),
    [
        ("semgrep", "upload", "Check the Semgrep analysis for processing errors"),
        ("codeql", "analyze", "Check the CodeQL analysis for processing errors"),
    ],
)
def test_each_upload_is_followed_by_the_analysis_check(job: str, upload_id: str, check_name: str) -> None:
    """The check runs after the upload, on its sarif-id, with the job's token."""
    steps = job_steps(job)
    upload_index = next(index for index, step in enumerate(steps) if step.get("id") == upload_id)
    check_index = next(index for index, step in enumerate(steps) if step.get("name") == check_name)
    assert check_index > upload_index
    check = steps[check_index]
    assert f"steps.{upload_id}.outputs.sarif-id != ''" in str(check["if"])
    environment = check["env"]
    assert isinstance(environment, dict)
    assert environment["SARIF_ID"] == f"${{{{ steps.{upload_id}.outputs.sarif-id }}}}"
    assert environment["GITHUB_TOKEN"] == "${{ github.token }}"
    assert environment["REPOSITORY"] == "${{ github.repository }}"
    assert '"$RUNNER_TEMP/code-scanning-tools/analysis_check.py"' in str(check["run"])
    assert '--sarif-id "$SARIF_ID"' in str(check["run"])


@pytest.mark.parametrize("job", ["semgrep", "codeql"])
def test_the_check_needs_no_wider_permissions(job: str) -> None:
    """security-events: write, which the upload already needs, covers the analyses read."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

    assert workflow["jobs"][job]["permissions"] == {"contents": "read", "security-events": "write"}


@pytest.mark.parametrize("job", ["semgrep", "codeql"])
def test_the_tooling_checkout_carries_the_check_script(job: str) -> None:
    """Each job's tooling checkout includes tools/code-scanning at the tooling ref."""
    checkouts = [
        step
        for step in job_steps(job)
        if isinstance(step.get("with"), dict) and step["with"].get("repository") == "WebbPulse/.github"
    ]
    assert len(checkouts) == 1
    options = checkouts[0]["with"]
    assert options["ref"] == "${{ steps.tooling-ref.outputs.ref }}"
    assert "tools/code-scanning" in str(options["sparse-checkout"]).split()
    assert options["persist-credentials"] is False


def test_the_codeql_tooling_is_checked_out_after_the_analysis() -> None:
    """The tooling lands in the workspace only after CodeQL has scanned it."""
    steps = job_steps("codeql")
    names = [step.get("name") for step in steps]

    assert names.index("Analyse with CodeQL") < names.index("Check out the code scanning tooling")
