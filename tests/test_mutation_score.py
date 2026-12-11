"""Behaviour of tools/mutation/mutation_score.py: scoring, the drop decision and the ticket."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "mutation"))

import mutation_score  # noqa: E402

MUTMUT_RESULTS = """\
    calc.x_add__mutmut_1: killed
    calc.x_is_big__mutmut_1: survived
    calc.x_is_big__mutmut_2: no tests
    calc.x_slow__mutmut_1: timeout
"""

STRYKER_REPORT: dict[str, object] = {
    "schemaVersion": "2",
    "files": {
        "src/b.ts": {
            "mutants": [
                {
                    "id": "1",
                    "mutatorName": "EqualityOperator",
                    "replacement": "a >= 10",
                    "location": {"start": {"line": 4, "column": 10}},
                    "status": "Survived",
                },
                {"id": "2", "mutatorName": "BooleanLiteral", "status": "Killed"},
                {"id": "3", "mutatorName": "StringLiteral", "status": "CompileError"},
            ]
        },
        "src/a.ts": {
            "mutants": [
                {
                    "id": "4",
                    "mutatorName": "BlockStatement",
                    "replacement": "{}",
                    "location": {"start": {"line": 1, "column": 1}},
                    "status": "NoCoverage",
                },
                {"id": "5", "mutatorName": "ArithmeticOperator", "status": "Timeout"},
                {"id": "6", "mutatorName": "ArithmeticOperator", "status": "Ignored"},
            ]
        },
    },
}


def write_json(path: Path, value: object) -> Path:
    """Write a value as JSON.

    Args:
        path: Where to write it.
        value: The value.

    Returns:
        The path written.
    """
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_mutmut_score_counts_timeouts_as_detected_and_lists_survivors() -> None:
    """Killed and timed out mutants count as detected; survived and untested ones are listed."""
    stats: mutation_score.MutmutStats = {"killed": 1, "timeout": 1, "survived": 1, "no_tests": 1, "total": 4}

    measurement = mutation_score.measure_mutmut(stats, MUTMUT_RESULTS)

    assert measurement.score == 50.0
    assert measurement.survivors == ["calc.x_is_big__mutmut_1 (survived)", "calc.x_is_big__mutmut_2 (no tests)"]


def test_stryker_score_ignores_invalid_mutants_and_lists_survivors_by_file() -> None:
    """Compile errors and ignored mutants are left out of the score; survivors come sorted by file."""
    measurement = mutation_score.measure_stryker(STRYKER_REPORT)

    assert (measurement.detected, measurement.undetected) == (2, 2)
    assert measurement.score == 50.0
    assert measurement.survivors == [
        "src/a.ts:1 BlockStatement -> {} (NoCoverage)",
        "src/b.ts:4 EqualityOperator -> a >= 10 (Survived)",
    ]


def test_stryker_report_without_files_is_rejected() -> None:
    """A report that is not in the mutation testing report schema fails loudly."""
    with pytest.raises(TypeError, match="files"):
        mutation_score.measure_stryker({"schemaVersion": "2"})


def test_run_without_valid_mutants_has_no_score() -> None:
    """A run that produced no valid mutant has no score rather than a misleading 0 or 100."""
    assert mutation_score.measure_mutmut({}, "").score is None


@pytest.mark.parametrize(
    ("score", "baseline", "max_drop", "dropped"),
    [
        (80.0, 85.0, 2.0, True),
        (83.0, 85.0, 2.0, False),
        (84.0, 85.0, 2.0, False),
        (90.0, 85.0, 2.0, False),
        (10.0, None, 2.0, False),
        (None, 85.0, 2.0, False),
        (84.9, 85.0, 0.0, True),
    ],
)
def test_compare_flags_only_a_drop_beyond_max_drop(
    score: float | None, baseline: float | None, max_drop: float, *, dropped: bool
) -> None:
    """Only a fall of more than max_drop points below a known baseline counts as a drop."""
    assert mutation_score.compare(score, baseline, max_drop).dropped is dropped


def test_read_baseline_tolerates_a_missing_or_malformed_file(tmp_path: Path) -> None:
    """The first run, a corrupt artifact or a scoreless baseline all mean no baseline."""
    assert mutation_score.read_baseline(tmp_path / "missing.json") is None
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{", encoding="utf-8")
    assert mutation_score.read_baseline(corrupt) is None
    assert mutation_score.read_baseline(write_json(tmp_path / "none.json", {"score": None})) is None
    assert mutation_score.read_baseline(write_json(tmp_path / "ok.json", {"score": 71.5})) == 71.5


def run_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, baseline: object | None
) -> tuple[dict[str, str], Path]:
    """Run measure then compare the way mutation.yml does, on the mutmut fixture.

    Args:
        tmp_path: A scratch directory.
        monkeypatch: Points GITHUB_OUTPUT at a scratch file.
        baseline: The stored baseline, or None for a first run.

    Returns:
        The step outputs the two commands wrote, and the ticket path.
    """
    output = tmp_path / "github_output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    stats = write_json(tmp_path / "stats.json", {"killed": 1, "timeout": 1, "survived": 1, "no_tests": 1})
    results = tmp_path / "results.txt"
    results.write_text(MUTMUT_RESULTS, encoding="utf-8")
    current = tmp_path / "score.json"
    baseline_path = tmp_path / "baseline.json"
    if baseline is not None:
        write_json(baseline_path, baseline)
    ticket = tmp_path / "ticket.json"
    common = ["--repository", "WebbPulse/Example", "--run-url", "https://example.invalid/run/1"]
    assert (
        mutation_score.main(
            [
                "measure",
                "--language",
                "python",
                "--report",
                str(stats),
                "--results",
                str(results),
                "--output",
                str(current),
            ]
        )
        == 0
    )
    assert (
        mutation_score.main(
            [
                "compare",
                "--current",
                str(current),
                "--baseline",
                str(baseline_path),
                "--max-drop",
                "5",
                "--team-id",
                "TEAM",
                "--ticket",
                str(ticket),
                *common,
            ]
        )
        == 0
    )
    lines = output.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines), ticket


def test_drop_writes_one_triage_ticket_listing_survivors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fall from 80 to 50 past a 5 point allowance writes one ticket for the team's triage."""
    outputs, ticket_path = run_pipeline(tmp_path, monkeypatch, {"score": 80.0})

    assert outputs == {"score": "50.0", "survivors": "2", "baseline-score": "80.0", "dropped": "true"}
    ticket = json.loads(ticket_path.read_text(encoding="utf-8"))
    assert ticket["team_id"] == "TEAM"
    assert ticket["triage"] is True
    assert ticket["title"] == "Mutation score for WebbPulse/Example dropped from 80.0% to 50.0%"
    assert "- `calc.x_is_big__mutmut_1 (survived)`" in ticket["body"]
    assert "- `calc.x_is_big__mutmut_2 (no tests)`" in ticket["body"]
    assert "https://example.invalid/run/1" in ticket["body"]


@pytest.mark.parametrize("baseline", [None, {"score": 52.0}, {"score": 40.0}])
def test_no_drop_writes_no_ticket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, baseline: object | None) -> None:
    """A first run, a drop within the allowance and a rise all leave no ticket behind."""
    stale = tmp_path / "ticket.json"
    stale.write_text("{}", encoding="utf-8")

    outputs, ticket_path = run_pipeline(tmp_path, monkeypatch, baseline)

    assert outputs["dropped"] == "false"
    assert not ticket_path.exists()


def test_ticket_caps_the_survivor_list() -> None:
    """A run with more survivors than the cap lists the cap and counts the rest."""
    survivors = [f"m{index} (survived)" for index in range(mutation_score.SURVIVOR_LIMIT + 3)]
    measurement = mutation_score.Measurement("python", 0, len(survivors), survivors)
    comparison = mutation_score.compare(0.0, 90.0, 1.0)

    ticket = mutation_score.build_ticket(measurement, comparison, "WebbPulse/Example", "https://run", "TEAM")

    assert ticket["body"].count("\n- `") == mutation_score.SURVIVOR_LIMIT
    assert ticket["body"].endswith("- and 3 more, listed in the run's artifact")


def test_file_ticket_posts_once_to_the_workspace_issues_endpoint() -> None:
    """Filing sends exactly one authenticated create issue call."""
    calls: list[tuple[str, bytes, dict[str, str]]] = []

    def poster(url: str, data: bytes, headers: dict[str, str]) -> int:
        calls.append((url, data, headers))
        return 201

    ticket = mutation_score.TicketPayload(team_id="TEAM", title="t", body="b", priority="medium", triage=True)
    mutation_score.file_ticket(ticket, "https://api.example.invalid/", "WS", "key", poster)

    assert len(calls) == 1
    url, data, headers = calls[0]
    assert url == "https://api.example.invalid/api/workspaces/WS/issues"
    assert json.loads(data) == ticket
    assert headers["Authorization"] == "Bearer key"


def test_file_ticket_fails_on_a_non_created_answer() -> None:
    """Anything but 201 fails the step so a lost ticket is never silent."""
    ticket = mutation_score.TicketPayload(team_id="TEAM", title="t", body="b", priority="medium", triage=True)
    with pytest.raises(RuntimeError, match="403"):
        mutation_score.file_ticket(ticket, "https://api.example.invalid", "WS", "key", lambda *_: 403)


def test_file_command_refuses_to_run_without_a_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The file command fails before any request when the API key secret is not passed."""
    monkeypatch.delenv(mutation_score.STANDUPLESS_ENV_NAME, raising=False)
    ticket = write_json(tmp_path / "ticket.json", {"title": "t"})

    status = mutation_score.main(
        ["file", "--ticket", str(ticket), "--api-url", "https://api.example.invalid", "--workspace-id", "WS"]
    )

    assert status == 1


def test_workflow_runs_only_when_called_from_a_schedule_or_by_hand() -> None:
    """mutation.yml is reusable only, and its job is skipped for pull requests and pushes."""
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "mutation.yml").read_text(encoding="utf-8"))
    triggers = workflow[True]
    job = workflow["jobs"]["mutation"]

    assert list(triggers) == ["workflow_call"]
    assert job["if"] == "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"
    assert job["permissions"] == {"contents": "read", "actions": "read", "id-token": "write"}
    assert isinstance(job["timeout-minutes"], str)


def test_workflow_files_the_ticket_only_on_a_drop_with_filing_on() -> None:
    """The filing step is gated on the compare step's verdict and the file-ticket input."""
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "mutation.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["mutation"]["steps"]
    filing = [step for step in steps if 'mutation_score.py" file' in step.get("run", "")]

    assert len(filing) == 1
    assert filing[0]["if"] == "steps.compare.outputs.dropped == 'true' && inputs.file-ticket"


LINEAR_TICKET = mutation_score.TicketPayload(team_id="LINEAR-TEAM", title="t", body="b", priority="medium", triage=True)


class FakeLinear:
    """A stand-in for the Linear endpoint that records each call and answers one fixed body."""

    def __init__(self, body: object, status: int = 200) -> None:
        """Hold the answer.

        Args:
            body: The JSON body to answer.
            status: The HTTP status to answer.
        """
        self.body = body
        self.status = status
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []

    def __call__(self, url: str, data: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
        """Record the call and answer the fixed body.

        Args:
            url: The endpoint.
            data: The request body.
            headers: The request headers.

        Returns:
            The fixed status and JSON body.
        """
        self.calls.append((url, data, headers))
        return self.status, json.dumps(self.body).encode()


CREATED = {
    "data": {
        "issueCreate": {
            "success": True,
            "issue": {"identifier": "ENG-7", "url": "https://linear.app/x"},
        }
    }
}


def test_linear_tracker_files_one_issue_with_the_raw_key_header() -> None:
    """Linear gets one issueCreate call for the team, authenticated with the bare API key."""
    poster = FakeLinear(CREATED)
    tracker = mutation_score.LinearTracker(api_key="lin_key", state_id="STATE", poster=poster)

    reference = tracker.file(LINEAR_TICKET)

    calls = poster.calls
    assert len(calls) == 1
    url, data, headers = calls[0]
    assert url == "https://api.linear.app/graphql"
    assert headers["Authorization"] == "lin_key"
    sent = json.loads(data)
    assert "issueCreate" in sent["query"]
    assert sent["variables"]["input"] == {
        "teamId": "LINEAR-TEAM",
        "title": "t",
        "description": "b",
        "priority": 3,
        "stateId": "STATE",
    }
    assert reference == "ENG-7 https://linear.app/x"


def test_linear_tracker_leaves_the_state_to_the_team_default_when_unset() -> None:
    """Without a state id the input carries no stateId, so Linear applies the team default."""
    poster = FakeLinear(CREATED)

    mutation_score.LinearTracker(api_key="k", poster=poster).file(LINEAR_TICKET)

    _, data, _ = poster.calls[0]
    assert "stateId" not in json.loads(data)["variables"]["input"]


@pytest.mark.parametrize(
    ("status", "body", "match"),
    [
        (500, {}, "500"),
        (200, {"errors": [{"message": "Entity not found"}]}, "Entity not found"),
        (200, {"errors": ["odd"]}, "unknown error"),
        (200, {"data": {"issueCreate": {"success": False}}}, "success"),
        (200, {"data": None}, "success"),
        (200, ["not", "an", "object"], "success"),
    ],
)
def test_linear_tracker_fails_unless_linear_reports_success(status: int, body: object, match: str) -> None:
    """A non-200 answer, GraphQL errors or a missing success flag fail the step."""
    tracker = mutation_score.LinearTracker(api_key="secret-key", poster=FakeLinear(body, status))

    with pytest.raises(RuntimeError, match=match) as raised:
        tracker.file(LINEAR_TICKET)

    assert "secret-key" not in str(raised.value)


def test_linear_tracker_fails_on_a_body_that_is_not_json() -> None:
    """A garbled answer fails the step rather than passing silently."""
    tracker = mutation_score.LinearTracker(api_key="k", poster=lambda *_: (200, b"<html>"))

    with pytest.raises(RuntimeError, match="not JSON"):
        tracker.file(LINEAR_TICKET)


def test_linear_tracker_tolerates_an_answer_without_the_issue() -> None:
    """A successful create that omits the issue still counts as filed."""
    poster = FakeLinear({"data": {"issueCreate": {"success": True, "issue": None}}})

    assert mutation_score.LinearTracker(api_key="k", poster=poster).file(LINEAR_TICKET) == "Linear issue"


def test_tracker_reprs_never_show_the_key() -> None:
    """Both trackers keep their API key out of their repr, so a traceback cannot leak it."""
    linear = mutation_score.LinearTracker(api_key="lin-secret")
    standupless = mutation_score.StanduplessTracker("https://api.example.invalid", "WS", "sl-secret")

    assert "lin-secret" not in repr(linear)
    assert "sl-secret" not in repr(standupless)


def test_standupless_tracker_posts_through_the_workspace_endpoint() -> None:
    """The Standupless backend keeps the existing create issue call."""
    calls: list[str] = []

    def poster(url: str, _data: bytes, _headers: dict[str, str]) -> int:
        calls.append(url)
        return 201

    tracker = mutation_score.StanduplessTracker("https://api.example.invalid", "WS", "key", poster)

    assert tracker.file(LINEAR_TICKET) == "Standupless team LINEAR-TEAM"
    assert calls == ["https://api.example.invalid/api/workspaces/WS/issues"]


def test_file_command_with_linear_and_no_key_warns_and_files_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Choosing Linear before its secret exists is a warning, not a failed run."""
    monkeypatch.delenv(mutation_score.LINEAR_ENV_NAME, raising=False)
    ticket = write_json(tmp_path / "ticket.json", {"title": "t"})

    status = mutation_score.main(["file", "--ticket", str(ticket), "--tracker", "linear"])

    assert status == 0
    assert "::warning::LINEAR_API_KEY is empty" in capsys.readouterr().err


def test_file_command_files_in_linear_with_its_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the key set the file command files the ticket through the Linear backend."""
    monkeypatch.setenv(mutation_score.LINEAR_ENV_NAME, "k")
    filed: list[mutation_score.TicketPayload] = []

    def fake_file(_self: mutation_score.LinearTracker, ticket: mutation_score.TicketPayload) -> str:
        filed.append(ticket)
        return "ENG-1"

    monkeypatch.setattr(mutation_score.LinearTracker, "file", fake_file)
    ticket = write_json(tmp_path / "ticket.json", dict(LINEAR_TICKET))

    status = mutation_score.main(["file", "--ticket", str(ticket), "--tracker", "linear"])

    assert status == 0
    assert filed == [LINEAR_TICKET]


def test_file_command_for_standupless_needs_its_url_and_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Standupless backend refuses to run without its origin and workspace."""
    monkeypatch.setenv(mutation_score.STANDUPLESS_ENV_NAME, "k")
    ticket = write_json(tmp_path / "ticket.json", {"title": "t"})

    assert mutation_score.main(["file", "--ticket", str(ticket)]) == 1


def test_workflow_guard_names_each_trackers_inputs() -> None:
    """The input guard checks Standupless inputs or the Linear team, by tracker."""
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "mutation.yml").read_text(encoding="utf-8"))
    inputs = workflow[True]["workflow_call"]["inputs"]
    secrets = workflow[True]["workflow_call"]["secrets"]
    guard = workflow["jobs"]["mutation"]["steps"][0]["run"]

    assert inputs["tracker"]["default"] == "standupless"
    assert "linear-api-key" in secrets
    assert 'MISSING="$MISSING linear-team-id"' in guard
    assert 'MISSING="$MISSING standupless-api-key"' in guard
