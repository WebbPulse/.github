"""Promote each product's last known good staging commit and merge opted-in releases.

The planner (`--stage plan`) judges every repository in the config. It walks the staging
commits `main` lacks, newest first, and promotes the newest one that is last known good:
`all-checks-passed` and `e2e (staging)` passed on it, and the plane's apply of the
product's staging workspace on it did not fail. Commits newer than that one are left
behind with the reason each one is not good yet, and roll into a later night. When no
unreleased commit is good, or the open release already pins the chosen commit, nothing
happens. Two runs a day do the work: the first pass opens the releases and the second,
at least 90 minutes later, merges what the first opened once CI is green. A repository
whose release branch is dated today (UTC), open or merged, is left alone, so the second
pass never supersedes or repeats the first. A due release is written as a JSON matrix to
`GITHUB_OUTPUT` for auto-release.yml, which hands it to release-branch.yml, with a pull
request body that lists the promoted commit, the pull requests and tickets it carries and
the commits left behind.

Three guards keep a deliberately pulled change out of a release. A candidate that carries
a commit a newer unreleased commit reverts is left behind, while the revert itself stays
eligible; a revert is read from `This reverts commit <sha>`, GitHub's `Revert "<subject>"`
title, or a `reverts #N` reference to the reverted pull request. A commit whose release pull
request was closed without merging is never cut again, on the same night or a later one.
Once a newer commit's `e2e (staging)` reached success or failure, an older commit counts
only if its own run finished before that, so re-running a superseded commit's e2e cannot
turn it into the candidate.

A repository the planner cannot release, because no unreleased commit is known good or it
could not be judged, and a release a gate holds are listed in the log and job summary with
`--report`, which auto-release.yml sets. The plan stage then writes `held` to
`GITHUB_OUTPUT`, true when a live run finds a held release or cannot tell, and the workflow
ends red so the release doorbell raises an alarm.

The gate (`--stage gate`) picks those two runs. GitHub starts scheduled runs late and drops
many, so auto-release.yml schedules a run every 20 minutes from 04:07 to 11:47 Pacific and lets
the gate choose: the first pass is the earliest scheduled run created at or after 04:00
Pacific, and the second pass is the earliest created at least 90 minutes after it. Every
other scheduled run stops at the gate and succeeds with its jobs skipped. The choice
depends only on the runs' creation times and ids, so every run of a day agrees on it. A
dispatch always goes. The gate reads with the workflow's `GITHUB_TOKEN` and `actions:
read`; when it cannot read the runs, the run warns and stops.

Every repository in the config is judged by every stage; there is no hand-set freeze.
A config entry that still sets `frozen` is refused.

The merger (`--stage merge`) runs for each repository whose config sets `auto_merge` to
`true` (live) or `"dry-run"` (judged and reported, never written). It honours a
`release-freeze` status someone set to failure on the staging head or the release head,
then puts its own pending `release-freeze` status on the staging head and judges the open
release pull request's gates: `all-checks-passed` and, for a product with a staging
workspace, `e2e (staging)` green on the head, the head still a last known good staging
commit, a CLEAN merge state, a production plan that did not error and destroys or replaces
only resource types in `REPLACEABLE_TYPES`, plain deletes of `DELETABLE_TYPES`, or
addresses in the repository's `plan_allowlist`, and no workflow changes. It
merges as a merge commit when every gate holds. After a merge it asserts that `main` gained
nothing but the merge commit, and hands the rule suite check to the owning orchestrator,
since the release App holds no Administration permission. A failing gate is commented on
the pull request, which stays open. Its own freeze lifts when the stage ends.

`--stage prepare` resolves the mode and lists the opted-in repositories for the merge
matrix without calling the API.

`--stage promote --repository OWNER/NAME` is promote-on-green for one repository, run each
time its staging E2E, CI or plane check completes. A repository whose `auto_merge` is off is
not enrolled and nothing is done. Otherwise it runs the merger on any open `release/*` pull
request, then the planner, without the once-a-day rule: the open release checks and the
`main...staging` compare keep it idempotent, so a repository may release several times a
day. It writes `result` (not-enrolled, merged, held, due, up-to-date, release-open,
no-green-commit or error) and `mode` to `GITHUB_OUTPUT`, and for a due release its `sha`,
`title`, `supersede`, `notes` and the whole entry as `release`. The step summary names why
nothing was released. Every judged outcome exits 0; bad config or an API error exits 1.

A dry run makes only GitHub read calls and needs no AWS profile: the plane's applies are
read from its GitHub check runs, and nothing is frozen, commented or merged. The planner
writes only that issue, since release-branch.yml opens the release pull requests.
Every call is made as whoever owns the token in `GH_TOKEN`. auto-release.yml passes the
workflow's read-only `GITHUB_TOKEN` to the planner and to a dry-run merger, and mints the
release App token only for a live merger.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import json
import os
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Literal, Protocol, TypedDict, cast
from zoneinfo import ZoneInfo

API_URL = "https://api.github.com"
STAGING_BRANCH = "staging"
PRODUCTION_BRANCH = "main"
ALL_CHECKS = "all-checks-passed"
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
CI_RUNS_WITHOUT_A_HOLD = frozenset({"cancelled", "skipped", "success"})
E2E_CHECK = "e2e (staging)"
CHECK_APP = "github-actions"
PLANE_APP = "webbpulse-terraform"
PLANE_CHECK = "webbpulse-terraform"
FREEZE_CONTEXT = "release-freeze"
FROZEN_STATES = frozenset({"failure", "error"})
GATE_MARKER = "<!-- auto-release-gates -->"
DRAFT_MARKER = "<!-- auto-release-draft -->"
PLANE_NOTHING_TO_RUN = "No runs needed"
NOT_RELEASED: frozenset[str] = frozenset({"no-green-commit", "error", "rate-limited"})
PRODUCT_ENVIRONMENTS: frozenset[str] = frozenset({"staging", "production"})
DEFAULT_OWNER = "WebbPulse"
WORKSPACE_LOOKBACK = 30
WORKFLOWS_PATH = ".github/workflows"
PROMOTE_CALLER = re.compile(
    r"""^\s*(?:-\s+)?uses:\s*["']?WebbPulse/\.github/\.github/workflows/promote\.yml@v3(?=["'\s]|$)""",
    re.MULTILINE,
)
NO_CALLER = "No workflow on `main` calls promote.yml@v3."
ENROLLMENT_HEADING = "### Auto-release enrollment (report-only)"
ATTENTION: frozenset[str] = frozenset(
    {
        "not-enrolled",
        "not-live",
        "no-staging-branch",
        "missing-environments",
        "unknown-workspace",
        "no-promote-caller",
        "discovery-failed",
    }
)
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ISSUE_PATTERN = re.compile(r"^([A-Z][A-Z0-9]*)-[1-9][0-9]*$")
WORKSPACE_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
TICKET_PATTERN = re.compile(r"\b([A-Z][A-Z0-9]+-[1-9][0-9]*)\b")
PULL_PATTERN = re.compile(r"\(#([1-9][0-9]*)\)\s*$")
REVERT_SHA_PATTERN = re.compile(
    r"\breverts?\s+(?:commit\s+)?`?([0-9a-fA-F]{7,40})\b", re.IGNORECASE
)
REVERT_PULL_PATTERN = re.compile(
    r"\breverts?\s+(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#([1-9][0-9]*)\b", re.IGNORECASE
)
REVERT_SUBJECT_PATTERN = re.compile(r'^Revert "(.+)"(?:\s*\(#[1-9][0-9]*\))?\s*$')
TERMINAL_E2E: frozenset[str] = frozenset({"success", "failure"})
DESTROY_PATTERN = re.compile(r"\b([0-9]+) to destroy\b")
NO_CHANGES_PATTERN = re.compile(r"\bTerraform plan: no changes\.")
RESOURCE_REMOVAL_PATTERN = re.compile(
    r"^\s*#\s+(?P<address>\S+)\s+(?P<action>will be destroyed|must be replaced)\b", re.MULTILINE
)
PLANE_REMOVAL_PATTERN = re.compile(
    r"^- (`+) ?(?P<action>-/\+|-) (?P<address>.+?) ?\1(?!`)", re.MULTILINE
)
DELETE_ACTIONS: frozenset[str] = frozenset({"will be destroyed", "-"})
ADDRESS_TYPE_PATTERN = re.compile(
    r"""(?:module\.[A-Za-z_][\w-]*(?:\[(?:[0-9]+|"(?:[^"\\]|\\.)*")\])?\.)*"""
    r"""(?P<type>[a-z][a-z0-9]*_[a-z0-9_]+)\.[A-Za-z_][\w-]*"""
    r"""(?:\[(?:[0-9]+|"(?:[^"\\]|\\.)*")\])?"""
)
REPLACEABLE_TYPES: frozenset[str] = frozenset(
    {
        "aws_acm_certificate_validation",
        "aws_apigatewayv2_api_mapping",
        "aws_apigatewayv2_authorizer",
        "aws_apigatewayv2_integration",
        "aws_apigatewayv2_route",
        "aws_apigatewayv2_route_response",
        "aws_budgets_budget",
        "aws_ce_anomaly_subscription",
        "aws_cloudfront_cache_policy",
        "aws_cloudfront_function",
        "aws_cloudfront_origin_access_control",
        "aws_cloudfront_response_headers_policy",
        "aws_cloudwatch_event_rule",
        "aws_cloudwatch_event_target",
        "aws_cloudwatch_log_metric_filter",
        "aws_cloudwatch_log_resource_policy",
        "aws_cloudwatch_log_subscription_filter",
        "aws_cloudwatch_metric_alarm",
        "aws_ecr_lifecycle_policy",
        "aws_ecr_repository_policy",
        "aws_ecs_task_definition",
        "aws_iam_policy",
        "aws_iam_role_policy",
        "aws_iam_role_policy_attachment",
        "aws_lambda_function_event_invoke_config",
        "aws_lambda_permission",
        "aws_s3_bucket_cors_configuration",
        "aws_s3_bucket_notification",
        "aws_scheduler_schedule",
        "aws_servicequotas_service_quota",
        "aws_sesv2_configuration_set_event_destination",
        "aws_sns_topic_policy",
        "aws_sqs_queue_policy",
        "aws_sqs_queue_redrive_allow_policy",
    }
)
DELETABLE_TYPES: frozenset[str] = frozenset(
    {"aws_iam_role", "aws_kms_alias", "aws_route53_record"}
)
MAX_SEARCH_DEPTH = 100
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
PAGE_SIZE = 100
HTTP_TOO_MANY_REQUESTS = 429
WORKFLOWS_PREFIX = ".github/workflows/"
REVIEWER_APP_LOGIN = "webbpulse-reviewer[bot]"
REVIEWER_VERDICTS = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})
REVIEW_PAGE_SIZE = 100
COMMIT_FILE_LIMIT = 3000
COMPARE_FILE_LIMIT = 300
MERGE_PARENTS = 2
CHECK_RUNS_PAGE = 100
RELEASE_STARTING = timedelta(minutes=10)
RELEASE_IN_FLIGHT = timedelta(hours=2)
WORKFLOW_FILE = "auto-release.yml"
PACIFIC = ZoneInfo("America/Los_Angeles")
FIRST_PASS_FROM = time(4, 0)
SECOND_PASS_GAP = timedelta(minutes=90)

Outcome = Literal[
    "due",
    "up-to-date",
    "release-open",
    "no-green-commit",
    "rate-limited",
    "error",
]
MergeOutcome = Literal["no-release", "merged", "would-merge", "held", "error"]
Mode = Literal["dry-run", "live"]
AutoMerge = Literal["off", "dry-run", "live"]
Stage = Literal["gate", "enroll", "prepare", "plan", "merge", "promote"]
PromoteOutcome = Literal[
    "not-enrolled",
    "merged",
    "held",
    "due",
    "up-to-date",
    "release-open",
    "no-green-commit",
    "error",
]
EnrollmentStatus = Literal[
    "live",
    "not-enrolled",
    "not-live",
    "excluded",
    "no-staging-branch",
    "missing-environments",
    "unknown-workspace",
    "no-promote-caller",
    "discovery-failed",
]
GateRole = Literal["dispatch", "first-pass", "second-pass", "skipped"]
StatusState = Literal["pending", "success", "error"]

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


class ReleaseInvariantError(Exception):
    """A merged release broke an invariant: a bypassed rule suite or a diverged main."""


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


class GitHubWriter(GitHub, Protocol):
    """The slice of the GitHub REST API the merger needs, reads and writes."""

    def post(self, path: str, body: dict[str, object]) -> JsonValue:
        """Create something at one API path.

        Args:
            path: The path after the API root.
            body: The JSON body.

        Returns:
            The decoded JSON response.

        Raises:
            ApiError: When the request does not succeed.
        """
        ...

    def patch(self, path: str, body: dict[str, object]) -> JsonValue:
        """Update something at one API path.

        Args:
            path: The path after the API root.
            body: The JSON body.

        Returns:
            The decoded JSON response.

        Raises:
            ApiError: When the request does not succeed.
        """
        ...


class Merger(Protocol):
    """Merges one pull request as a merge commit."""

    def merge(self, repository: str, number: int, head_sha: str) -> None:
        """Merge the pull request, only while its head is still the judged commit.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.
            head_sha: The head commit the gates were judged on.

        Raises:
            ApiError: When the merge does not succeed.
        """
        ...


class ApplyLookup(Protocol):
    """Finds whether a staging workspace's apply of one commit succeeded."""

    def staging_apply_problem(self, repository: str, workspace: str, sha: str) -> str | None:
        """Explain why the apply of a commit is not known good.

        Args:
            repository: The repository as owner/name.
            workspace: The staging workspace on the WebbPulse Terraform plane.
            sha: The staging commit.

        Returns:
            None when the apply succeeded or the commit needed none, otherwise the reason.

        Raises:
            ApiError: When the lookup fails.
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
        return self._send("GET", path, None)

    def post(self, path: str, body: dict[str, object]) -> JsonValue:
        """Create something at one API path.

        Args:
            path: The path after the API root.
            body: The JSON body.

        Returns:
            The decoded JSON response.

        Raises:
            ApiError: When the request does not succeed.
        """
        return self._send("POST", path, body)

    def patch(self, path: str, body: dict[str, object]) -> JsonValue:
        """Update something at one API path.

        Args:
            path: The path after the API root.
            body: The JSON body.

        Returns:
            The decoded JSON response.

        Raises:
            ApiError: When the request does not succeed.
        """
        return self._send("PATCH", path, body)

    def _send(self, method: str, path: str, body: dict[str, object] | None) -> JsonValue:
        """Send one request.

        Args:
            method: The HTTP method.
            path: The path after the API root, with its query string.
            body: The JSON body, or None.

        Returns:
            The decoded JSON body, or None for an empty one.

        Raises:
            ApiError: When the request does not succeed.
        """
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(  # noqa: S310
            f"{self._base_url}/{path}",
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "webbpulse-auto-release",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                raw = response.read()
        except urllib.error.HTTPError as error:
            remaining = error.headers.get("x-ratelimit-remaining")
            limited = error.code == HTTP_TOO_MANY_REQUESTS or (
                error.code == HTTP_FORBIDDEN and remaining == "0"
            )
            message = f"{method} {path} returned HTTP {error.code}"
            raise ApiError(message, status=error.code, rate_limited=limited) from error
        except urllib.error.URLError as error:
            message = f"{method} {path} failed: {error.reason}"
            raise ApiError(message, status=0, rate_limited=False) from error
        return cast("JsonValue", json.loads(raw)) if raw else None


class GhMerger:
    """Merges through the gh CLI, authenticated by GH_TOKEN in the environment."""

    def merge(self, repository: str, number: int, head_sha: str) -> None:
        """Merge as a merge commit, never a squash, never deleting the branch.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.
            head_sha: The head commit the gates were judged on; the merge is refused if
                the head has moved.

        Raises:
            ApiError: When gh exits non-zero.
        """
        command = [
            "gh",
            "pr",
            "merge",
            str(number),
            "--repo",
            repository,
            "--merge",
            "--match-head-commit",
            head_sha,
        ]
        result = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
        if result.returncode != 0:
            message = f"gh pr merge {number} failed: {result.stderr.strip()}"
            raise ApiError(message, status=0, rate_limited=False)


class PlaneCheckRuns:
    """Reads a staging apply from the check runs the WebbPulse Terraform plane publishes.

    The plane reports every push run as a `webbpulse-terraform/<workspace>` check run on
    the pushed commit and sums them in a `webbpulse-terraform` check run, the same signal
    e2e.yml waits on. It needs no plane credential, only read access to the repository.
    """

    def __init__(self, api: GitHub) -> None:
        """Keep the client.

        Args:
            api: The GitHub client.
        """
        self._api = api

    def staging_apply_problem(self, repository: str, workspace: str, sha: str) -> str | None:
        """Explain why the plane's apply of a commit is not known good.

        Args:
            repository: The repository as owner/name.
            workspace: The staging workspace on the plane.
            sha: The staging commit.

        Returns:
            None when the apply succeeded or the commit triggered none, otherwise the reason.
        """
        if newest_run(self._api, repository, sha, PLANE_CHECK, PLANE_APP) is None:
            return f"the plane has not reported on it yet (no `{PLANE_CHECK}` check run)"
        run = newest_run(self._api, repository, sha, f"{PLANE_CHECK}/{workspace}", PLANE_APP)
        if run is None:
            return None
        state = run_state(run)
        if state in {"success", "neutral"}:
            return None
        title = str(_nested(run, "output", "title") or "")
        suffix = f" ({title})" if title else ""
        return f"the `{workspace}` apply is {state}{suffix}"


class Target(TypedDict):
    """One product repository and how it is released.

    Attributes:
        repository: The repository as owner/name.
        team: The Standupless team key that owns it.
        tracking_issue: The standing release-tracking issue key, such as STUP-960.
        auto_merge: `off`, `dry-run` (judged and reported, never written) or `live`.
        staging_workspace: The plane workspace whose apply a good commit needs, if any.
        production_workspace: The plane workspace whose plan gates the merge, if any.
        plan_allowlist: Resource address patterns, in fnmatch syntax, that the
            production plan may destroy or replace without holding the merge.
    """

    repository: str
    team: str
    tracking_issue: str
    auto_merge: AutoMerge
    staging_workspace: str | None
    production_workspace: str | None
    plan_allowlist: tuple[str, ...]


class MatrixEntry(TypedDict):
    """One release for auto-release.yml to hand to release-branch.yml.

    Attributes:
        repository: The repository as owner/name.
        sha: The staging commit to release.
        title: The pull request title.
        supersede: Whether to replace an open release of an older commit.
        notes: Markdown appended to the pull request body.
    """

    repository: str
    sha: str
    title: str
    supersede: bool
    notes: str


class MergeEntry(TypedDict):
    """One opted-in repository for the merge matrix.

    Attributes:
        repository: The repository as owner/name.
        name: The repository name alone, for scoping the App token.
        mode: `live` only when both the run and the repository are live.
    """

    repository: str
    name: str
    mode: Mode


@dataclass(frozen=True)
class Settings:
    """How the planner judges a repository.

    Attributes:
        search_depth: How many newest staging commits to search for a good one.
    """

    search_depth: int


@dataclass(frozen=True)
class CommitVerdict:
    """Whether one staging commit is known good, and why not.

    Attributes:
        sha: The commit.
        subject: The first line of its message.
        reasons: Why it is not good; empty when it is.
        e2e_finished: When its newest `e2e (staging)` run finished in success or failure;
            None while that run is missing, running or ended any other way.
        e2e_passed: Whether that run concluded success.
    """

    sha: str
    subject: str
    reasons: tuple[str, ...]
    e2e_finished: datetime | None = None
    e2e_passed: bool = False

    @property
    def good(self) -> bool:
        """Whether every check and the apply passed.

        Returns:
            True when no reason holds it back.
        """
        return not self.reasons


@dataclass(frozen=True)
class Decision:
    """What the planner decided for one repository.

    Attributes:
        repository: The repository as owner/name.
        outcome: The decision.
        detail: A sentence explaining it.
        sha: The commit to release, when the release is due.
        title: The pull request title, when the release is due.
        supersede: Whether an open release of an older commit is replaced.
        notes: The Markdown the pull request body carries.
        left_behind: Unreleased commits newer than the promoted one, newest first.
    """

    repository: str
    outcome: Outcome
    detail: str
    sha: str | None = None
    title: str | None = None
    supersede: bool = False
    notes: str = ""
    left_behind: tuple[CommitVerdict, ...] = ()


@dataclass(frozen=True)
class Gate:
    """One merge gate's result.

    Attributes:
        name: The gate.
        passed: Whether it holds.
        detail: A sentence explaining it.
        waiting: Whether it fails only because something is still running.
        draft: Whether it fails only because the pull request is a draft.
    """

    name: str
    passed: bool
    detail: str
    waiting: bool = False
    draft: bool = False


@dataclass(frozen=True)
class MergeReport:
    """What the merger did for one repository.

    Attributes:
        repository: The repository as owner/name.
        outcome: What happened.
        detail: A sentence explaining it.
        number: The release pull request, when one was judged.
        gates: Every gate judged.
        merge_sha: The merge commit on main, when the release merged.
    """

    repository: str
    outcome: MergeOutcome
    detail: str
    number: int | None = None
    gates: tuple[Gate, ...] = field(default_factory=tuple)
    merge_sha: str | None = None

    @property
    def draft_hold(self) -> bool:
        """Whether the release is held only because someone left it a draft.

        Returns:
            True when it is held and no gate fails for any other reason.
        """
        return self.outcome == "held" and only_draft(self.gates)


@dataclass(frozen=True)
class GateVerdict:
    """Whether one run of the workflow does the night's work.

    Attributes:
        go: Whether the run goes on past the gate.
        role: Which pass the run is, or that it is skipped.
        detail: One sentence for the step summary.
        failed: True when the gate could not read the runs and skipped for that reason.
    """

    go: bool
    role: GateRole
    detail: str
    failed: bool = False


@dataclass(frozen=True)
class Exclusion:
    """A product repository kept out of auto-release on purpose.

    Attributes:
        repository: The repository as owner/name.
        reason: Why it is kept out, shown in the enrollment report.
    """

    repository: str
    reason: str


def _document(path: Path) -> dict[str, object]:
    """Read the config file as a JSON object.

    Args:
        path: The JSON config file.

    Returns:
        The decoded object.

    Raises:
        ConfigError: When the file cannot be read or is not an object.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        message = f"Cannot read {path}: {error}"
        raise ConfigError(message) from error
    if not isinstance(document, dict):
        message = f"{path} must hold a JSON object."
        raise ConfigError(message)
    return cast("dict[str, object]", document)


def _exclusions(document: object, path: Path) -> list[Exclusion]:
    """Validate the `excluded` list of a decoded config.

    Args:
        document: The decoded config.
        path: The config file, for error messages.

    Returns:
        The exclusions in file order; an absent list is empty.

    Raises:
        ConfigError: When an entry lacks a repository or a reason, or is listed twice.
    """
    entries = document.get("excluded", []) if isinstance(document, dict) else []
    if not isinstance(entries, list):
        message = f"{path}: excluded must be a list."
        raise ConfigError(message)
    exclusions: list[Exclusion] = []
    for entry in cast("list[object]", entries):
        fields = cast("dict[str, object]", entry) if isinstance(entry, dict) else {}
        repository, reason = fields.get("repository"), fields.get("reason")
        if not isinstance(repository, str) or not REPOSITORY_PATTERN.fullmatch(repository):
            message = f"{path}: every excluded entry needs an owner/name repository."
            raise ConfigError(message)
        if not isinstance(reason, str) or not reason.strip():
            message = f"{path}: excluded {repository} needs a reason."
            raise ConfigError(message)
        if any(exclusion.repository == repository for exclusion in exclusions):
            message = f"{path}: excluded lists {repository} twice."
            raise ConfigError(message)
        exclusions.append(Exclusion(repository, reason.strip()))
    return exclusions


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


def load_exclusions(path: Path) -> list[Exclusion]:
    """Read the `excluded` list of the config.

    Only the enroll stage reads it. An exclusion hides a repository from the report and
    changes nothing about how the other stages treat a configured one.

    Args:
        path: The JSON config file.

    Returns:
        The exclusions in file order; an absent list is empty.

    Raises:
        ConfigError: When the file cannot be read or an entry is malformed.
    """
    return _exclusions(_document(path), path)


def _workspace(fields: dict[str, object], key: str, repository: str, path: Path) -> str | None:
    """Validate an optional workspace field.

    Args:
        fields: The config entry.
        key: The field name.
        repository: The entry's repository, for error messages.
        path: The config file, for error messages.

    Returns:
        The workspace name, or None when absent.

    Raises:
        ConfigError: When the field is not a workspace name.
    """
    value = fields.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not WORKSPACE_PATTERN.fullmatch(value):
        message = f"{path}: {repository} {key} must be a workspace name, got {value!r}."
        raise ConfigError(message)
    return value


def _target(entry: object, path: Path) -> Target:
    """Validate one config entry.

    Args:
        entry: The decoded entry.
        path: The config file, for error messages.

    Returns:
        The entry as a Target.

    Raises:
        ConfigError: When a field is missing or malformed, or the entry sets frozen.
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
    if "frozen" in fields:
        message = f"{path}: {repository} sets frozen, which is no longer supported."
        raise ConfigError(message)
    return Target(
        repository=repository,
        team=team,
        tracking_issue=issue,
        auto_merge=_auto_merge(fields.get("auto_merge", False), repository, path),
        staging_workspace=_workspace(fields, "staging_workspace", repository, path),
        production_workspace=_workspace(fields, "production_workspace", repository, path),
        plan_allowlist=_plan_allowlist(fields.get("plan_allowlist", []), repository, path),
    )


def _plan_allowlist(value: object, repository: str, path: Path) -> tuple[str, ...]:
    """Validate the plan_allowlist field.

    Args:
        value: The decoded field; absent is an empty list.
        repository: The entry's repository, for error messages.
        path: The config file, for error messages.

    Returns:
        The resource address patterns.

    Raises:
        ConfigError: When the field is not a list of non-empty strings.
    """
    if isinstance(value, list):
        patterns = cast("list[object]", value)
        if all(isinstance(pattern, str) and pattern.strip() for pattern in patterns):
            return tuple(str(pattern) for pattern in patterns)
    message = f"{path}: {repository} plan_allowlist must be a list of address patterns."
    raise ConfigError(message)


def _auto_merge(value: object, repository: str, path: Path) -> AutoMerge:
    """Validate the auto_merge field.

    Args:
        value: The decoded field; absent is False.
        repository: The entry's repository, for error messages.
        path: The config file, for error messages.

    Returns:
        `live` for true, `off` for false, `dry-run` for "dry-run".

    Raises:
        ConfigError: When the field is anything else.
    """
    if value is True:
        return "live"
    if value is False:
        return "off"
    if value == "dry-run":
        return "dry-run"
    message = f'{path}: {repository} auto_merge must be true, false or "dry-run".'
    raise ConfigError(message)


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


def settings_from(search_depth: int) -> Settings:
    """Validate the search depth.

    Args:
        search_depth: How many newest staging commits to search, 1 to 100.

    Returns:
        The settings.

    Raises:
        ConfigError: When it is out of range.
    """
    if not 1 <= search_depth <= MAX_SEARCH_DEPTH:
        message = f"--search-depth must be 1 to {MAX_SEARCH_DEPTH}, got {search_depth}."
        raise ConfigError(message)
    return Settings(search_depth)


def resolve_mode(event: str, dry_run_input: str, *, has_client_id: bool) -> Mode:
    """Decide whether this run opens and merges pull requests or only lists them.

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


def _int(value: object) -> int:
    """Read an integer field, 0 when absent.

    Args:
        value: The field.

    Returns:
        The integer, or 0.
    """
    return value if isinstance(value, int) else 0


def _subject(commit: dict[str, object]) -> str:
    """Read the first line of a listed commit's message.

    Args:
        commit: A commit as the commits or compare API lists it.

    Returns:
        The subject, empty when absent.
    """
    message = _nested(commit, "commit", "message")
    return message.split("\n", 1)[0] if isinstance(message, str) else ""


def newest_run(
    api: GitHub, repository: str, sha: str, name: str, app: str
) -> dict[str, object] | None:
    """Return the newest check run of a name from one app on a commit.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        sha: The commit.
        name: The check run name.
        app: The slug of the app whose runs count.

    Returns:
        The newest run, or None when there is none.
    """
    encoded = urllib.parse.quote(name, safe="")
    body = _as_dict(
        api.get(
            f"repos/{repository}/commits/{sha}/check-runs"
            f"?check_name={encoded}&filter=all&per_page=100"
        ),
        "check-runs",
    )
    runs = [
        run
        for run in _as_list(body.get("check_runs", []), "check-runs")
        if _nested(run, "app", "slug") == app
    ]
    if not runs:
        return None
    return max(runs, key=lambda run: (str(run.get("started_at") or ""), _int(run.get("id"))))


def run_state(run: dict[str, object] | None) -> str:
    """Reduce a check run to one word.

    Args:
        run: The run, or None.

    Returns:
        The conclusion of a completed run, the status of a running one, or `missing`.
    """
    if run is None:
        return "missing"
    if run.get("status") == "completed":
        return str(run.get("conclusion") or "missing")
    return str(run.get("status") or "missing")


def check_state(api: GitHub, repository: str, sha: str, name: str = E2E_CHECK) -> str:
    """Return the state of the newest GitHub Actions check run of a name on a commit.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        sha: The commit.
        name: The check run name.

    Returns:
        The conclusion of a completed run, the status of a running one, or `missing`.
    """
    return run_state(newest_run(api, repository, sha, name, CHECK_APP))


def own_ci_hold(api: GitHub, repository: str, sha: str) -> str | None:
    """Return why a staging commit's own CI run holds it back, when it has one.

    The commit's `all-checks-passed` check appears only once the jobs it needs have
    finished, so a run that is queued, still running or failed before that job leaves no
    check. Only the newest push run counts, and a rerun keeps its run, so the latest
    attempt decides. A cancelled run judged nothing and does not hold the commit.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        sha: The staging commit.

    Returns:
        `pending` while the run is unfinished, its conclusion when it did not pass, or None
        when there is no run or it was cancelled, skipped or passed.
    """
    body = _as_dict(
        api.get(
            f"repos/{repository}/actions/runs"
            f"?head_sha={sha}&branch={STAGING_BRANCH}&event=push&per_page=100"
        ),
        "workflow runs",
    )
    runs = [
        run
        for run in _as_list(body.get("workflow_runs", []), "workflow runs")
        if run.get("path") == CI_WORKFLOW_PATH
    ]
    if not runs:
        return None
    newest = max(runs, key=lambda run: (str(run.get("created_at") or ""), _int(run.get("id"))))
    if newest.get("status") != "completed":
        return "pending"
    conclusion = str(newest.get("conclusion") or "missing")
    return None if conclusion in CI_RUNS_WITHOUT_A_HOLD else conclusion


def all_checks_state(api: GitHub, repository: str, sha: str) -> str:
    """Return the all-checks-passed state that vouches for a staging commit.

    A check on the commit itself wins. Without one, the commit's own staging CI run holds
    it back while that run is unfinished or when it did not pass. Otherwise CI ran only on
    pull requests or the staging run was cancelled, and the check on the head of the pull
    request that merged the commit into staging vouches for it, since the staging ruleset
    required it there.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        sha: The staging commit.

    Returns:
        The state, or `missing` when neither the commit nor its pull request has a run.
    """
    state = check_state(api, repository, sha, ALL_CHECKS)
    if state != "missing":
        return state
    hold = own_ci_hold(api, repository, sha)
    if hold is not None:
        return hold
    pulls = _as_list(api.get(f"repos/{repository}/commits/{sha}/pulls"), "commit pulls")
    for pull in pulls:
        head = _nested(pull, "head", "sha")
        if (
            _nested(pull, "base", "ref") == STAGING_BRANCH
            and pull.get("merge_commit_sha") == sha
            and isinstance(head, str)
        ):
            return check_state(api, repository, head, ALL_CHECKS)
    return "missing"


def terminal_finish(run: dict[str, object] | None) -> datetime | None:
    """Read when a check run reached a terminal success or failure.

    Args:
        run: The run, or None.

    Returns:
        The aware completion time of a run that concluded success or failure, or None for
        a missing, running, cancelled or skipped run, or one without a readable time.
    """
    if run is None or run.get("status") != "completed":
        return None
    if run.get("conclusion") not in TERMINAL_E2E:
        return None
    value = run.get("completed_at")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _superseded(verdict: CommitVerdict, horizon: CommitVerdict) -> bool:
    """Decide whether a newer commit's terminal e2e supersedes an older commit's.

    Args:
        verdict: The older commit.
        horizon: The newer commit whose run reached a terminal result first.

    Returns:
        True when the newer result exists and the older run did not finish before it.
    """
    if horizon.e2e_finished is None:
        return False
    return verdict.e2e_finished is None or verdict.e2e_finished >= horizon.e2e_finished


def judge_commit(
    api: GitHub, target: Target, sha: str, subject: str, applies: ApplyLookup
) -> CommitVerdict:
    """Decide whether one staging commit is known good.

    Args:
        api: The GitHub client.
        target: The repository.
        sha: The commit.
        subject: Its message's first line.
        applies: Where the staging apply is read.

    Returns:
        The verdict, with every reason it is not good.
    """
    repository = target["repository"]
    reasons: list[str] = []
    checks_passed = all_checks_state(api, repository, sha)
    if checks_passed != "success":
        reasons.append(f"`{ALL_CHECKS}` is {checks_passed}")
    run = newest_run(api, repository, sha, E2E_CHECK, CHECK_APP)
    e2e = run_state(run)
    finished = terminal_finish(run)
    if e2e != "success":
        reasons.append(f"`{E2E_CHECK}` is {e2e}")
    workspace = target["staging_workspace"]
    if workspace is not None:
        problem = applies.staging_apply_problem(repository, workspace, sha)
        if problem is not None:
            reasons.append(problem)
    return CommitVerdict(sha, subject, tuple(reasons), finished, e2e_passed=e2e == "success")


def _release_pulls(api: GitHub, repository: str) -> list[dict[str, object]]:
    """List the open release pull requests into main.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.

    Returns:
        The open pulls whose head is `staging` or a `release/*` branch of the repository.
    """
    pulls = _as_list(
        api.get(f"repos/{repository}/pulls?state=open&base={PRODUCTION_BRANCH}&per_page=100"),
        "pulls",
    )
    found: list[dict[str, object]] = []
    for pull in pulls:
        ref = _nested(pull, "head", "ref")
        same_repository = _nested(pull, "head", "repo", "full_name") == repository
        if (
            same_repository
            and isinstance(ref, str)
            and (ref.startswith("release/") or ref == STAGING_BRANCH)
        ):
            found.append(pull)
    return found


def released_today(
    api: GitHub, repository: str, pulls: list[dict[str, object]], now: datetime
) -> int | None:
    """Find a release pull request cut today, open or merged, so a rerun does not cut another.

    The gate lets two scheduled runs a day through, the second at least 90 minutes after the
    first, and a dispatch can run at any time. Release branches are named
    `release/<UTC date>-<short sha>`, so a branch dated today means an earlier run already
    released this repository today.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        pulls: The open release pull requests into main.
        now: The current time, aware.

    Returns:
        The number of today's release pull request, or None when there is none.
    """
    prefix = f"release/{now.astimezone(UTC).strftime('%Y-%m-%d')}-"
    for pull in pulls:
        if str(_nested(pull, "head", "ref")).startswith(prefix):
            return _int(pull.get("number"))
    closed = _as_list(
        api.get(
            f"repos/{repository}/pulls?state=closed&base={PRODUCTION_BRANCH}"
            "&sort=updated&direction=desc&per_page=30"
        ),
        "pulls",
    )
    for pull in closed:
        same_repository = _nested(pull, "head", "repo", "full_name") == repository
        merged = pull.get("merged_at") is not None
        if same_repository and merged and str(_nested(pull, "head", "ref")).startswith(prefix):
            return _int(pull.get("number"))
    return None


def release_in_flight(
    api: GitHub, repository: str, pull: dict[str, object], now: datetime
) -> bool:
    """Say whether an open release is still being checked, so nothing may replace it yet.

    Checks take a moment to appear on a new pull request, so one younger than
    `RELEASE_STARTING` counts as in flight whatever its head carries. After
    `RELEASE_IN_FLIGHT` a check that never finished no longer protects the release, or one
    stuck run would keep a fix from being released.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        pull: The open release pull request.
        now: The current time, aware.

    Returns:
        True while the release may still merge on its own.
    """
    created = pull.get("created_at")
    if not isinstance(created, str):
        return False
    age = now - datetime.fromisoformat(created)
    if age < RELEASE_STARTING:
        return True
    if age >= RELEASE_IN_FLIGHT:
        return False
    head = str(_nested(pull, "head", "sha"))
    page = 1
    while True:
        body = _as_dict(
            api.get(f"repos/{repository}/commits/{head}/check-runs?per_page=100&page={page}"),
            "check-runs",
        )
        runs = _as_list(body.get("check_runs", []), "check-runs")
        if any(run.get("status") != "completed" for run in runs):
            return True
        if len(runs) < CHECK_RUNS_PAGE:
            return False
        page += 1


def rejected_releases(api: GitHub, repository: str) -> dict[str, int]:
    """Find the release commits whose release pull request was closed without merging.

    Closing a release pull request rejects the commit it pins, so no later pass or night
    cuts that commit again. A release superseded by a newer one is closed the same way;
    rejecting it is harmless, since only commits newer than it are released after it.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.

    Returns:
        Each rejected commit mapped to the number of the pull request that pinned it.
    """
    closed = _as_list(
        api.get(
            f"repos/{repository}/pulls?state=closed&base={PRODUCTION_BRANCH}"
            "&sort=updated&direction=desc&per_page=30"
        ),
        "pulls",
    )
    rejected: dict[str, int] = {}
    for pull in closed:
        ref = _nested(pull, "head", "ref")
        head = _nested(pull, "head", "sha")
        if (
            _nested(pull, "head", "repo", "full_name") == repository
            and isinstance(ref, str)
            and ref.startswith("release/")
            and isinstance(head, str)
            and pull.get("merged_at") is None
        ):
            rejected.setdefault(head, _int(pull.get("number")))
    return rejected


def _message(commit: dict[str, object]) -> str:
    """Read a listed commit's whole message.

    Args:
        commit: A commit as the commits or compare API lists it.

    Returns:
        The message, empty when absent.
    """
    message = _nested(commit, "commit", "message")
    return message if isinstance(message, str) else ""


def _reverts(revert: dict[str, object], older: dict[str, object]) -> bool:
    """Decide whether one commit's message says it reverts another.

    Args:
        revert: The newer commit.
        older: The older commit it may revert.

    Returns:
        True when the message names the older commit's sha, its pull request, or quotes
        its subject in GitHub's `Revert "<subject>"` title.
    """
    message = _message(revert)
    sha = str(older.get("sha")).lower()
    if any(sha.startswith(found.lower()) for found in REVERT_SHA_PATTERN.findall(message)):
        return True
    pulled = PULL_PATTERN.search(_subject(older))
    if pulled and pulled.group(1) in REVERT_PULL_PATTERN.findall(message):
        return True
    quoted = REVERT_SUBJECT_PATTERN.match(_subject(revert))
    return quoted is not None and quoted.group(1) == _subject(older)


def revert_skips(commits: list[dict[str, object]]) -> dict[str, str]:
    """Find the commits that carry a change a newer listed commit reverts.

    Every commit from the reverted one up to, but not including, its revert carries the
    change without the revert, so none of them may be released. The revert and the
    commits newer than it are unaffected, and so is a reverted commit that is not listed.

    Args:
        commits: Staging commits, newest first.

    Returns:
        Each commit to leave behind mapped to the reason.
    """
    skips: dict[str, str] = {}
    for index, revert in enumerate(commits):
        for offset, older in enumerate(commits[index + 1 :], start=index + 1):
            if not _reverts(revert, older):
                continue
            reason = (
                f"it carries `{str(older.get('sha'))[:7]}`, which newer "
                f"`{str(revert.get('sha'))[:7]}` reverts"
            )
            for between in commits[index + 1 : offset + 1]:
                skips.setdefault(str(between.get("sha")), reason)
    return skips


def pull_numbers(subjects: list[str]) -> list[int]:
    """Read the squash-merged pull request numbers from commit subjects.

    Args:
        subjects: Commit subjects such as `STUP-1: Do a thing (#12)`.

    Returns:
        The numbers in order, without repeats.
    """
    numbers: list[int] = []
    for subject in subjects:
        match = PULL_PATTERN.search(subject)
        if match and int(match.group(1)) not in numbers:
            numbers.append(int(match.group(1)))
    return numbers


def ticket_keys(subjects: list[str]) -> list[str]:
    """Read the ticket keys from commit subjects.

    Args:
        subjects: Commit subjects.

    Returns:
        The keys in order, without repeats.
    """
    keys: list[str] = []
    for subject in subjects:
        keys.extend(key for key in TICKET_PATTERN.findall(subject) if key not in keys)
    return keys


def release_notes(
    target: Target, chosen: CommitVerdict, included: list[str], left_behind: list[CommitVerdict]
) -> str:
    """Render the pull request body section a promotion adds.

    Args:
        target: The repository.
        chosen: The promoted commit.
        included: The subjects of the commits the release carries, newest first.
        left_behind: The unreleased commits newer than it, newest first.

    Returns:
        The Markdown.
    """
    workspace = target["staging_workspace"]
    applied = f", and its `{workspace}` apply succeeded" if workspace else ""
    lines = [
        "## Promotion",
        "",
        (
            f"Promotes `{chosen.sha}`, the last known good `{STAGING_BRANCH}` commit: "
            f"`{ALL_CHECKS}` and `{E2E_CHECK}` passed on it{applied}."
        ),
        "",
        f"## Included pull requests ({len(pull_numbers(included))})",
        "",
    ]
    lines.extend(
        f"- #{number}" + (f" {subject}" if (subject := _subject_of(number, included)) else "")
        for number in pull_numbers(included)
    )
    keys = ticket_keys(included)
    lines.extend(["", "## Tickets", "", ", ".join(keys) if keys else "None named.", ""])
    lines.append(f"## Left behind ({len(left_behind)})")
    lines.append("")
    if left_behind:
        lines.extend(
            f"- `{verdict.sha[:7]}` {verdict.subject}: {'; '.join(verdict.reasons)}."
            for verdict in left_behind
        )
    else:
        lines.append(f"Nothing: this is the `{STAGING_BRANCH}` head.")
    return "\n".join(lines) + "\n"


def _subject_of(number: int, subjects: list[str]) -> str:
    """Find the subject that names a pull request.

    Args:
        number: The pull request number.
        subjects: Commit subjects.

    Returns:
        The subject without its `(#N)` suffix, or empty.
    """
    for subject in subjects:
        match = PULL_PATTERN.search(subject)
        if match and int(match.group(1)) == number:
            return subject[: match.start()].rstrip()
    return ""


def find_known_good(
    api: GitHub,
    target: Target,
    candidates: list[dict[str, object]],
    applies: ApplyLookup,
    rejected: dict[str, int],
) -> tuple[CommitVerdict | None, list[CommitVerdict]]:
    """Walk the unreleased staging commits newest first to the newest known good one.

    A commit is held back when it carries a change a newer candidate reverts, when its
    release pull request was closed without merging, or when its green e2e finished after
    a newer commit's e2e reached success or failure.

    Args:
        api: The GitHub client.
        target: The repository.
        candidates: The unreleased staging commits, newest first.
        applies: Where the staging apply is read.
        rejected: Release commits mapped to the pull request closed without merging.

    Returns:
        The newest known good commit, or None, and the commits newer than it, newest first.
    """
    reverted = revert_skips(candidates)
    left_behind: list[CommitVerdict] = []
    horizon: CommitVerdict | None = None
    for candidate in candidates:
        sha = str(candidate.get("sha"))
        verdict = judge_commit(api, target, sha, _subject(candidate), applies)
        held = [reverted[sha]] if sha in reverted else []
        if verdict.e2e_passed and horizon is not None and _superseded(verdict, horizon):
            held.append(
                f"`{E2E_CHECK}` finished after newer `{horizon.sha[:7]}`'s terminal result, "
                "which supersedes it"
            )
        if sha in rejected:
            held.append(f"its release pull request #{rejected[sha]} was closed without merging")
        if held:
            verdict = replace(verdict, reasons=verdict.reasons + tuple(held))
        if verdict.good:
            return verdict, left_behind
        left_behind.append(verdict)
        finished = verdict.e2e_finished
        if finished is not None and (
            horizon is None or horizon.e2e_finished is None or finished < horizon.e2e_finished
        ):
            horizon = verdict
    return None, left_behind


def plan_repository(
    api: GitHub,
    target: Target,
    now: datetime,
    settings: Settings,
    applies: ApplyLookup | None = None,
    *,
    once_a_day: bool = True,
) -> Decision:
    """Decide whether one repository gets a release pull request, and at which commit.

    Args:
        api: The GitHub client.
        target: The repository and its tracking issue.
        now: The current time, aware.
        settings: The search depth.
        applies: Where staging applies are read; None reads the plane's check runs.
        once_a_day: Leave a repository alone once a release was cut for it today, as the
            nightly passes do; promote-on-green passes False to release again.

    Returns:
        The decision.
    """
    applies = applies or PlaneCheckRuns(api)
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
    known = {str(commit.get("sha")) for commit in unreleased}
    complete = len(known) >= ahead
    pulls = _release_pulls(api, repository)
    if any(_nested(pull, "head", "ref") == STAGING_BRANCH for pull in pulls):
        number = next(
            pull.get("number") for pull in pulls if _nested(pull, "head", "ref") == STAGING_BRANCH
        )
        return Decision(
            repository,
            "release-open",
            f"A {STAGING_BRANCH} pull request into {PRODUCTION_BRANCH} (#{number}) is open.",
        )
    today = released_today(api, repository, pulls, now) if once_a_day else None
    if today is not None:
        return Decision(
            repository,
            "release-open",
            f"Release #{today} was already cut today; a second run leaves it alone.",
        )

    listed = _as_list(
        api.get(
            f"repos/{repository}/commits?sha={STAGING_BRANCH}&per_page={settings.search_depth}"
        ),
        "commits",
    )
    candidates = [
        candidate for candidate in listed if not complete or str(candidate.get("sha")) in known
    ]
    chosen, left_behind = find_known_good(
        api, target, candidates, applies, rejected_releases(api, repository)
    )
    if chosen is None:
        return Decision(
            repository,
            "no-green-commit",
            f"{ahead} unreleased commits; none of the newest {len(candidates)} is known good.",
            left_behind=tuple(left_behind),
        )

    position = len(left_behind)
    older = {str(candidate.get("sha")) for candidate in candidates[position + 1 :]}
    supersede = False
    for pull in pulls:
        head = _nested(pull, "head", "sha")
        if head == chosen.sha or head not in older:
            return Decision(
                repository,
                "release-open",
                f"Release pull request #{pull.get('number')} already pins "
                f"{str(head)[:7]}; {chosen.sha[:7]} is the last known good commit.",
                left_behind=tuple(left_behind),
            )
        if release_in_flight(api, repository, pull, now):
            return Decision(
                repository,
                "release-open",
                f"Release pull request #{pull.get('number')} at {str(head)[:7]} is still being "
                f"checked, so {chosen.sha[:7]} waits for it.",
                left_behind=tuple(left_behind),
            )
        supersede = True

    included = [_subject(candidate) for candidate in candidates[position:]]
    title = f"{target['tracking_issue']}: Release {now.strftime('%Y-%m-%d')}"
    verb = "Supersedes the open release with" if supersede else "Promotes"
    return Decision(
        repository,
        "due",
        f"{verb} {chosen.sha[:7]}: {len(included)} commits, {len(left_behind)} left behind.",
        sha=chosen.sha,
        title=title,
        supersede=supersede,
        notes=release_notes(target, chosen, included, left_behind),
        left_behind=tuple(left_behind),
    )


def plan(
    api: GitHub,
    targets: list[Target],
    now: datetime,
    settings: Settings,
    applies: ApplyLookup | None = None,
) -> list[Decision]:
    """Decide every repository, stopping all queries once the rate limit is hit.

    Args:
        api: The GitHub client.
        targets: The repositories to judge.
        now: The current time, aware.
        settings: The search depth.
        applies: Where staging applies are read; None reads the plane's check runs.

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
            decisions.append(plan_repository(api, target, now, settings, applies))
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
        MatrixEntry(
            repository=decision.repository,
            sha=decision.sha,
            title=decision.title,
            supersede=decision.supersede,
            notes=decision.notes,
        )
        for decision in decisions
        if decision.outcome == "due" and decision.sha and decision.title
    ]


def merge_mode(run_mode: Mode, auto_merge: AutoMerge) -> Mode:
    """Combine the run's mode with a repository's opt-in.

    Args:
        run_mode: The run's mode.
        auto_merge: The repository's auto_merge setting.

    Returns:
        `live` only when both are live; otherwise `dry-run`.
    """
    return "live" if run_mode == "live" and auto_merge == "live" else "dry-run"


def merge_matrix(targets: list[Target], run_mode: Mode) -> list[MergeEntry]:
    """List the opted-in repositories for the merge stage.

    Args:
        targets: The selected repositories.
        run_mode: The run's mode.

    Returns:
        One entry per repository whose config sets auto_merge to true or "dry-run".
    """
    return [
        MergeEntry(
            repository=target["repository"],
            name=target["repository"].split("/", 1)[1],
            mode=merge_mode(run_mode, target["auto_merge"]),
        )
        for target in targets
        if target["auto_merge"] != "off"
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
        detail = decision.detail
        if decision.left_behind:
            behind = "; ".join(
                f"`{verdict.sha[:7]}` {', '.join(verdict.reasons)}"
                for verdict in decision.left_behind
            )
            detail = f"{detail} Left behind: {behind}."
        detail = detail.replace("|", "\\|")
        lines.append(f"| {decision.repository} | {decision.outcome} | {release} | {detail} |")
    return "\n".join(lines) + "\n"


def checks_gate(api: GitHub, target: Target, head_sha: str) -> Gate:
    """Require the release checks green on the pull request head.

    A product with no staging workspace, such as Omnissiah, has no staging deploy to
    test end to end, so it gates on `all-checks-passed` alone.

    Args:
        api: The GitHub client.
        target: The repository.
        head_sha: The pull request head.

    Returns:
        The gate.
    """
    repository = target["repository"]
    states = {ALL_CHECKS: all_checks_state(api, repository, head_sha)}
    if target["staging_workspace"] is not None:
        states[E2E_CHECK] = check_state(api, repository, head_sha, E2E_CHECK)
    failing = {name: state for name, state in states.items() if state != "success"}
    if failing:
        named = "; ".join(f"`{name}` is {state}" for name, state in failing.items())
        return Gate(
            "checks",
            passed=False,
            detail=f"{named} on the head.",
            waiting=set(failing.values()) <= RUNNING_STATES,
        )
    names = " and ".join(f"`{name}`" for name in states)
    return Gate("checks", passed=True, detail=f"{names} passed.")


RUNNING_STATES = frozenset({"queued", "in_progress", "pending", "requested", "waiting"})
MERGE_STATE_HOLDS = {
    "blocked": "GitHub reports it BLOCKED: a ruleset requirement is not met.",
    "dirty": "It conflicts with main.",
    "unknown": "GitHub has not computed its merge state yet.",
    "unstable": "A check on the head is failing or pending (UNSTABLE).",
    "behind": "Its head is behind main (BEHIND).",
    "draft": "It is a draft.",
    "has_hooks": "GitHub reports HAS_HOOKS, not CLEAN.",
}


DRAFT_MERGE_STATES = frozenset({"clean", "draft", "blocked", "unknown"})


def only_draft(gates: Iterable[Gate]) -> bool:
    """Say whether being a draft is the only thing holding a release.

    Args:
        gates: Every gate judged.

    Returns:
        True when at least one gate fails and every failing gate fails for the draft alone.
    """
    failing = [gate for gate in gates if not gate.passed]
    return bool(failing) and all(gate.draft for gate in failing)


def merge_state_gate(pull: dict[str, object]) -> Gate:
    """Require a pull request that is not a draft and whose merge state is CLEAN.

    The draft flag is read first, because GitHub reports some drafts as CLEAN and others as
    BLOCKED. A draft that also conflicts, is behind or has a failing check names both.

    Args:
        pull: The pull request as the single pull request API returns it.

    Returns:
        The gate.
    """
    state = str(pull.get("mergeable_state") or "unknown")
    if pull.get("draft") is True or state == "draft":
        detail = MERGE_STATE_HOLDS["draft"]
        alone = state in DRAFT_MERGE_STATES
        if not alone:
            other = MERGE_STATE_HOLDS.get(state, f"The merge state is {state.upper()}, not CLEAN.")
            detail = f"{detail} {other}"
        return Gate("merge-state", passed=False, detail=detail, draft=alone)
    if state == "clean":
        return Gate("merge-state", passed=True, detail="The merge state is CLEAN.")
    detail = MERGE_STATE_HOLDS.get(state, f"The merge state is {state.upper()}, not CLEAN.")
    return Gate("merge-state", passed=False, detail=detail)


def known_good_gate(
    api: GitHub, target: Target, head_sha: str, applies: ApplyLookup
) -> Gate:
    """Require the release head to still be a last known good staging commit.

    The planner only cuts a release at a last known good commit, but a release pull
    request can also be opened by hand. This re-checks the parts the checks gate does
    not: the head is on staging, and the plane's apply of the staging workspace on it did
    not fail.

    Args:
        api: The GitHub client.
        target: The repository.
        head_sha: The release head.
        applies: Where the staging apply is read.

    Returns:
        The gate.
    """
    repository = target["repository"]
    relation = _as_dict(
        api.get(f"repos/{repository}/compare/{STAGING_BRANCH}...{head_sha}"), "compare"
    ).get("status")
    if relation not in {"behind", "identical"}:
        return Gate(
            "known-good",
            passed=False,
            detail=f"The head is not on {STAGING_BRANCH} (compare status {relation!r}).",
        )
    workspace = target["staging_workspace"]
    if workspace is not None:
        problem = applies.staging_apply_problem(repository, workspace, head_sha)
        if problem is not None:
            return Gate("known-good", passed=False, detail=f"The head is not good: {problem}.")
    return Gate(
        "known-good", passed=True, detail=f"The head is a known good {STAGING_BRANCH} commit."
    )


def freeze_state(api: GitHub, repository: str, sha: str) -> tuple[str, str] | None:
    """Read the newest release-freeze commit status on a commit.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        sha: The commit.

    Returns:
        The status state and description, or None when the commit has none.
    """
    combined = _as_dict(api.get(f"repos/{repository}/commits/{sha}/status"), "status")
    for status in _as_list(combined.get("statuses", []), "statuses"):
        if status.get("context") == FREEZE_CONTEXT:
            return str(status.get("state")), str(status.get("description") or "")
    return None


def release_freeze_gate(api: GitHub, repository: str, shas: dict[str, str]) -> Gate:
    """Honour a release freeze someone set on the staging head or the release head.

    A `release-freeze` status in `failure` or `error` freezes releases. The merger only
    ever sets `pending` and `success`, so a `pending` left by a run that died is not a
    freeze; this run takes it over.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        shas: Label mapped to commit, such as `staging head` to its sha.

    Returns:
        The gate.
    """
    for label, sha in shas.items():
        found = freeze_state(api, repository, sha)
        if found is not None and found[0] in FROZEN_STATES:
            reason = f": {found[1]}" if found[1] else ""
            return Gate(
                "release-freeze",
                passed=False,
                detail=f"`{FREEZE_CONTEXT}` is {found[0]} on the {label}{reason}.",
            )
    return Gate("release-freeze", passed=True, detail="No release freeze is set.")



def _pages(api: GitHub, path: str, key: str | None, what: str) -> list[dict[str, object]]:
    """Read every page of one list, 100 items a page, until a short page.

    Args:
        api: The GitHub client.
        path: The path, with a query string to which `per_page` and `page` are appended.
        key: The body key that holds the list, or None when the body is the list.
        what: The list, for error messages.

    Returns:
        The items of every page, in order.

    Raises:
        ApiError: When a read fails or a page is not the expected shape.
    """
    joiner = "&" if "?" in path else "?"
    items: list[dict[str, object]] = []
    page = 1
    while True:
        body = api.get(f"{path}{joiner}per_page={REVIEW_PAGE_SIZE}&page={page}")
        listed = _as_list(_as_dict(body, what).get(key, []) if key else body, what)
        items.extend(listed)
        if len(listed) < REVIEW_PAGE_SIZE:
            return items
        page += 1


def _touched_workflows(files: Iterable[dict[str, object]]) -> list[str]:
    """List the workflow files a change touches, under either name of a rename.

    Args:
        files: The changed files.

    Returns:
        Every path under `.github/workflows/`, sorted and without repeats.
    """
    return sorted(
        {
            str(entry.get(key))
            for entry in files
            for key in ("filename", "previous_filename")
            if str(entry.get(key) or "").startswith(WORKFLOWS_PREFIX)
        }
    )


def commit_workflow_files(api: GitHub, repository: str, commit: dict[str, object]) -> list[str]:
    """List the workflow files one commit changes against its first parent.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        commit: The commit, as the compare API lists it.

    Returns:
        The workflow files it touches.

    Raises:
        ApiError: When a read fails, or the file list is too long to read in full.
    """
    sha = str(commit.get("sha") or "")
    parents = _as_list(commit.get("parents", []), "commit parents")
    if len(parents) > 1:
        first = str(parents[0].get("sha") or "")
        compare = _as_dict(api.get(f"repos/{repository}/compare/{first}...{sha}"), "compare")
        files = _as_list(compare.get("files", []), "compare files")
        if len(files) >= COMPARE_FILE_LIMIT:
            message = (
                f"merge commit {sha[:7]} changes {COMPARE_FILE_LIMIT} or more files against "
                "its first parent, too many to read in full"
            )
            raise ApiError(message, status=0, rate_limited=False)
        return _touched_workflows(files)
    files = _pages(api, f"repos/{repository}/commits/{sha}", "files", "commit files")
    if len(files) >= COMMIT_FILE_LIMIT:
        message = f"commit {sha[:7]} changes {COMMIT_FILE_LIMIT} or more files, too many to read in full"
        raise ApiError(message, status=0, rate_limited=False)
    return _touched_workflows(files)


def merging_pull(api: GitHub, repository: str, sha: str) -> dict[str, object] | None:
    """Find the pull request into staging that merged as one commit.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        sha: The commit on staging.

    Returns:
        The merged pull request into staging whose `merge_commit_sha` is `sha`, or None
        when there is none. An open or unrelated pull request that only contains the
        commit never counts.

    Raises:
        ApiError: When a read fails.
    """
    pulls = _pages(api, f"repos/{repository}/commits/{sha}/pulls", None, "pulls")
    for pull in pulls:
        base = pull.get("base")
        if (
            pull.get("merged_at")
            and isinstance(base, dict)
            and base.get("ref") == STAGING_BRANCH
            and pull.get("merge_commit_sha") == sha
        ):
            return pull
    return None


def reviewer_approved(reviews: Iterable[dict[str, object]], head_sha: str) -> bool:
    """Tell whether the Reviewer App's standing verdict approves one head.

    Args:
        reviews: Every review of the pull request.
        head_sha: The head the pull request merged at.

    Returns:
        True only when the Reviewer App's newest APPROVED, CHANGES_REQUESTED or dismissed
        review is an approval of `head_sha`. Another account's approval, an approval of an
        earlier head, or an approval later dismissed or followed by a request for changes
        does not count.
    """
    standing = [
        review
        for review in reviews
        if isinstance(user := review.get("user"), dict)
        and user.get("type") == "Bot"
        and user.get("login") == REVIEWER_APP_LOGIN
        and review.get("state") in REVIEWER_VERDICTS
    ]
    if not standing:
        return False
    newest = max(standing, key=lambda review: int(str(review.get("id") or 0)))
    return newest.get("state") == "APPROVED" and newest.get("commit_id") == head_sha


def release_commits(api: GitHub, repository: str, head_sha: str) -> list[dict[str, object]]:
    """List every commit a release would bring to production, reading each compare page.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        head_sha: The release head.

    Returns:
        The commits in `main...<head>`, oldest first.

    Raises:
        ApiError: When a read fails, or the pages do not add up to the compare's total.
    """
    path = f"repos/{repository}/compare/{PRODUCTION_BRANCH}...{head_sha}"
    commits: list[dict[str, object]] = []
    page = 1
    while True:
        body = _as_dict(api.get(f"{path}?per_page={REVIEW_PAGE_SIZE}&page={page}"), "compare")
        total = body.get("total_commits")
        listed = _as_list(body.get("commits", []), "compare commits")
        commits.extend(listed)
        if not isinstance(total, int):
            message = "the compare did not report its total commits"
            raise ApiError(message, status=0, rate_limited=False)
        if len(commits) >= total or not listed:
            break
        page += 1
    if len(commits) != total:
        message = f"the compare listed {len(commits)} of {total} commits"
        raise ApiError(message, status=0, rate_limited=False)
    return commits


def workflow_changes_gate(api: GitHub, repository: str, head_sha: str) -> Gate:
    """Release a workflow change only when the Reviewer App approved the pull request that merged it.

    The gate reads every commit in `main...<head>`, and for each one the files it changes
    against its first parent. A commit that touches `.github/workflows/` must be the merge
    commit of a pull request into staging that the Reviewer App (App 6281094) approved at
    the exact head it merged. Anything else holds the release: a workflow commit with no
    such pull request, an approval missing, stale, dismissed or superseded, or any read that
    fails or cannot be completed. The deciding code runs from WebbPulse/.github, so no
    product pull request can change it.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        head_sha: The release head.

    Returns:
        The gate: passed when no commit touches a workflow or every one that does is
        approved, failed naming each unapproved pull request or commit otherwise.
    """
    name = "workflow-changes"
    try:
        compare = release_commits(api, repository, head_sha)
        blocked: list[str] = []
        approved: list[str] = []
        for commit in compare:
            sha = str(commit.get("sha") or "")
            touched = commit_workflow_files(api, repository, commit)
            if not touched:
                continue
            files = ", ".join(touched)
            pull = merging_pull(api, repository, sha)
            if pull is None:
                blocked.append(f"{sha[:7]} changes {files} but no merged pull request into staging made it")
                continue
            number = pull.get("number")
            head = pull.get("head")
            merged_head = str(head.get("sha") or "") if isinstance(head, dict) else ""
            reviews = _pages(api, f"repos/{repository}/pulls/{number}/reviews", None, "reviews")
            if merged_head and reviewer_approved(reviews, merged_head):
                approved.append(f"#{number}")
                continue
            blocked.append(
                f"#{number} ({sha[:7]}) changes {files} without a {REVIEWER_APP_LOGIN} approval "
                f"of its merged head {merged_head[:7]}"
            )
    except ApiError as error:
        return Gate(name, passed=False, detail=f"The workflow approvals could not be read: {error}.")
    if blocked:
        return Gate(name, passed=False, detail="Held: " + "; ".join(blocked) + ".")
    if approved:
        return Gate(
            name,
            passed=True,
            detail=f"Every workflow change is approved by {REVIEWER_APP_LOGIN}: {', '.join(approved)}.",
        )
    return Gate(name, passed=True, detail="It changes no workflow.")



def production_plan_gate(
    api: GitHub, target: Target, head_sha: str
) -> Gate:
    """Require the PLAT-365 production plan to pass and remove nothing that may hold data.

    The plane's `webbpulse-terraform` check on the head must have passed. The production
    workspace must have planned on the head, unless that check says no workspace runs on
    it; a plan that never posted holds the release. The plan must not have errored, and
    every resource it destroys or replaces must be of a type in `REPLACEABLE_TYPES`, be a
    plain delete of a type in `DELETABLE_TYPES`, or match the repository's
    `plan_allowlist`.

    Args:
        api: The GitHub client.
        target: The repository.
        head_sha: The release head.

    Returns:
        The gate.
    """
    name = "production-plan"
    repository = target["repository"]
    workspace = target["production_workspace"]
    aggregate_run = newest_run(api, repository, head_sha, PLANE_CHECK, PLANE_APP)
    aggregate = run_state(aggregate_run)
    if aggregate != "success":
        return Gate(
            name,
            passed=False,
            detail=f"`{PLANE_CHECK}` is {aggregate} on the head (PLAT-365).",
        )
    if workspace is None:
        return Gate(name, passed=True, detail=f"`{PLANE_CHECK}` passed; no production workspace.")
    run = newest_run(api, repository, head_sha, f"{PLANE_CHECK}/{workspace}", PLANE_APP)
    if run is None:
        title = str(_nested(aggregate_run, "output", "title") or "")
        if title == PLANE_NOTHING_TO_RUN:
            return Gate(
                name,
                passed=True,
                detail=f"`{PLANE_CHECK}` says no workspace runs on the head; nothing to plan.",
            )
        return Gate(
            name,
            passed=False,
            detail=(
                f"The `{workspace}` production plan is missing: `{PLANE_CHECK}` reports "
                f"{title or 'no title'!r} but no `{PLANE_CHECK}/{workspace}` check ran on the head."
            ),
        )
    state = run_state(run)
    if state != "success":
        return Gate(name, passed=False, detail=f"The `{workspace}` plan is {state}.")
    reading = read_plan(
        str(_nested(run, "output", "summary") or ""), str(_nested(run, "output", "text") or "")
    )
    return plan_reading_gate(reading, workspace, target["plan_allowlist"])


@dataclass(frozen=True)
class PlanReading:
    """What a production plan check run says it removes.

    Attributes:
        destroys: The plan's destroy count, which includes replacements; None when the
            summary states neither a count nor "no changes".
        addresses: The resource addresses the run's text names as destroyed or replaced.
        summary: The summary the reading came from, for hold messages.
        deleted: The addresses the text only ever names as destroyed, never as replaced.
    """

    destroys: int | None
    addresses: tuple[str, ...]
    summary: str
    deleted: frozenset[str] = frozenset()


def read_plan(summary: str, text: str) -> PlanReading:
    """Read a plan check run's destroy count and the addresses it removes.

    Args:
        summary: The check run's output summary, such as
            `Terraform plan: 1 to add, 0 to change, 0 to destroy.`
        text: The check run's output text. The WebbPulse Terraform plane lists each
            replaced resource as a ``- `-/+ <address>` `` item and each destroyed one as
            ``- `- <address>` ``; Terraform's own `# <address> will be destroyed` and
            `# <address> must be replaced` lines are read too.

    Returns:
        The reading.
    """
    match = DESTROY_PATTERN.search(summary)
    if match is not None:
        destroys: int | None = int(match.group(1))
    elif NO_CHANGES_PATTERN.search(summary):
        destroys = 0
    else:
        destroys = None
    named = [
        (removal.group("address"), removal.group("action") in DELETE_ACTIONS)
        for pattern in (RESOURCE_REMOVAL_PATTERN, PLANE_REMOVAL_PATTERN)
        for removal in pattern.finditer(text)
    ]
    addresses = tuple(dict.fromkeys(address for address, _ in named))
    replaced = {address for address, deleted in named if not deleted}
    return PlanReading(destroys, addresses, summary, frozenset(addresses) - replaced)


def removable(address: str, *, deleted: bool) -> bool:
    """Say whether a resource may be removed without anyone looking first.

    `REPLACEABLE_TYPES` lists configuration Terraform puts back exactly as it was, so
    destroying or replacing it is safe. `DELETABLE_TYPES` may be deleted but not replaced:
    a new role has a new principal id, a replaced DNS record leaves a gap, and a replaced
    key alias has a new name. Any other type, or an address whose type cannot be read,
    is not removable, so a type nobody has classified holds the release.

    Args:
        address: The resource's full address, module path and instance key included.
        deleted: Whether the plan deletes the resource without replacing it.

    Returns:
        True when the resource may go.
    """
    match = ADDRESS_TYPE_PATTERN.fullmatch(address)
    if match is None:
        return False
    kind = match.group("type")
    return kind in REPLACEABLE_TYPES or (deleted and kind in DELETABLE_TYPES)


def plan_reading_gate(reading: PlanReading, workspace: str, allowlist: tuple[str, ...]) -> Gate:
    """Judge what a read plan removes by resource type and the repository's allowlist.

    A destroy passes only when the run names every removed address and each one is
    `removable` or matches an allowlist pattern; a count the text does not account for
    is held, so nothing is merged on a plan that was not read in full.

    Args:
        reading: The plan reading.
        workspace: The production workspace, for messages.
        allowlist: The repository's plan_allowlist patterns.

    Returns:
        The gate.
    """
    name = "production-plan"
    if reading.destroys is None:
        return Gate(
            name,
            passed=False,
            detail=f"The `{workspace}` plan summary names no destroy count: "
            f"{reading.summary[:120]!r}.",
        )
    if reading.destroys == 0:
        return Gate(name, passed=True, detail=f"The `{workspace}` plan destroys nothing.")
    if len(reading.addresses) != reading.destroys:
        return Gate(
            name,
            passed=False,
            detail=f"The `{workspace}` plan destroys or replaces {reading.destroys}, but its "
            f"check run names {len(reading.addresses)} addresses, so the allowlist cannot "
            "be applied.",
        )
    outside = [
        address
        for address in reading.addresses
        if not removable(address, deleted=address in reading.deleted)
        and not any(fnmatch.fnmatchcase(address, pattern) for pattern in allowlist)
    ]
    if outside:
        return Gate(
            name,
            passed=False,
            detail=f"The `{workspace}` plan destroys or replaces {', '.join(outside)}, "
            "which may hold data or not come back the same, outside the plan_allowlist.",
        )
    return Gate(
        name,
        passed=True,
        detail=f"The `{workspace}` plan removes only replaceable, deletable or allowlisted "
        f"{', '.join(reading.addresses)}.",
    )


def set_freeze(
    api: GitHubWriter, repository: str, sha: str, state: StatusState, description: str
) -> None:
    """Set the release-freeze commit status on a staging commit.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        sha: The staging head.
        state: The status state.
        description: The status description, at most 140 characters.
    """
    body: dict[str, object] = {
        "state": state,
        "context": FREEZE_CONTEXT,
        "description": description[:140],
    }
    run_url = _run_url()
    if run_url:
        body["target_url"] = run_url
    api.post(f"repos/{repository}/statuses/{sha}", body)


def lift_freeze(api: GitHubWriter, repository: str, sha: str) -> None:
    """Lift this run's release-freeze, unless someone froze releases meanwhile.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        sha: The staging head this run froze.
    """
    found = freeze_state(api, repository, sha)
    if found is not None and found[0] in FROZEN_STATES:
        return
    set_freeze(api, repository, sha, "success", "Release validation finished.")


def _run_url() -> str:
    """Build this workflow run's URL from the Actions environment.

    Returns:
        The URL, or empty outside Actions.
    """
    server = os.environ.get("GITHUB_SERVER_URL", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if server and repository and run_id:
        return f"{server}/{repository}/actions/runs/{run_id}"
    return ""


def gate_comment(gates: list[Gate]) -> str:
    """Render the comment that names each failing gate.

    Args:
        gates: Every gate judged.

    Returns:
        The comment body.
    """
    opening = [GATE_MARKER, "Auto-release left this pull request open: a merge gate is not green."]
    if only_draft(gates):
        opening = [
            GATE_MARKER,
            DRAFT_MARKER,
            "Auto-release held this draft pull request. Mark it ready for review to release it.",
        ]
    lines = [
        *opening,
        "",
        "| Gate | Result | Detail |",
        "| --- | --- | --- |",
    ]
    lines.extend(
        f"| {gate.name} | {'pass' if gate.passed else 'FAIL'} | {gate.detail.replace('|', '/')} |"
        for gate in gates
    )
    run_url = _run_url()
    if run_url:
        lines.extend(["", f"Judged by [this run]({run_url}). The next nightly run tries again."])
    return "\n".join(lines) + "\n"


def upsert_gate_comment(api: GitHubWriter, repository: str, number: int, body: str) -> None:
    """Post the gate comment, or edit the one an earlier run posted.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        number: The pull request number.
        body: The comment body, carrying the marker.
    """
    comments = _as_list(
        api.get(f"repos/{repository}/issues/{number}/comments?per_page=100"), "comments"
    )
    for comment in comments:
        text = comment.get("body")
        if isinstance(text, str) and GATE_MARKER in text:
            if text != body:
                api.patch(f"repos/{repository}/issues/comments/{comment.get('id')}", {"body": body})
            return
    api.post(f"repos/{repository}/issues/{number}/comments", {"body": body})


def rule_suite_handoff(repository: str, merge_sha: str) -> str:
    """Name the rule suite check the owning orchestrator must make for a merge.

    SEC-30 keeps Administration, which the rule suites API needs, off the release App,
    so the job cannot read the suite itself. The App is no bypass actor on any ruleset,
    so its merge cannot be a bypass; the orchestrator confirms the recorded suite.

    Args:
        repository: The repository as owner/name.
        merge_sha: The merge commit on main.

    Returns:
        The sentence the job prints.
    """
    return (
        f"The owning orchestrator must verify the {PRODUCTION_BRANCH} rule suite for "
        f"{merge_sha} on {repository} passed with no bypass."
    )


def assert_main_follows_staging(
    api: GitHub, repository: str, merge_sha: str, released_sha: str
) -> str:
    """Assert the merge added nothing to main that staging lacks.

    A merge commit can never itself be on staging, so `main` stays an ancestor of
    `staging` in the sense that matters: the merge commit has exactly two parents, its
    second parent is the released commit, and that commit is on staging. Everything the
    release brought into main is then a staging commit.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        merge_sha: The merge commit on main.
        released_sha: The staging commit the release merged.

    Returns:
        A sentence confirming it.

    Raises:
        ReleaseInvariantError: When the merge is not a two-parent merge of the released
            commit, or the released commit is not on staging.
    """
    merge = _as_dict(api.get(f"repos/{repository}/commits/{merge_sha}"), "commit")
    parents = _as_list(merge.get("parents", []), "parents")
    shas = [str(parent.get("sha")) for parent in parents]
    if len(shas) != MERGE_PARENTS or shas[1] != released_sha:
        message = (
            f"{merge_sha} on {repository} is not a merge commit of {released_sha}: its "
            f"parents are {', '.join(sha[:7] for sha in shas) or 'none'}. A release must "
            f"merge as a merge commit, never a squash or a rebase."
        )
        raise ReleaseInvariantError(message)
    on_staging = _as_dict(
        api.get(f"repos/{repository}/compare/{STAGING_BRANCH}...{released_sha}"), "compare"
    )
    if on_staging.get("status") not in {"behind", "identical"}:
        message = (
            f"{released_sha} is not on {STAGING_BRANCH} of {repository} "
            f"(compare status {on_staging.get('status')!r}): {PRODUCTION_BRANCH} has diverged."
        )
        raise ReleaseInvariantError(message)
    return (
        f"{merge_sha[:7]} merges {released_sha[:7]}, which {STAGING_BRANCH} carries, so "
        f"{PRODUCTION_BRANCH} gained only {STAGING_BRANCH} commits."
    )


def merge_repository(
    api: GitHubWriter,
    target: Target,
    mode: Mode,
    merger: Merger,
    applies: ApplyLookup | None = None,
) -> MergeReport:
    """Judge and, when every gate holds, merge one repository's open release.

    Args:
        api: The GitHub client; in live mode it holds the release App token.
        target: The repository.
        mode: Dry run judges and writes nothing; live freezes, comments and merges. A
            repository whose auto_merge is `dry-run` is always judged as a dry run.
        merger: How the merge is made.
        applies: Where the staging apply is read; None reads the plane's check runs.

    Returns:
        The report.

    Raises:
        ReleaseInvariantError: When a merged release is not a merge commit of the
            released staging commit, or main diverged from staging.
    """
    mode = merge_mode(mode, target["auto_merge"])
    repository = target["repository"]
    pulls = [
        pull
        for pull in _release_pulls(api, repository)
        if str(_nested(pull, "head", "ref")).startswith("release/")
    ]
    if not pulls:
        return MergeReport(repository, "no-release", "No release/* pull request is open.")
    number = _int(min(pulls, key=lambda pull: _int(pull.get("number"))).get("number"))
    pull = _as_dict(api.get(f"repos/{repository}/pulls/{number}"), "pull")
    head_sha = str(_nested(pull, "head", "sha"))
    staging_head = str(
        _nested(
            _as_dict(api.get(f"repos/{repository}/branches/{STAGING_BRANCH}"), "branch"),
            "commit",
            "sha",
        )
    )
    live = mode == "live"
    freeze = release_freeze_gate(
        api, repository, {"staging head": staging_head, "release head": head_sha}
    )
    if not freeze.passed:
        if live:
            upsert_gate_comment(api, repository, number, gate_comment([freeze]))
        return MergeReport(
            repository, "held", f"#{number} held by release-freeze.", number, (freeze,)
        )
    if live:
        set_freeze(api, repository, staging_head, "pending", f"Validating release #{number}.")
    try:
        gates = [
            freeze,
            checks_gate(api, target, head_sha),
            known_good_gate(api, target, head_sha, applies or PlaneCheckRuns(api)),
            merge_state_gate(pull),
            production_plan_gate(api, target, head_sha),
            workflow_changes_gate(api, repository, head_sha),
        ]
        if not all(gate.passed for gate in gates):
            if live:
                upsert_gate_comment(api, repository, number, gate_comment(gates))
            failing = ", ".join(gate.name for gate in gates if not gate.passed)
            return MergeReport(
                repository, "held", f"#{number} held by {failing}.", number, tuple(gates)
            )
        if not live:
            return MergeReport(
                repository, "would-merge", f"Would merge #{number}.", number, tuple(gates)
            )
        merger.merge(repository, number, head_sha)
        merged = _as_dict(api.get(f"repos/{repository}/pulls/{number}"), "pull")
        merge_sha = merged.get("merge_commit_sha")
        if merged.get("merged") is not True or not isinstance(merge_sha, str):
            message = f"#{number} on {repository} reports no merge commit after the merge."
            raise ReleaseInvariantError(message)
        lineage = assert_main_follows_staging(api, repository, merge_sha, head_sha)
        suite = rule_suite_handoff(repository, merge_sha)
        return MergeReport(
            repository,
            "merged",
            f"Merged #{number} as {merge_sha[:7]}. {lineage} {suite}",
            number,
            tuple(gates),
            merge_sha,
        )
    finally:
        if live:
            lift_freeze(api, repository, staging_head)


def merge_summary(report: MergeReport, mode: Mode) -> str:
    """Render one merge report as a Markdown job summary.

    Args:
        report: The report.
        mode: The run's mode.

    Returns:
        The summary.
    """
    lines = [
        f"### Auto-merge: {report.repository} ({mode})",
        "",
        f"**{report.outcome}**: {report.detail}",
    ]
    if report.gates:
        lines.extend(["", gate_table(report.gates).rstrip("\n")])
    return "\n".join(lines) + "\n"


def gate_table(gates: Iterable[Gate]) -> str:
    """Render gates as a Markdown table of name, result and detail.

    Args:
        gates: The gates, in the order judged.

    Returns:
        The table, ending in a newline.
    """
    rows = [
        f"| {gate.name} | {'pass' if gate.passed else 'FAIL'} | "
        f"{gate.detail.replace('|', '/')} |"
        for gate in gates
    ]
    return "\n".join(["| Gate | Result | Detail |", "| --- | --- | --- |", *rows]) + "\n"


def _append(path: str | None, text: str) -> None:
    """Append text to a GitHub Actions file, when the variable names one.

    Args:
        path: The file, or None outside Actions.
        text: The text to append.
    """
    if path:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(text)


def first_pass_start(created: datetime) -> datetime:
    """Return 04:00 Pacific on the Pacific date a run was created.

    Args:
        created: When the run was created, aware.

    Returns:
        The moment the first pass opens that day, in Pacific time.
    """
    day: date = created.astimezone(PACIFIC).date()
    return datetime.combine(day, FIRST_PASS_FROM, tzinfo=PACIFIC)


def _created_at(run: dict[str, object]) -> datetime | None:
    """Read a workflow run's creation time.

    Args:
        run: A workflow run as the API returns it.

    Returns:
        The aware creation time, or None when it is absent or unreadable.
    """
    value = run.get("created_at")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _pacific_clock(moment: datetime) -> str:
    """Format a moment as a Pacific wall clock time.

    Args:
        moment: The moment, aware.

    Returns:
        The time as HH:MM.
    """
    return moment.astimezone(PACIFIC).strftime("%H:%M")


def _minutes(delta: timedelta) -> int:
    """Count the whole minutes in a duration.

    Args:
        delta: The duration.

    Returns:
        The minutes, rounded down.
    """
    return int(delta.total_seconds() // 60)


def gate_decision(
    event: str, run_id: int, created: datetime, runs: list[dict[str, object]]
) -> GateVerdict:
    """Decide whether this run is the day's first pass, its second pass, or neither.

    The schedule fires every 20 minutes from 04:07 to 11:47 Pacific because GitHub starts
    scheduled runs late and drops many of them. The first pass, run A, is the earliest
    scheduled run created at or after 04:00 Pacific on the Pacific date this run was
    created. The second pass, run B, is the earliest one created at least 90 minutes after
    A, so it merges the releases A opened once their CI is green. Runs are ordered by
    creation time, then by id, so every run of the day agrees on A and B. A run cancelled
    while it waited in the concurrency group never ran its gate and is passed over. A
    dispatch always goes.

    Args:
        event: The triggering event name.
        run_id: This run's id.
        created: When this run was created, aware.
        runs: The workflow's scheduled runs, as the API lists them, any status.

    Returns:
        The verdict, with a summary line naming the run's role and how late it started.
    """
    if event == "workflow_dispatch":
        return GateVerdict(go=True, role="dispatch", detail="Dispatched: a dispatch always runs.")
    start = first_pass_start(created)
    if created < start:
        return GateVerdict(
            go=False,
            role="skipped",
            detail=(
                f"Skipped: created at {_pacific_clock(created)} Pacific, before the first pass"
                " opens at 04:00."
            ),
        )
    candidates: dict[int, datetime] = {run_id: created}
    for run in runs:
        number = run.get("id")
        moment = _created_at(run)
        if (
            not isinstance(number, int)
            or number == run_id
            or moment is None
            or moment < start
            or run.get("conclusion") == "cancelled"
        ):
            continue
        candidates[number] = moment
    ordered = sorted(candidates.items(), key=lambda item: (item[1], item[0]))
    first_id, first_at = ordered[0]
    if first_id == run_id:
        return GateVerdict(
            go=True,
            role="first-pass",
            detail=f"First pass: started {_minutes(created - start)} minutes after 04:00 Pacific.",
        )
    due = first_at + SECOND_PASS_GAP
    if created < due:
        return GateVerdict(
            go=False,
            role="skipped",
            detail=(
                f"Skipped: run {first_id} took the first pass, and the second pass opens at"
                f" {_pacific_clock(due)} Pacific."
            ),
        )
    second_id = next(number for number, moment in ordered if moment >= due)
    if second_id == run_id:
        return GateVerdict(
            go=True,
            role="second-pass",
            detail=(
                f"Second pass: started {_minutes(created - due)} minutes after"
                f" {_pacific_clock(due)} Pacific, 90 minutes after first pass run {first_id}."
            ),
        )
    return GateVerdict(
        go=False,
        role="skipped",
        detail=f"Skipped: runs {first_id} and {second_id} took today's two passes.",
    )


def _run_created(api: GitHub, repository: str, run_id: int) -> datetime:
    """Read when one workflow run was created.

    Args:
        api: The GitHub client, with actions read.
        repository: The repository as owner/name.
        run_id: The run's id.

    Returns:
        The aware creation time.

    Raises:
        ApiError: When the run cannot be read or has no readable creation time.
    """
    created = _created_at(_as_dict(api.get(f"repos/{repository}/actions/runs/{run_id}"), "run"))
    if created is None:
        message = f"run {run_id} has no readable created_at"
        raise ApiError(message, status=200, rate_limited=False)
    return created


def gate(api: GitHub, repository: str, event: str, run_id: int) -> GateVerdict:
    """Read this run and the day's scheduled runs, and decide whether this run goes.

    Args:
        api: The GitHub client, with actions read.
        repository: This repository as owner/name.
        event: The triggering event name.
        run_id: This run's id.

    Returns:
        The verdict. A failed read skips the run and marks the verdict failed, since the
        day's other runs still pass the gate.
    """
    if event == "workflow_dispatch":
        return gate_decision(event, run_id, datetime.now(UTC), [])
    try:
        created = _run_created(api, repository, run_id)
        start = first_pass_start(created)
        if created < start:
            return gate_decision(event, run_id, created, [])
        since = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        listed = _as_dict(
            api.get(
                f"repos/{repository}/actions/workflows/{WORKFLOW_FILE}/runs?event=schedule"
                f"&created={urllib.parse.quote('>=' + since, safe='')}&per_page=100"
            ),
            "workflow runs",
        )
        runs = _as_list(listed.get("workflow_runs"), "workflow runs")
    except ApiError as error:
        return GateVerdict(
            go=False, role="skipped", detail=f"Skipped: the gate failed. {error}.", failed=True
        )
    return gate_decision(event, run_id, created, runs)


@dataclass(frozen=True)
class Enrollment:
    """How one product repository stands against the enrollment rule.

    Attributes:
        repository: The repository as owner/name.
        status: Where it stands.
        detail: One sentence on why.
    """

    repository: str
    status: EnrollmentStatus
    detail: str


@dataclass(frozen=True)
class Discovery:
    """What the enroll stage found.

    Attributes:
        discovered: Product repositories with both Environments and a staging branch.
        enrollments: One line per product repository, configured or found.
    """

    discovered: list[str]
    enrollments: list[Enrollment]


def _absent(api: GitHub, path: str) -> bool:
    """Tell whether an API path answers 404.

    Args:
        api: The GitHub client.
        path: The path after the API root.

    Returns:
        True on a 404, False when the path answers.

    Raises:
        ApiError: On any other failure.
    """
    try:
        api.get(path)
    except ApiError as error:
        if error.status == HTTP_NOT_FOUND:
            return True
        raise
    return False


def public_repositories(api: GitHub, owner: str) -> list[str]:
    """List the owner's public, unarchived repositories that are not forks.

    Args:
        api: The GitHub client.
        owner: The organization.

    Returns:
        The repositories as owner/name, in name order.

    Raises:
        ApiError: When a page cannot be read.
    """
    names: list[str] = []
    page = 1
    while True:
        batch = _as_list(
            api.get(f"orgs/{owner}/repos?type=public&per_page=100&page={page}"), "repositories"
        )
        names.extend(
            str(repo.get("full_name"))
            for repo in batch
            if not repo.get("archived") and not repo.get("fork") and not repo.get("private")
        )
        if len(batch) < PAGE_SIZE:
            return sorted(names)
        page += 1


def environment_names(api: GitHub, repository: str) -> frozenset[str]:
    """Read a repository's GitHub Environments.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.

    Returns:
        The Environment names; none when the repository has none.

    Raises:
        ApiError: When the list cannot be read for a reason other than 404.
    """
    try:
        body = _as_dict(api.get(f"repos/{repository}/environments?per_page=100"), "environments")
    except ApiError as error:
        if error.status == HTTP_NOT_FOUND:
            return frozenset()
        raise
    return frozenset(
        str(environment.get("name"))
        for environment in _as_list(body.get("environments", []), "environments")
    )


def workspace_planned(api: GitHub, repository: str, branch: str, workspace: str) -> bool:
    """Tell whether the plane planned a workspace on one of a branch's recent commits.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.
        branch: The branch whose newest commits are read, newest first.
        workspace: The workspace name.

    Returns:
        True at the first commit with the plane's `webbpulse-terraform/<workspace>` check.

    Raises:
        ApiError: When the commit list or a check run list cannot be read.
    """
    commits = _as_list(
        api.get(f"repos/{repository}/commits?sha={branch}&per_page={WORKSPACE_LOOKBACK}"),
        "commits",
    )
    name = f"{PLANE_CHECK}/{workspace}"
    return any(
        newest_run(api, repository, str(commit.get("sha")), name, PLANE_APP) is not None
        for commit in commits
    )


def workspace_problem(api: GitHub, target: Target) -> str | None:
    """Check a live target's workspace names against what the plane has planned.

    The production plan gate passes when the named workspace did not plan on the head,
    so a misspelled name would wave every release through. A name is trusted once the
    plane has posted a check under it on one of the branch's newest commits.

    Args:
        api: The GitHub client.
        target: The configured repository.

    Returns:
        A sentence naming each unseen workspace, or None when every name was seen.

    Raises:
        ApiError: When the commits or checks cannot be read.
    """
    repository = target["repository"]
    unseen: list[str] = []
    for workspace, branch in (
        (target["production_workspace"], "main"),
        (target["staging_workspace"], "staging"),
    ):
        if workspace is None:
            unseen.append(f"No workspace is named for `{branch}`.")
        elif not workspace_planned(api, repository, branch, workspace):
            unseen.append(
                f"`{workspace}` has not planned on the last {WORKSPACE_LOOKBACK} `{branch}`"
                " commits; check the name against the plane."
            )
    return " ".join(unseen) if unseen else None


def has_promote_caller(api: GitHub, repository: str) -> bool:
    """Tell whether a workflow on main calls the shared promote workflow.

    Args:
        api: The GitHub client.
        repository: The repository as owner/name.

    Returns:
        True when any workflow file has a `uses:` of promote.yml at v3.

    Raises:
        ApiError: When the workflows cannot be read for a reason other than 404.
    """
    root = f"repos/{repository}/contents/{WORKFLOWS_PATH}"
    try:
        listing = _as_list(api.get(f"{root}?ref=main"), "workflows")
    except ApiError as error:
        if error.status == HTTP_NOT_FOUND:
            return False
        raise
    names = [str(entry.get("name")) for entry in listing]
    workflows = [name for name in names if name.endswith((".yml", ".yaml"))]
    for name in sorted(workflows, key=lambda name: (not name.startswith("promote"), name)):
        path = f"{root}/{urllib.parse.quote(name)}?ref=main"
        content = _as_dict(api.get(path), "workflow").get("content")
        text = base64.b64decode(str(content or "")).decode("utf-8", errors="replace")
        if PROMOTE_CALLER.search(text):
            return True
    return False


def _configured_status(
    api: GitHub, target: Target, *, eligible: bool, missing: str
) -> Enrollment:
    """Judge one configured repository.

    Args:
        api: The GitHub client.
        target: The configured repository.
        eligible: True when it has both Environments and a staging branch.
        missing: What it lacks when it is not eligible.

    Returns:
        Its enrollment line.
    """
    repository = target["repository"]
    if not eligible:
        return Enrollment(
            repository,
            "missing-environments",
            f"Configured, but {missing}; it still has a repos.json entry.",
        )
    if target["auto_merge"] != "live":
        return Enrollment(
            repository, "not-live", f"Configured with auto_merge {target['auto_merge']}."
        )
    problem = workspace_problem(api, target)
    calls = has_promote_caller(api, repository)
    if problem:
        detail = problem if calls else f"{problem} {NO_CALLER}"
        return Enrollment(repository, "unknown-workspace", detail)
    if not calls:
        return Enrollment(repository, "no-promote-caller", NO_CALLER)
    return Enrollment(repository, "live", "Configured, live and calling promote.yml.")


def _missing(environments: frozenset[str], *, has_branch: bool) -> str:
    """Name what keeps a repository from the enrollment rule.

    Args:
        environments: Its Environment names.
        has_branch: True when it has a staging branch.

    Returns:
        A clause such as `it has no production Environment`, or empty when nothing.
    """
    lacking = sorted(PRODUCT_ENVIRONMENTS - environments)
    parts = [f"it has no {name} Environment" for name in lacking]
    if not has_branch:
        parts.append("it has no staging branch")
    return " and ".join(parts)


def _judge_product(
    api: GitHub, repository: str, target: Target | None, reason: str | None
) -> tuple[bool, Enrollment | None]:
    """Judge one repository against the enrollment rule.

    Args:
        api: The GitHub client; read calls only.
        repository: The repository as owner/name.
        target: Its repos.json entry, or None.
        reason: Why it is excluded, or None.

    Returns:
        Whether it has both Environments and a staging branch, and its report line, or
        None for a repository that is neither a product nor configured.

    Raises:
        ApiError: When a read fails.
    """
    environments = environment_names(api, repository)
    has_environments = PRODUCT_ENVIRONMENTS.issubset(environments)
    if not has_environments and target is None:
        return False, None
    has_branch = not _absent(api, f"repos/{repository}/branches/staging")
    eligible = has_environments and has_branch
    if reason is not None:
        return eligible, Enrollment(repository, "excluded", reason)
    if target is not None:
        missing = _missing(environments, has_branch=has_branch)
        return eligible, _configured_status(api, target, eligible=eligible, missing=missing)
    if eligible:
        return True, Enrollment(
            repository,
            "not-enrolled",
            "Has staging and production but no repos.json entry; add it with its"
            " team, tracking issue and workspaces, or exclude it with a reason.",
        )
    return False, Enrollment(
        repository,
        "no-staging-branch",
        "Has staging and production Environments but no staging branch;"
        " exclude it with a reason or give it a staging branch.",
    )


def discover(
    api: GitHub, owner: str, targets: list[Target], exclusions: list[Exclusion]
) -> Discovery:
    """Find the product repositories the enrollment rule covers and judge each one.

    A product is a public repository with both a staging and a production Environment,
    which WebbPulse-Platform vends, and a staging branch to release from. Every one
    belongs in auto-release unless excluded with a reason.

    Args:
        api: The GitHub client; read calls only.
        owner: The organization.
        targets: The repos.json entries.
        exclusions: The repositories kept out on purpose.

    Returns:
        The discovered repositories and one line for every product or configured
        repository. A failed read gives that repository a `discovery-failed` line and the
        rest are still judged, except that a rate limit refusal stops the reads.
    """
    excluded = {exclusion.repository: exclusion.reason for exclusion in exclusions}
    configured = {target["repository"]: target for target in targets}
    discovered: list[str] = []
    lines: list[Enrollment] = []
    try:
        candidates = sorted(set(public_repositories(api, owner)) | set(configured))
    except ApiError as error:
        return Discovery([], [Enrollment(f"{owner}/*", "discovery-failed", f"{error}.")])
    for repository in candidates:
        try:
            eligible, line = _judge_product(
                api, repository, configured.get(repository), excluded.get(repository)
            )
        except ApiError as error:
            lines.append(Enrollment(repository, "discovery-failed", f"{error}."))
            if error.rate_limited:
                break
            continue
        if eligible:
            discovered.append(repository)
        if line is not None:
            lines.append(line)
    return Discovery(discovered, lines)


def enrollment_report(enrollments: list[Enrollment], run_url: str) -> str:
    """Render the enrollment report as Markdown.

    Args:
        enrollments: The report lines.
        run_url: This run's URL, or empty outside Actions.

    Returns:
        A heading, a count of the lines that need attention and a table.
    """
    attention = [line for line in enrollments if line.status in ATTENTION]
    lines = [
        ENROLLMENT_HEADING,
        "",
        (
            f"{len(attention)} product repositories need attention."
            if attention
            else "Every product repository is enrolled or excluded with a reason."
        ),
        "",
        "| Repository | Status | Detail |",
        "| --- | --- | --- |",
    ]
    lines.extend(
        f"| {line.repository} | {line.status} | {line.detail.replace('|', '/')} |"
        for line in sorted(
            enrollments, key=lambda line: (line.status not in ATTENTION, line.repository)
        )
    )
    if run_url:
        lines.extend(["", f"Judged by [this run]({run_url})."])
    return "\n".join(lines) + "\n"


def _annotation(line: Enrollment) -> str:
    """Render one report line as a workflow annotation.

    Args:
        line: The report line.

    Returns:
        A `::warning::` line for one needing attention, else a `::notice::` line.
    """
    level = "warning" if line.status in ATTENTION else "notice"
    return f"::{level}::{line.repository} {line.status}: {line.detail}\n"


def _enroll(args: argparse.Namespace, api: GitHub | None) -> int:
    """Report every product that is not in auto-release.

    The report never fails the run: a product left out is a warning until the check has
    proved itself.

    Args:
        args: The parsed arguments.
        api: The GitHub client; None builds one from GH_TOKEN.

    Returns:
        0, or 1 when the config is malformed.
    """
    try:
        targets = load_targets(args.config)
        exclusions = load_exclusions(args.config)
    except ConfigError as error:
        sys.stdout.write(f"::error::{error}\n")
        return 1
    client = api or RestClient(os.environ.get("GH_TOKEN", ""))
    found = discover(client, args.owner, targets, exclusions)
    for line in found.enrollments:
        sys.stdout.write(_annotation(line))
    report = enrollment_report(found.enrollments, _run_url())
    _append(os.environ.get("GITHUB_STEP_SUMMARY"), report)
    sys.stdout.write(report)
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Plan and merge automatic releases. A dry run makes only GitHub read calls and"
            " needs no AWS profile. Every call is made as the owner of the token in GH_TOKEN."
        )
    )
    parser.add_argument(
        "--stage", choices=["gate", "enroll", "prepare", "plan", "merge", "promote"], default="plan"
    )
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("repos.json"))
    parser.add_argument("--only", default="", help="Comma separated repositories; empty is all.")
    parser.add_argument("--event", default="schedule")
    parser.add_argument("--dry-run-input", default="")
    parser.add_argument("--has-client-id", default="false")
    parser.add_argument("--search-depth", type=int, default=30)
    parser.add_argument("--now", default="", help="ISO 8601 time to judge at; empty is now.")
    parser.add_argument(
        "--repository",
        default="",
        help="The repository the merge and promote stages judge, or this one.",
    )
    parser.add_argument("--run-id", type=int, default=0, help="This run's id, for the gate.")
    parser.add_argument("--mode", choices=["dry-run", "live"], default="dry-run")
    parser.add_argument("--owner", default=DEFAULT_OWNER, help="The organization enroll reads.")
    parser.add_argument(
        "--report",
        action="store_true",
        help="List the repositories not released and write the plan stage's `held` output.",
    )
    return parser.parse_args(argv)


def _gate(args: argparse.Namespace, api: GitHub | None) -> int:
    """Decide whether this run goes, and write `go` and a one-line summary.

    Args:
        args: The parsed arguments.
        api: The GitHub client; None builds one from GH_TOKEN.

    Returns:
        0 always: a run that should not go is skipped, not failed.
    """
    client = api or RestClient(os.environ.get("GH_TOKEN", ""))
    verdict = gate(client, args.repository, args.event, args.run_id)
    level = "::warning::" if verdict.failed else ""
    sys.stdout.write(f"{level}{verdict.detail}\n")
    _append(os.environ.get("GITHUB_OUTPUT"), f"go={'true' if verdict.go else 'false'}\n")
    _append(os.environ.get("GITHUB_STEP_SUMMARY"), f"{verdict.detail}\n")
    return 0


def _prepare(args: argparse.Namespace) -> int:
    """Resolve the mode and the merge matrix, with no API call.

    Args:
        args: The parsed arguments.

    Returns:
        0, or 1 when the input is bad.
    """
    try:
        mode = resolve_mode(
            args.event, args.dry_run_input, has_client_id=args.has_client_id == "true"
        )
        targets = select_targets(load_targets(args.config), args.only)
    except ConfigError as error:
        sys.stdout.write(f"::error::{error}\n")
        return 1
    entries = merge_matrix(targets, mode)
    sys.stdout.write(f"Mode: {mode}. {len(entries)} repositories opted in to auto-merge.\n")
    _append(
        os.environ.get("GITHUB_OUTPUT"),
        f"mode={mode}\nmerge-matrix={json.dumps(entries, separators=(',', ':'))}\n",
    )
    return 0


def _merge(
    args: argparse.Namespace,
    api: GitHubWriter | None,
    merger: Merger | None,
    applies: ApplyLookup | None,
) -> int:
    """Run the merge stage for one repository.

    Args:
        args: The parsed arguments.
        api: The GitHub client; None builds one from GH_TOKEN.
        merger: How merges are made; None uses gh.
        applies: Where staging applies are read; None reads the plane's check runs.

    Returns:
        0 when the release merged, would merge, was held or there was none; 1 otherwise.
    """
    try:
        targets = select_targets(load_targets(args.config), args.repository)
    except ConfigError as error:
        sys.stdout.write(f"::error::{error}\n")
        return 1
    if len(targets) != 1 or targets[0]["auto_merge"] == "off":
        sys.stdout.write(f"::error::{args.repository} is not one opted-in repository.\n")
        return 1
    mode = merge_mode(cast("Mode", args.mode), targets[0]["auto_merge"])
    client = api or RestClient(os.environ.get("GH_TOKEN", ""))
    try:
        report = merge_repository(client, targets[0], mode, merger or GhMerger(), applies)
    except (ApiError, ReleaseInvariantError) as error:
        report = MergeReport(targets[0]["repository"], "error", str(error))
    level = "::error::" if report.outcome == "error" else ""
    sys.stdout.write(f"{level}{report.repository}: {report.outcome}. {report.detail}\n")
    for gate in report.gates:
        sys.stdout.write(f"  {gate.name}: {'pass' if gate.passed else 'FAIL'}. {gate.detail}\n")
    _append(os.environ.get("GITHUB_STEP_SUMMARY"), merge_summary(report, mode))
    return 1 if report.outcome == "error" else 0


@dataclass(frozen=True)
class Promotion:
    """What one promote-on-green pass did for a repository.

    Attributes:
        repository: The repository as owner/name.
        outcome: The pass's result.
        mode: The mode the repository was judged in.
        detail: A sentence explaining the result.
        merge: The merger's report on the open release, when the merger ran.
        decision: The planner's decision, when the planner ran.
    """

    repository: str
    outcome: PromoteOutcome
    mode: Mode
    detail: str
    merge: MergeReport | None = None
    decision: Decision | None = None


def promote_outcome(report: MergeReport, decision: Decision) -> PromoteOutcome:
    """Reduce a merge report and the planner's decision after it to one result.

    A due release wins, since it is the work left for the workflow; otherwise a merge or a
    hold of the open release is named, and then whatever the planner found.

    Args:
        report: The merger's report.
        decision: The planner's decision, made after the merger.

    Returns:
        The result.
    """
    if decision.outcome == "due":
        return "due"
    if report.outcome == "merged":
        return "merged"
    if report.outcome == "held":
        return "held"
    if decision.outcome == "up-to-date":
        return "up-to-date"
    if decision.outcome == "release-open":
        return "release-open"
    if decision.outcome == "no-green-commit":
        return "no-green-commit"
    return "error"


def promote_repository(
    api: GitHubWriter,
    target: Target,
    mode: Mode,
    merger: Merger,
    now: datetime,
    settings: Settings,
    applies: ApplyLookup | None = None,
) -> Promotion:
    """Merge one repository's open release if every gate holds, then plan its next release.

    The planner runs after the merger and reads the compare and pull requests afresh, so a
    release merged in this pass is followed by the newest green commit after it. It runs
    without the once-a-day rule. A release that changes a workflow merges only when the
    Reviewer App approved each pull request that brought a workflow change to staging.

    Args:
        api: The GitHub client; in live mode it can write the repository.
        target: The repository.
        mode: The run's mode, combined with the repository's auto_merge.
        merger: How the merge is made.
        now: The current time, aware.
        settings: The search depth.
        applies: Where staging applies are read; None reads the plane's check runs.

    Returns:
        The promotion; an API error or a broken release invariant is an `error` result.
    """
    repository = target["repository"]
    if target["auto_merge"] == "off":
        return Promotion(
            repository, "not-enrolled", mode, f"{repository} is not enrolled in auto-promote."
        )
    mode = merge_mode(mode, target["auto_merge"])
    try:
        report = merge_repository(api, target, mode, merger, applies)
    except (ApiError, ReleaseInvariantError) as error:
        return Promotion(repository, "error", mode, str(error))
    try:
        decision = plan_repository(api, target, now, settings, applies, once_a_day=False)
    except ApiError as error:
        return Promotion(repository, "error", mode, str(error), merge=report)
    outcome = promote_outcome(report, decision)
    detail = decision.detail
    if report.outcome != "no-release":
        detail = f"{report.detail} {detail}"
    return Promotion(repository, outcome, mode, detail, merge=report, decision=decision)


def github_outputs(values: dict[str, str]) -> str:
    """Render values for GITHUB_OUTPUT, writing a multi-line value with a heredoc delimiter.

    Args:
        values: Output name mapped to its value.

    Returns:
        The text to append to the file.
    """
    lines: list[str] = []
    for name, value in values.items():
        if "\n" not in value:
            lines.append(f"{name}={value}\n")
            continue
        delimiter = f"ghadelimiter_{secrets.token_hex(16)}"
        body = value if value.endswith("\n") else f"{value}\n"
        lines.append(f"{name}<<{delimiter}\n{body}{delimiter}\n")
    return "".join(lines)


def needs_attention(promotion: Promotion) -> bool:
    """Say whether a held release needs someone, rather than its checks needing time.

    Args:
        promotion: The promotion.

    Returns:
        True when a gate holds the open release, its checks are not still running, and it
        is not held only for being a draft.
    """
    report = promotion.merge
    return (
        report is not None
        and report.outcome == "held"
        and not report.draft_hold
        and not any(gate.waiting for gate in report.gates)
    )


def promote_outputs(promotion: Promotion) -> dict[str, str]:
    """Build the step outputs of one promotion.

    Args:
        promotion: The promotion.

    Returns:
        `result`, `mode`, `merged-sha`, the merge commit on main when this pass merged a
        release and empty otherwise, `attention`, whether a held release needs someone,
        `draft-hold`, whether the release is held only for being a draft, and `open`, whether a release pull request should be opened. When `open` is true, also `sha`, `title`, `supersede`, `notes` and
        `release`, the matrix entry the plan stage writes, as JSON.
    """
    merged = promotion.merge.merge_sha if promotion.merge is not None else None
    opens = promotion.outcome == "due"
    values = {
        "result": promotion.outcome,
        "mode": promotion.mode,
        "merged-sha": merged or "",
        "attention": json.dumps(needs_attention(promotion)),
        "draft-hold": json.dumps(promotion.merge is not None and promotion.merge.draft_hold),
        "open": json.dumps(opens and promotion.decision is not None),
    }
    if not opens or promotion.decision is None:
        return values
    for entry in matrix([promotion.decision]):
        values |= {
            "sha": entry["sha"],
            "title": entry["title"],
            "supersede": json.dumps(entry["supersede"]),
            "notes": entry["notes"],
            "release": json.dumps(entry, separators=(",", ":")),
        }
    return values


def promote_summary(promotion: Promotion) -> str:
    """Render one promotion as a Markdown job summary.

    Args:
        promotion: The promotion.

    Returns:
        The summary, naming the merge gates and every commit left behind with its reasons.
    """
    if promotion.outcome == "not-enrolled":
        return f"{promotion.detail}\n"
    lines = [
        f"### Auto-promote: {promotion.repository} ({promotion.mode})",
        "",
        f"**{promotion.outcome}**: {promotion.detail}",
        "",
    ]
    if promotion.merge is not None and promotion.merge.outcome != "no-release":
        lines.append(merge_summary(promotion.merge, promotion.mode))
    if promotion.decision is not None:
        lines.append(summary([promotion.decision], promotion.mode))
    return "\n".join(lines).rstrip("\n") + "\n"


def _promote(
    args: argparse.Namespace,
    api: GitHubWriter | None,
    merger: Merger | None,
    applies: ApplyLookup | None,
) -> int:
    """Run the promote stage for one repository.

    Args:
        args: The parsed arguments.
        api: The GitHub client; None builds one from GH_TOKEN.
        merger: How merges are made; None uses gh.
        applies: Where staging applies are read; None reads the plane's check runs.

    Returns:
        0 for every judged result, including not enrolled; 1 for bad input or an error.
    """
    try:
        settings = settings_from(args.search_depth)
        if not REPOSITORY_PATTERN.fullmatch(args.repository):
            message = f"--repository must be owner/name, got {args.repository!r}."
            raise ConfigError(message)
        targets = load_targets(args.config)
    except ConfigError as error:
        sys.stdout.write(f"::error::{error}\n")
        return 1
    mode = cast("Mode", args.mode)
    try:
        (chosen,) = select_targets(targets, args.repository)
    except ConfigError:
        promotion = Promotion(
            args.repository,
            "not-enrolled",
            mode,
            f"{args.repository} is not enrolled in auto-promote.",
        )
    else:
        client = api or RestClient(os.environ.get("GH_TOKEN", ""))
        now = datetime.fromisoformat(args.now) if args.now else datetime.now(UTC)
        promotion = promote_repository(
            client, chosen, mode, merger or GhMerger(), now, settings, applies
        )
    level = "::error::" if promotion.outcome == "error" else ""
    sys.stdout.write(f"{level}{promotion.repository}: {promotion.outcome}. {promotion.detail}\n")
    if promotion.merge is not None:
        for gate in promotion.merge.gates:
            state = "pass" if gate.passed else "FAIL"
            sys.stdout.write(f"  {gate.name}: {state}. {gate.detail}\n")
    if promotion.decision is not None:
        for verdict in promotion.decision.left_behind:
            sys.stdout.write(f"  left behind {verdict.sha[:7]}: {'; '.join(verdict.reasons)}\n")
    _append(os.environ.get("GITHUB_OUTPUT"), github_outputs(promote_outputs(promotion)))
    _append(os.environ.get("GITHUB_STEP_SUMMARY"), promote_summary(promotion))
    return 1 if promotion.outcome == "error" else 0


@dataclass(frozen=True)
class HeldRelease:
    """An open release pull request the merger held, with the comment naming why.

    Attributes:
        repository: The repository as owner/name.
        number: The pull request number.
        comment_url: The gate comment's URL.
    """

    repository: str
    number: int
    comment_url: str


def held_releases(api: GitHub, decisions: list[Decision]) -> list[HeldRelease]:
    """Find the open release pull requests that carry the merger's gate comment.

    The merger comments only when a gate holds a release, and a release that passes is
    merged and closed, so an open `release/*` pull request with that comment is held. One
    held only for being a draft is left out, since someone chose to hold it.

    Args:
        api: The GitHub client.
        decisions: Every decision; only repositories with a release open are read.

    Returns:
        The held releases, in decision order.
    """
    found: list[HeldRelease] = []
    for decision in decisions:
        if decision.outcome != "release-open":
            continue
        for pull in _release_pulls(api, decision.repository):
            if not str(_nested(pull, "head", "ref")).startswith("release/"):
                continue
            number = _int(pull.get("number"))
            comments = _as_list(
                api.get(f"repos/{decision.repository}/issues/{number}/comments?per_page=100"),
                "comments",
            )
            for comment in comments:
                text = comment.get("body")
                if isinstance(text, str) and GATE_MARKER in text and DRAFT_MARKER not in text:
                    url = str(comment.get("html_url") or "")
                    found.append(HeldRelease(decision.repository, number, url))
                    break
    return found


def not_released_report(
    decisions: list[Decision], run_url: str, held_pulls: list[HeldRelease] | None = None
) -> str | None:
    """Render the report that lists every repository the planner could not release.

    Args:
        decisions: Every decision.
        run_url: This run's URL, or empty outside Actions.
        held_pulls: The open release pull requests the merger held.

    Returns:
        The Markdown body, or None when every repository was released, up to date or has
        a release open that no gate holds.
    """
    held = [decision for decision in decisions if decision.outcome in NOT_RELEASED]
    pulls = held_pulls or []
    if not held and not pulls:
        return None
    lines = [
        (
            "Auto release could not release these repositories. Fix what each row names; "
            "the next pass tries again."
        ),
        "",
        "| Repository | Outcome | Detail |",
        "| --- | --- | --- |",
    ]
    for decision in held:
        detail = decision.detail
        if decision.left_behind:
            reasons = "; ".join(
                f"`{verdict.sha[:7]}` {', '.join(verdict.reasons)}"
                for verdict in decision.left_behind
            )
            detail = f"{detail} {reasons}."
        lines.append(f"| {decision.repository} | {decision.outcome} | {detail.replace('|', '/')} |")
    for release in pulls:
        link = f"[its comment]({release.comment_url})"
        lines.append(f"| {release.repository} | held | Release #{release.number}: see {link}. |")
    if run_url:
        lines.extend(["", f"Judged by [this run]({run_url})."])
    return "\n".join(lines) + "\n"


def _plan(args: argparse.Namespace, api: GitHubWriter | None, applies: ApplyLookup | None) -> int:
    """Plan the releases and write the matrix, mode and summary.

    Args:
        args: The parsed arguments.
        api: The GitHub client; None builds one from GH_TOKEN.
        applies: Where staging applies are read; None reads the plane's check runs.

    Returns:
        0 when every repository was judged, 1 when any could not be or the input was bad.
    """
    try:
        settings = settings_from(args.search_depth)
        mode = resolve_mode(
            args.event, args.dry_run_input, has_client_id=args.has_client_id == "true"
        )
        targets = select_targets(load_targets(args.config), args.only)
    except ConfigError as error:
        sys.stdout.write(f"::error::{error}\n")
        return 1
    client = api or RestClient(os.environ.get("GH_TOKEN", ""))
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(UTC)

    decisions = plan(client, targets, now, settings, applies)
    releases = matrix(decisions)
    for decision in decisions:
        level = "::error::" if decision.outcome in {"error", "rate-limited"} else ""
        sha = f" {decision.sha}" if decision.sha else ""
        sys.stdout.write(
            f"{level}{decision.repository}: {decision.outcome}{sha}. {decision.detail}\n"
        )
        for verdict in decision.left_behind:
            sys.stdout.write(f"  left behind {verdict.sha[:7]}: {'; '.join(verdict.reasons)}\n")
    sys.stdout.write(f"Mode: {mode}. {len(releases)} release pull requests due.\n")
    held = False
    report: str | None = None
    if args.report:
        try:
            held_pulls = held_releases(client, decisions)
            held = mode == "live" and bool(held_pulls)
            report = not_released_report(decisions, _run_url(), held_pulls)
            note = report or "Every repository is released, up to date or on its way."
        except ApiError as error:
            held = mode == "live"
            note = f"::error::Could not read the held releases: {error}"
        sys.stdout.write(f"{note}\n")

    _append(
        os.environ.get("GITHUB_OUTPUT"),
        f"mode={mode}\nmatrix={json.dumps(releases, separators=(',', ':'))}\n"
        f"held={json.dumps(held)}\n",
    )
    _append(os.environ.get("GITHUB_STEP_SUMMARY"), summary(decisions, mode))
    if report is not None:
        _append(os.environ.get("GITHUB_STEP_SUMMARY"), report)
    return 1 if any(d.outcome in {"error", "rate-limited"} for d in decisions) else 0


def run(
    argv: list[str],
    api: GitHubWriter | None = None,
    *,
    applies: ApplyLookup | None = None,
    merger: Merger | None = None,
) -> int:
    """Run one stage.

    Args:
        argv: The arguments after the program name.
        api: The GitHub client; None builds one from GH_TOKEN.
        applies: Where staging applies are read; None reads the plane's check runs.
        merger: How merges are made; None uses gh.

    Returns:
        The process exit code.
    """
    args = parse_args(argv)
    stage = cast("Stage", args.stage)
    if stage == "gate":
        return _gate(args, api)
    if stage == "enroll":
        return _enroll(args, api)
    if stage == "prepare":
        return _prepare(args)
    if stage == "merge":
        return _merge(args, api, merger, applies)
    if stage == "promote":
        return _promote(args, api, merger, applies)
    return _plan(args, api, applies)


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
