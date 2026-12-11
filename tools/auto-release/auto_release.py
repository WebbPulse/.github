"""Decide which product repositories get an automatic release pull request today.

For each repository in the config, a release is due when `staging` carries commits that
`main` lacks, the oldest of them is older than the threshold (12 hours by default), no
release pull request into `main` is already open, and one of the newest staging commits
has a passing `e2e (staging)` check run from GitHub Actions. The newest such commit is the
one released, under the title `<tracking issue>: Release <YYYY-MM-DD>`.

The script only reads. It writes the due releases as a JSON matrix to `GITHUB_OUTPUT`
for auto-release.yml, which hands each one to release-branch.yml in live mode, and a
table of every repository's outcome to the job summary.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol, TypedDict, cast

API_URL = "https://api.github.com"
STAGING_BRANCH = "staging"
PRODUCTION_BRANCH = "main"
CHECK_NAME = "e2e (staging)"
CHECK_APP = "github-actions"
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ISSUE_PATTERN = re.compile(r"^([A-Z][A-Z0-9]*)-[1-9][0-9]*$")
MAX_SEARCH_DEPTH = 100
HTTP_FORBIDDEN = 403
HTTP_TOO_MANY_REQUESTS = 429

Outcome = Literal[
    "due",
    "up-to-date",
    "not-due",
    "release-open",
    "no-green-commit",
    "rate-limited",
    "error",
]
Mode = Literal["dry-run", "live"]

JsonValue = object


class ConfigError(Exception):
    """A config file or command line value the planner cannot use."""


class ApiError(Exception):
    """A GitHub API request that did not succeed.

    Attributes:
        status: The HTTP status, 0 when no response arrived.
        rate_limited: True when GitHub refused the request for the rate limit.
    """

    def __init__(self, message: str, *, status: int, rate_limited: bool) -> None:
        """Record the failure.

        Args:
            message: What failed.
            status: The HTTP status, 0 when no response arrived.
            rate_limited: True when GitHub refused the request for the rate limit.
        """
        super().__init__(message)
        self.status = status
        self.rate_limited = rate_limited


class GitHub(Protocol):
    """The read-only slice of the GitHub REST API the planner needs."""

    def get(self, path: str) -> JsonValue:
        """Read one API path.

        Args:
            path: The path after the API root, with its query string.

        Returns:
            The decoded JSON body.

        Raises:
            ApiError: When the request does not succeed.
        """
        ...


class RestClient:
    """A GitHub REST client over urllib, authenticated with a bearer token."""

    def __init__(self, token: str, *, base_url: str = API_URL) -> None:
        """Keep the token and API root.

        Args:
            token: The token sent as the bearer credential.
            base_url: The API root.
        """
        self._token = token
        self._base_url = base_url.rstrip("/")

    def get(self, path: str) -> JsonValue:
        """Read one API path, never retrying.

        A rate limit refusal raises at once rather than waiting, so a run that runs out of
        budget stops querying instead of spending what other workflows share.

        Args:
            path: The path after the API root, with its query string.

        Returns:
            The decoded JSON body.

        Raises:
            ApiError: When the request does not succeed.
        """
        request = urllib.request.Request(  # noqa: S310
            f"{self._base_url}/{path}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "webbpulse-auto-release",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                return cast("JsonValue", json.load(response))
        except urllib.error.HTTPError as error:
            remaining = error.headers.get("x-ratelimit-remaining")
            limited = error.code == HTTP_TOO_MANY_REQUESTS or (
                error.code == HTTP_FORBIDDEN and remaining == "0"
            )
            message = f"GET {path} returned HTTP {error.code}"
            raise ApiError(message, status=error.code, rate_limited=limited) from error
        except urllib.error.URLError as error:
            message = f"GET {path} failed: {error.reason}"
            raise ApiError(message, status=0, rate_limited=False) from error


class Target(TypedDict):
    """One product repository and the ticket its release pull requests reference.

    Attributes:
        repository: The repository as owner/name.
        team: The Standupless team key that owns it.
        tracking_issue: The standing release-tracking issue key, such as STUP-960.
    """

    repository: str
    team: str
    tracking_issue: str


class MatrixEntry(TypedDict):
    """One release for auto-release.yml to hand to release-branch.yml.

    Attributes:
        repository: The repository as owner/name.
        sha: The staging commit to release.
        title: The pull request title.
    """

    repository: str
    sha: str
    title: str


@dataclass(frozen=True)
class Settings:
    """How the planner judges a repository.

    Attributes:
        threshold: How long the oldest unreleased commit must have waited.
        search_depth: How many newest staging commits to search for a green one.
    """

    threshold: timedelta
    search_depth: int


@dataclass(frozen=True)
class Decision:
    """What the planner decided for one repository.

    Attributes:
        repository: The repository as owner/name.
        outcome: The decision.
        detail: A sentence explaining it.
        sha: The commit to release, when the release is due.
        title: The pull request title, when the release is due.
    """

    repository: str
    outcome: Outcome
    detail: str
    sha: str | None = None
    title: str | None = None


def load_targets(path: Path) -> list[Target]:
    """Read and validate the repository config.

    Args:
        path: The JSON config file.

    Returns:
        The repositories in file order.

    Raises:
        ConfigError: When the file is malformed or an entry is invalid.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        message = f"Cannot read {path}: {error}"
        raise ConfigError(message) from error
    entries = document.get("repositories") if isinstance(document, dict) else None
    if not isinstance(entries, list) or not entries:
        message = f"{path} needs a non-empty `repositories` list."
        raise ConfigError(message)
    targets: list[Target] = []
    seen: set[str] = set()
    for entry in cast("list[object]", entries):
        target = _target(entry, path)
        if target["repository"] in seen:
            message = f"{path} lists {target['repository']} twice."
            raise ConfigError(message)
        seen.add(target["repository"])
        targets.append(target)
    return targets


def _target(entry: object, path: Path) -> Target:
    """Validate one config entry.

    Args:
        entry: The decoded entry.
        path: The config file, for error messages.

    Returns:
        The entry as a Target.

    Raises:
        ConfigError: When a field is missing or malformed.
    """
    if not isinstance(entry, dict):
        message = f"{path}: every repository entry must be an object."
        raise ConfigError(message)
    fields = cast("dict[str, object]", entry)
    repository, team, issue = (
        fields.get("repository"),
        fields.get("team"),
        fields.get("tracking_issue"),
    )
    if not isinstance(repository, str) or not REPOSITORY_PATTERN.fullmatch(repository):
        message = f"{path}: repository must be owner/name, got {repository!r}."
        raise ConfigError(message)
    if not isinstance(team, str) or not isinstance(issue, str):
        message = f"{path}: {repository} needs a team and a tracking_issue."
        raise ConfigError(message)
    match = ISSUE_PATTERN.fullmatch(issue)
    if match is None or match.group(1) != team:
        message = f"{path}: {repository} tracking_issue {issue!r} must be a {team}-N key."
        raise ConfigError(message)
    return Target(repository=repository, team=team, tracking_issue=issue)


def select_targets(targets: list[Target], only: str) -> list[Target]:
    """Narrow the targets to a comma or newline separated list of repositories.

    Args:
        targets: Every configured repository.
        only: Repository names, with or without the owner; empty keeps all of them.

    Returns:
        The selected targets in config order.

    Raises:
        ConfigError: When a name is not in the config.
    """
    names = [name.strip() for name in re.split(r"[,\n]", only) if name.strip()]
    if not names:
        return targets
    selected: list[Target] = []
    for name in names:
        match = [
            target
            for target in targets
            if name in {target["repository"], target["repository"].split("/", 1)[1]}
        ]
        if not match:
            message = f"{name} is not in the auto-release config."
            raise ConfigError(message)
        selected.extend(target for target in match if target not in selected)
    return [target for target in targets if target in selected]


def settings_from(threshold_hours: float, search_depth: int) -> Settings:
    """Validate the threshold and search depth.

    Args:
        threshold_hours: How many hours the oldest unreleased commit must have waited.
        search_depth: How many newest staging commits to search, 1 to 100.

    Returns:
        The settings.

    Raises:
        ConfigError: When either is out of range.
    """
    if not 1 <= search_depth <= MAX_SEARCH_DEPTH:
        message = f"--search-depth must be 1 to {MAX_SEARCH_DEPTH}, got {search_depth}."
        raise ConfigError(message)
    if threshold_hours < 0:
        message = f"--threshold-hours must not be negative, got {threshold_hours}."
        raise ConfigError(message)
    return Settings(timedelta(hours=threshold_hours), search_depth)


def resolve_mode(event: str, dry_run_input: str, *, has_client_id: bool) -> Mode:
    """Decide whether this run opens pull requests or only lists them.

    A dispatch is a dry run unless its dry-run input is false. A schedule runs live
    once the release App's client id is configured, and as a dry run until then.

    Args:
        event: The triggering event name.
        dry_run_input: The dispatch's dry-run input, `true` or `false`; empty on a schedule.
        has_client_id: Whether the RELEASE_APP_CLIENT_ID variable is set.

    Returns:
        The mode.

    Raises:
        ConfigError: When a dispatch asks for live mode without the App configured.
    """
    if event == "workflow_dispatch":
        if dry_run_input != "false":
            return "dry-run"
        if not has_client_id:
            message = (
                "Live mode needs the release App: set the RELEASE_APP_CLIENT_ID variable "
                "on WebbPulse/.github and the RELEASE_APP_PRIVATE_KEY secret in its "
                "`release` Environment."
            )
            raise ConfigError(message)
        return "live"
    return "live" if has_client_id else "dry-run"


def _parse_time(value: str) -> datetime:
    """Parse a GitHub timestamp.

    Args:
        value: An ISO 8601 timestamp such as 2026-12-09T10:00:00Z.

    Returns:
        The aware datetime.
    """
    return datetime.fromisoformat(value)


def _hours(delta: timedelta) -> str:
    """Format a duration in hours.

    Args:
        delta: The duration.

    Returns:
        The hours to one decimal place, such as `17.5h`.
    """
    return f"{delta.total_seconds() / 3600:.1f}h"


def _as_dict(value: JsonValue, what: str) -> dict[str, object]:
    """Narrow an API body to an object.

    Args:
        value: The decoded body.
        what: What was requested, for the error message.

    Returns:
        The body as a mapping.

    Raises:
        ApiError: When the body is not an object.
    """
    if not isinstance(value, dict):
        message = f"{what} did not return an object"
        raise ApiError(message, status=200, rate_limited=False)
    return cast("dict[str, object]", value)


def _as_list(value: JsonValue, what: str) -> list[dict[str, object]]:
    """Narrow an API body to a list of objects.

    Args:
        value: The decoded body.
        what: What was requested, for the error message.

    Returns:
        The body as a list of mappings.

    Raises:
        ApiError: When the body is not a list of objects.
    """
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        message = f"{what} did not return a list of objects"
        raise ApiError(message, status=200, rate_limited=False)
    return cast("list[dict[str, object]]", value)


def _nested(value: object, *keys: str) -> object:
    """Walk nested mappings.

    Args:
        value: The outer mapping.
        *keys: The keys to follow in order.

    Returns:
        The value found, or None when a level is missing.
    """
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = cast("dict[str, object]", value).get(key)
    return value


def check_state(api: GitHub, repository: str, sha: str) -> str:
    """Return the state of the newest e2e (staging) run from GitHub Actions on a commit.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        sha: The commit.

    Returns:
        The conclusion of a completed run, the status of a running one, or `missing`.
    """
    name = urllib.parse.quote(CHECK_NAME, safe="")
    body = _as_dict(
        api.get(
            f"repos/{repository}/commits/{sha}/check-runs?check_name={name}&filter=all&per_page=100"
        ),
        "check-runs",
    )
    runs = [
        run
        for run in _as_list(body.get("check_runs", []), "check-runs")
        if _nested(run, "app", "slug") == CHECK_APP
    ]
    if not runs:
        return "missing"
    newest = max(runs, key=lambda run: (str(run.get("started_at") or ""), _int(run.get("id"))))
    if newest.get("status") == "completed":
        return str(newest.get("conclusion") or "missing")
    return str(newest.get("status") or "missing")


def _int(value: object) -> int:
    """Read an integer field, 0 when absent.

    Args:
        value: The field.

    Returns:
        The integer, or 0.
    """
    return value if isinstance(value, int) else 0


def plan_repository(api: GitHub, target: Target, now: datetime, settings: Settings) -> Decision:
    """Decide whether one repository gets a release pull request.

    Args:
        api: The GitHub client.
        target: The repository and its tracking issue.
        now: The current time, aware.
        settings: The threshold and search depth.

    Returns:
        The decision.
    """
    repository = target["repository"]
    compare = _as_dict(
        api.get(f"repos/{repository}/compare/{PRODUCTION_BRANCH}...{STAGING_BRANCH}"),
        "compare",
    )
    ahead = _int(compare.get("ahead_by"))
    if ahead == 0:
        return Decision(
            repository,
            "up-to-date",
            f"{PRODUCTION_BRANCH} has every {STAGING_BRANCH} commit.",
        )
    unreleased = _as_list(compare.get("commits", []), "compare commits")
    dates = [
        _parse_time(date)
        for commit in unreleased
        if isinstance(date := _nested(commit, "commit", "committer", "date"), str)
    ]
    if dates:
        waited = now - min(dates)
        if waited < settings.threshold:
            return Decision(
                repository,
                "not-due",
                f"{ahead} unreleased commits; the oldest has waited {_hours(waited)}, "
                f"under {_hours(settings.threshold)}.",
            )
        waiting = f"{ahead} unreleased commits; the oldest has waited {_hours(waited)}."
    else:
        waiting = f"{ahead} unreleased commits."

    pulls = _as_list(
        api.get(f"repos/{repository}/pulls?state=open&base={PRODUCTION_BRANCH}&per_page=100"),
        "pulls",
    )
    for pull in pulls:
        ref = _nested(pull, "head", "ref")
        same_repository = _nested(pull, "head", "repo", "full_name") == repository
        if (
            same_repository
            and isinstance(ref, str)
            and (ref.startswith("release/") or ref == STAGING_BRANCH)
        ):
            return Decision(
                repository,
                "release-open",
                f"Release pull request #{pull.get('number')} ({ref}) is already open.",
            )

    known = {str(commit.get("sha")) for commit in unreleased}
    complete = len(known) >= ahead
    candidates = _as_list(
        api.get(
            f"repos/{repository}/commits?sha={STAGING_BRANCH}&per_page={settings.search_depth}"
        ),
        "commits",
    )
    for candidate in candidates:
        sha = str(candidate.get("sha"))
        if complete and sha not in known:
            break
        if check_state(api, repository, sha) == "success":
            title = f"{target['tracking_issue']}: Release {now.strftime('%Y-%m-%d')}"
            return Decision(repository, "due", waiting, sha=sha, title=title)
    return Decision(
        repository,
        "no-green-commit",
        f"{waiting} No unreleased commit among the newest {settings.search_depth} on "
        f"{STAGING_BRANCH} has a passing {CHECK_NAME}.",
    )


def plan(api: GitHub, targets: list[Target], now: datetime, settings: Settings) -> list[Decision]:
    """Decide every repository, stopping all queries once the rate limit is hit.

    Args:
        api: The GitHub client.
        targets: The repositories to judge.
        now: The current time, aware.
        settings: The threshold and search depth.

    Returns:
        One decision per target, in order.
    """
    decisions: list[Decision] = []
    limited = False
    for target in targets:
        if limited:
            decisions.append(
                Decision(
                    target["repository"],
                    "rate-limited",
                    "Skipped: the REST budget ran out.",
                )
            )
            continue
        try:
            decisions.append(plan_repository(api, target, now, settings))
        except ApiError as error:
            limited = error.rate_limited
            outcome: Outcome = "rate-limited" if limited else "error"
            decisions.append(Decision(target["repository"], outcome, str(error)))
    return decisions


def matrix(decisions: list[Decision]) -> list[MatrixEntry]:
    """Build the release matrix from the due decisions.

    Args:
        decisions: Every decision.

    Returns:
        One entry per due release.
    """
    return [
        MatrixEntry(repository=decision.repository, sha=decision.sha, title=decision.title)
        for decision in decisions
        if decision.outcome == "due" and decision.sha and decision.title
    ]


def summary(decisions: list[Decision], mode: Mode) -> str:
    """Render the decisions as a Markdown job summary.

    Args:
        decisions: Every decision.
        mode: The run's mode.

    Returns:
        The summary.
    """
    verb = "Opening" if mode == "live" else "Would open (dry run)"
    lines = [
        "### Automatic release pull requests",
        "",
        "| Repository | Outcome | Release | Detail |",
        "| --- | --- | --- | --- |",
    ]
    for decision in decisions:
        release = ""
        if decision.outcome == "due" and decision.sha:
            release = f"{verb}: `{decision.title}` at `{decision.sha[:7]}`"
        detail = decision.detail.replace("|", "\\|")
        lines.append(f"| {decision.repository} | {decision.outcome} | {release} | {detail} |")
    return "\n".join(lines) + "\n"


def _append(path: str | None, text: str) -> None:
    """Append text to a GitHub Actions file, when the variable names one.

    Args:
        path: The file, or None outside Actions.
        text: The text to append.
    """
    if path:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(text)


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(description="Plan automatic release pull requests.")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("repos.json"))
    parser.add_argument("--only", default="", help="Comma separated repositories; empty is all.")
    parser.add_argument("--event", default="schedule")
    parser.add_argument("--dry-run-input", default="")
    parser.add_argument("--has-client-id", default="false")
    parser.add_argument("--threshold-hours", type=float, default=12.0)
    parser.add_argument("--search-depth", type=int, default=30)
    parser.add_argument("--now", default="", help="ISO 8601 time to judge at; empty is now.")
    return parser.parse_args(argv)


def run(argv: list[str], api: GitHub | None = None) -> int:
    """Plan the releases and write the matrix, mode and summary.

    Args:
        argv: The arguments after the program name.
        api: The GitHub client; None builds one from GH_TOKEN.

    Returns:
        0 when every repository was judged, 1 when any could not be or the input was bad.
    """
    args = parse_args(argv)
    try:
        settings = settings_from(args.threshold_hours, args.search_depth)
        mode = resolve_mode(
            args.event, args.dry_run_input, has_client_id=args.has_client_id == "true"
        )
        targets = select_targets(load_targets(args.config), args.only)
    except ConfigError as error:
        sys.stdout.write(f"::error::{error}\n")
        return 1
    if api is None:
        api = RestClient(os.environ.get("GH_TOKEN", ""))
    now = _parse_time(args.now) if args.now else datetime.now(UTC)

    decisions = plan(api, targets, now, settings)
    releases = matrix(decisions)
    for decision in decisions:
        level = "::error::" if decision.outcome in {"error", "rate-limited"} else ""
        sha = f" {decision.sha}" if decision.sha else ""
        sys.stdout.write(
            f"{level}{decision.repository}: {decision.outcome}{sha}. {decision.detail}\n"
        )
    sys.stdout.write(f"Mode: {mode}. {len(releases)} release pull requests due.\n")

    _append(
        os.environ.get("GITHUB_OUTPUT"),
        f"mode={mode}\nmatrix={json.dumps(releases, separators=(',', ':'))}\n",
    )
    _append(os.environ.get("GITHUB_STEP_SUMMARY"), summary(decisions, mode))
    return 1 if any(d.outcome in {"error", "rate-limited"} for d in decisions) else 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
