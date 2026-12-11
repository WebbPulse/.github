"""Measure a mutation score, compare it with the stored baseline, and file one ticket on a drop.

mutation.yml calls this script in three steps. `measure` turns a mutmut or Stryker run into
one score file, `compare` reads that file against the previous run's baseline and writes the
ticket a drop calls for, and `file` posts that ticket to Standupless or Linear, whichever
tracker the caller chose. The script uses only
the standard library, so the workflow runs it with the runner's Python and installs nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Literal, Protocol, TypedDict, cast

Language = Literal["python", "typescript"]

MUTMUT_UNDETECTED = frozenset({"survived", "no tests"})
STRYKER_DETECTED = frozenset({"Killed", "Timeout"})
STRYKER_UNDETECTED = frozenset({"Survived", "NoCoverage"})
SURVIVOR_LIMIT = 200
STANDUPLESS_ENV_NAME = "STANDUPLESS_API_KEY"
LINEAR_ENV_NAME = "LINEAR_API_KEY"
LINEAR_API_URL = "https://api.linear.app/graphql"
LINEAR_MEDIUM_PRIORITY = 3
LINEAR_ISSUE_CREATE = (
    "mutation IssueCreate($input: IssueCreateInput!) "
    "{ issueCreate(input: $input) { success issue { identifier url } } }"
)


class MutmutStats(TypedDict, total=False):
    """The counts mutmut export-cicd-stats writes to mutants/mutmut-cicd-stats.json."""

    killed: int
    survived: int
    total: int
    no_tests: int
    skipped: int
    suspicious: int
    timeout: int
    check_was_interrupted_by_user: int
    segfault: int


class TicketPayload(TypedDict):
    """The issue the Standupless create issue endpoint receives.

    The Linear backend reads the same file and takes team_id as the Linear team id.
    """

    team_id: str
    title: str
    body: str
    priority: str
    triage: bool


class LinearIssueInput(TypedDict, total=False):
    """The IssueCreateInput the Linear issueCreate mutation receives."""

    teamId: str
    title: str
    description: str
    priority: int
    stateId: str


@dataclass(frozen=True)
class Measurement:
    """One mutation run reduced to its score and its surviving mutants.

    Attributes:
        language: The language the run mutated.
        detected: Mutants the tests killed or timed out on.
        undetected: Mutants that survived or that no test covered.
        survivors: One line per undetected mutant, naming where it is and what it changed.
    """

    language: Language
    detected: int
    undetected: int
    survivors: list[str] = field(default_factory=list)

    @property
    def score(self) -> float | None:
        """The percentage of valid mutants detected, or None when no mutant was valid.

        Returns:
            The score from 0 to 100, or None for a run that produced no valid mutant.
        """
        valid = self.detected + self.undetected
        if valid == 0:
            return None
        return round(100 * self.detected / valid, 2)

    def to_json(self) -> dict[str, object]:
        """Serialise the measurement with its score.

        Returns:
            A JSON ready mapping holding every field and the score.
        """
        return {**asdict(self), "score": self.score}


@dataclass(frozen=True)
class Comparison:
    """The verdict on one run against the baseline.

    Attributes:
        score: This run's score, or None when it produced no valid mutant.
        baseline: The previous run's score, or None when there is no usable baseline.
        max_drop: The largest drop in percentage points that files nothing.
        dropped: Whether the score fell by more than max_drop.
    """

    score: float | None
    baseline: float | None
    max_drop: float
    dropped: bool


def measure_mutmut(stats: MutmutStats, results: str) -> Measurement:
    """Reduce a mutmut run to a measurement.

    Args:
        stats: The parsed mutants/mutmut-cicd-stats.json.
        results: The output of `mutmut results`, one `name: status` line per mutant it lists.

    Returns:
        The measurement, listing every survived or untested mutant.
    """
    detected = stats.get("killed", 0) + stats.get("timeout", 0) + stats.get("segfault", 0)
    undetected = stats.get("survived", 0) + stats.get("no_tests", 0)
    survivors: list[str] = []
    for raw in results.splitlines():
        name, separator, status = raw.strip().rpartition(": ")
        if separator and status in MUTMUT_UNDETECTED:
            survivors.append(f"{name} ({status})")
    return Measurement("python", detected, undetected, survivors)


def measure_stryker(report: dict[str, object]) -> Measurement:
    """Reduce a Stryker JSON report to a measurement.

    Args:
        report: The parsed reports/mutation/mutation.json in the mutation testing report schema.

    Returns:
        The measurement, listing every survived or uncovered mutant.

    Raises:
        TypeError: The report has no files mapping.
    """
    files = report.get("files")
    if not isinstance(files, dict):
        msg = "The Stryker report has no files mapping."
        raise TypeError(msg)
    detected = 0
    undetected = 0
    survivors: list[str] = []
    for path, entry in sorted(cast("dict[str, object]", files).items()):
        mutants = cast("dict[str, object]", entry).get("mutants", []) if isinstance(entry, dict) else []
        for mutant in cast("list[dict[str, object]]", mutants):
            status = str(mutant.get("status", ""))
            if status in STRYKER_DETECTED:
                detected += 1
            elif status in STRYKER_UNDETECTED:
                undetected += 1
                survivors.append(describe_stryker_mutant(path, mutant))
    return Measurement("typescript", detected, undetected, survivors)


def describe_stryker_mutant(path: str, mutant: dict[str, object]) -> str:
    """Describe one Stryker mutant on a single line.

    Args:
        path: The file the mutant is in.
        mutant: The mutant entry from the report.

    Returns:
        The file and line, the mutator, the replacement when there is one, and the status.
    """
    line = "?"
    location = mutant.get("location")
    if isinstance(location, dict):
        start = cast("dict[str, object]", location).get("start")
        if isinstance(start, dict):
            line = str(cast("dict[str, object]", start).get("line", "?"))
    replacement = mutant.get("replacement")
    change = f" -> {replacement}" if isinstance(replacement, str) and replacement else ""
    return f"{path}:{line} {mutant.get('mutatorName', 'Unknown')}{change} ({mutant.get('status')})"


def read_baseline(path: Path) -> float | None:
    """Read the score a previous run stored.

    Args:
        path: The baseline file, which may not exist.

    Returns:
        The stored score, or None when the file is missing, unreadable or holds no score.
    """
    if not path.is_file():
        return None
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    score = stored.get("score") if isinstance(stored, dict) else None
    if isinstance(score, bool) or not isinstance(score, int | float):
        return None
    return float(score)


def compare(score: float | None, baseline: float | None, max_drop: float) -> Comparison:
    """Decide whether a score dropped past the threshold.

    A run with no baseline, or one that produced no valid mutant, never counts as a drop.

    Args:
        score: This run's score.
        baseline: The previous run's score.
        max_drop: The largest drop in percentage points that files nothing.

    Returns:
        The comparison.
    """
    dropped = score is not None and baseline is not None and baseline - score > max_drop
    return Comparison(score, baseline, max_drop, dropped)


def build_ticket(
    measurement: Measurement,
    comparison: Comparison,
    repository: str,
    run_url: str,
    team_id: str,
) -> TicketPayload:
    """Write the triage ticket a drop files.

    Args:
        measurement: This run's measurement.
        comparison: The comparison that found the drop.
        repository: The owner/name of the repository the run measured.
        run_url: The URL of the workflow run.
        team_id: The Standupless or Linear team that receives the ticket.

    Returns:
        The create issue payload.
    """
    title = f"Mutation score for {repository} dropped from {comparison.baseline}% to {comparison.score}%"
    shown = measurement.survivors[:SURVIVOR_LIMIT]
    lines = [
        "## What happened",
        (
            f"The weekly mutation run on `{repository}` scored {comparison.score}%, down from "
            f"{comparison.baseline}% on the previous run, more than the allowed drop of "
            f"{comparison.max_drop} points."
        ),
        "",
        f"Run: {run_url}",
        "",
        f"## Surviving mutants ({len(measurement.survivors)})",
        "Each one is a change to the code that no test noticed.",
        "",
        *(f"- `{survivor}`" for survivor in shown),
    ]
    if len(measurement.survivors) > len(shown):
        lines.append(f"- and {len(measurement.survivors) - len(shown)} more, listed in the run's artifact")
    return TicketPayload(team_id=team_id, title=title, body="\n".join(lines), priority="medium", triage=True)


Poster = Callable[[str, bytes, dict[str, str]], int]


def post(url: str, data: bytes, headers: dict[str, str]) -> int:
    """POST a body and return the response status.

    Args:
        url: The endpoint.
        data: The request body.
        headers: The request headers.

    Returns:
        The HTTP status code.
    """
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")  # noqa: S310
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return int(response.status)


def file_ticket(
    ticket: TicketPayload,
    api_url: str,
    workspace_id: str,
    api_key: str,
    poster: Poster = post,
) -> int:
    """File the ticket in Standupless.

    Args:
        ticket: The create issue payload.
        api_url: The Standupless API origin, for example https://api.example.com.
        workspace_id: The workspace the team belongs to.
        api_key: A workspace API key allowed to create issues in that team.
        poster: Sends the request; tests replace it.

    Returns:
        The HTTP status code of the create call.

    Raises:
        RuntimeError: Standupless did not answer 201 Created.
    """
    url = f"{api_url.rstrip('/')}/api/workspaces/{workspace_id}/issues"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    status = poster(url, json.dumps(ticket).encode(), headers)
    if status != HTTPStatus.CREATED:
        msg = f"Standupless answered {status} to the create issue call."
        raise RuntimeError(msg)
    return status


JsonPoster = Callable[[str, bytes, dict[str, str]], tuple[int, bytes]]


def post_json(url: str, data: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    """POST a body and return the response status and body.

    Args:
        url: The endpoint.
        data: The request body.
        headers: The request headers.

    Returns:
        The HTTP status code and the raw response body.
    """
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")  # noqa: S310
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return int(response.status), bytes(response.read())


class Tracker(Protocol):
    """An issue tracker the score-drop ticket can be filed in."""

    def file(self, ticket: TicketPayload) -> str:
        """File one ticket.

        Args:
            ticket: The ticket compare wrote.

        Returns:
            A short reference to the filed issue for the job log.
        """
        ...


@dataclass(frozen=True)
class StanduplessTracker:
    """Files the ticket through the Standupless create issue endpoint.

    Attributes:
        api_url: The Standupless API origin.
        workspace_id: The workspace the team belongs to.
        api_key: A workspace API key allowed to create issues in that team.
        poster: Sends the request; tests replace it.
    """

    api_url: str
    workspace_id: str
    api_key: str = field(repr=False)
    poster: Poster = post

    def file(self, ticket: TicketPayload) -> str:
        """File the ticket in the team's Standupless triage.

        Args:
            ticket: The ticket compare wrote.

        Returns:
            The team whose triage received it.
        """
        file_ticket(ticket, self.api_url, self.workspace_id, self.api_key, self.poster)
        return f"Standupless team {ticket['team_id']}"


def build_linear_input(ticket: TicketPayload, state_id: str) -> LinearIssueInput:
    """Turn the ticket into Linear's issue create input.

    Args:
        ticket: The ticket compare wrote, whose team_id is the Linear team id.
        state_id: The workflow state to file into, or empty for the team's default.

    Returns:
        The IssueCreateInput variables.
    """
    issue = LinearIssueInput(
        teamId=ticket["team_id"], title=ticket["title"], description=ticket["body"], priority=LINEAR_MEDIUM_PRIORITY
    )
    if state_id:
        issue["stateId"] = state_id
    return issue


def linear_issue_reference(status: int, raw: bytes) -> str:
    """Read the created issue out of Linear's issueCreate answer.

    Args:
        status: The HTTP status code.
        raw: The response body.

    Returns:
        The issue identifier and URL.

    Raises:
        RuntimeError: The call failed, answered GraphQL errors, or reported no success.
    """
    if status != HTTPStatus.OK:
        msg = f"Linear answered {status} to the issueCreate call."
        raise RuntimeError(msg)
    try:
        answer = json.loads(raw)
    except ValueError as error:
        msg = "Linear answered the issueCreate call with a body that is not JSON."
        raise RuntimeError(msg) from error
    body = cast("dict[str, object]", answer) if isinstance(answer, dict) else {}
    errors = body.get("errors")
    if errors:
        messages = [
            str(cast("dict[str, object]", error).get("message", "unknown error"))
            for error in cast("list[object]", errors)
            if isinstance(error, dict)
        ]
        msg = f"Linear refused the issueCreate call: {'; '.join(messages) or 'unknown error'}."
        raise RuntimeError(msg)
    data = body.get("data")
    created = cast("dict[str, object]", data).get("issueCreate") if isinstance(data, dict) else None
    if not isinstance(created, dict) or cast("dict[str, object]", created).get("success") is not True:
        msg = "Linear did not report success for the issueCreate call."
        raise RuntimeError(msg)
    issue = cast("dict[str, object]", created).get("issue")
    if not isinstance(issue, dict):
        return "Linear issue"
    fields = cast("dict[str, object]", issue)
    return f"{fields.get('identifier', 'Linear issue')} {fields.get('url', '')}".strip()


@dataclass(frozen=True)
class LinearTracker:
    """Files the ticket through Linear's GraphQL issueCreate mutation.

    Attributes:
        api_key: A Linear API key allowed to create issues in the team.
        state_id: The workflow state to file into, or empty for the team's default.
        poster: Sends the request; tests replace it.
    """

    api_key: str = field(repr=False)
    state_id: str = ""
    poster: JsonPoster = post_json

    def file(self, ticket: TicketPayload) -> str:
        """File the ticket as one Linear issue.

        Args:
            ticket: The ticket compare wrote, whose team_id is the Linear team id.

        Returns:
            The created issue's identifier and URL.
        """
        payload = {"query": LINEAR_ISSUE_CREATE, "variables": {"input": build_linear_input(ticket, self.state_id)}}
        headers = {"Authorization": self.api_key, "Content-Type": "application/json"}
        status, raw = self.poster(LINEAR_API_URL, json.dumps(payload).encode(), headers)
        return linear_issue_reference(status, raw)


def write_outputs(outputs: dict[str, str]) -> None:
    """Append step outputs to GITHUB_OUTPUT when the runner provides it.

    Args:
        outputs: The output names and values.
    """
    target = os.environ.get("GITHUB_OUTPUT")
    if not target:
        return
    with Path(target).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{name}={value}\n" for name, value in outputs.items())


def run_measure(args: argparse.Namespace) -> int:
    """Handle the measure command.

    Args:
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    report = Path(args.report)
    if args.language == "python":
        stats = cast("MutmutStats", json.loads(report.read_text(encoding="utf-8")))
        results = Path(args.results).read_text(encoding="utf-8") if args.results else ""
        measurement = measure_mutmut(stats, results)
    else:
        measurement = measure_stryker(json.loads(report.read_text(encoding="utf-8")))
    Path(args.output).write_text(json.dumps(measurement.to_json(), indent=2) + "\n", encoding="utf-8")
    score = "" if measurement.score is None else str(measurement.score)
    write_outputs({"score": score, "survivors": str(len(measurement.survivors))})
    print(f"Mutation score {score or 'unavailable'} with {len(measurement.survivors)} surviving mutants.")
    return 0


def run_compare(args: argparse.Namespace) -> int:
    """Handle the compare command.

    Args:
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    stored = json.loads(Path(args.current).read_text(encoding="utf-8"))
    measurement = Measurement(
        language=stored["language"],
        detected=int(stored["detected"]),
        undetected=int(stored["undetected"]),
        survivors=[str(survivor) for survivor in stored["survivors"]],
    )
    comparison = compare(measurement.score, read_baseline(Path(args.baseline)), args.max_drop)
    ticket_path = Path(args.ticket)
    if comparison.dropped:
        ticket = build_ticket(measurement, comparison, args.repository, args.run_url, args.team_id)
        ticket_path.write_text(json.dumps(ticket, indent=2) + "\n", encoding="utf-8")
    elif ticket_path.exists():
        ticket_path.unlink()
    write_outputs(
        {
            "baseline-score": "" if comparison.baseline is None else str(comparison.baseline),
            "dropped": "true" if comparison.dropped else "false",
        }
    )
    print(json.dumps(asdict(comparison)))
    return 0


def run_file(args: argparse.Namespace) -> int:
    """Handle the file command.

    Args:
        args: The parsed arguments.

    Returns:
        The exit status.
    """
    tracker = make_tracker(args)
    if tracker is None:
        return 0 if args.tracker == "linear" else 1
    ticket = cast("TicketPayload", json.loads(Path(args.ticket).read_text(encoding="utf-8")))
    reference = tracker.file(ticket)
    print(f"Filed in {reference}: {ticket['title']}")
    return 0


def make_tracker(args: argparse.Namespace) -> Tracker | None:
    """Build the tracker the file command was asked to use.

    A missing Standupless key is an error. A missing Linear key only warns, so a caller can
    choose Linear before its secret exists without failing the run.

    Args:
        args: The parsed file command arguments.

    Returns:
        The tracker, or None when it cannot file.
    """
    if args.tracker == "linear":
        linear_key = os.environ.get(LINEAR_ENV_NAME, "")
        if not linear_key:
            print(f"::warning::{LINEAR_ENV_NAME} is empty, so the ticket was not filed in Linear.", file=sys.stderr)
            return None
        return LinearTracker(api_key=linear_key, state_id=args.linear_state_id)
    api_key = os.environ.get(STANDUPLESS_ENV_NAME, "")
    if not api_key:
        print(f"::error::{STANDUPLESS_ENV_NAME} is empty, so the ticket cannot be filed.", file=sys.stderr)
        return None
    if not args.api_url or not args.workspace_id:
        print("::error::--api-url and --workspace-id are required to file in Standupless.", file=sys.stderr)
        return None
    return StanduplessTracker(api_url=args.api_url, workspace_id=args.workspace_id, api_key=api_key)


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The parsed arguments, with the command's handler in `handler`.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)

    measure = commands.add_parser("measure", help="Reduce a mutmut or Stryker run to a score file.")
    measure.add_argument("--language", choices=["python", "typescript"], required=True)
    measure.add_argument("--report", required=True, help="mutmut-cicd-stats.json or Stryker's mutation.json.")
    measure.add_argument("--results", default="", help="The output of mutmut results, for Python.")
    measure.add_argument("--output", required=True)
    measure.set_defaults(handler=run_measure)

    compare_command = commands.add_parser("compare", help="Compare a score file with the baseline.")
    compare_command.add_argument("--current", required=True)
    compare_command.add_argument("--baseline", required=True)
    compare_command.add_argument("--max-drop", type=float, required=True)
    compare_command.add_argument("--repository", required=True)
    compare_command.add_argument("--run-url", required=True)
    compare_command.add_argument("--team-id", default="")
    compare_command.add_argument("--ticket", required=True)
    compare_command.set_defaults(handler=run_compare)

    file_command = commands.add_parser("file", help="File the ticket compare wrote.")
    file_command.add_argument("--ticket", required=True)
    file_command.add_argument("--tracker", choices=["standupless", "linear"], default="standupless")
    file_command.add_argument("--api-url", default="", help="Standupless API origin.")
    file_command.add_argument("--workspace-id", default="", help="Standupless workspace id.")
    file_command.add_argument("--linear-state-id", default="", help="Linear workflow state, empty for the default.")
    file_command.set_defaults(handler=run_file)

    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command.

    Args:
        argv: The arguments after the program name; the process arguments when None.

    Returns:
        The exit status.
    """
    args = parse_args(sys.argv[1:] if argv is None else argv)
    handler = cast("Callable[[argparse.Namespace], int]", args.handler)
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
