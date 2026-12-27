"""Decide the gate check on a pull request into staging that may change a workflow.

A pull request into the staging branch that adds, changes, renames or removes a file under
`.github/workflows/` needs an APPROVED review from the WebbPulse Reviewer App at its current
head commit. The App is matched by its numeric id, read back from its slug, and its reviews by
the id of its bot user, so no other account can satisfy the check. Only the Reviewer App's
decisive reviews (APPROVED or CHANGES_REQUESTED) at the current head count, and the newest of
them decides: a dismissed review, a comment, or an approval of an earlier head does not.

The gate App's webhook handler calls `handle_webhook` with each delivery. It verifies the
signature, re-reads the pull request so a stale event judges the current head, and returns the
check run to post on that head. Everything that is not a proven pass fails closed: a forged or
unsigned delivery is refused, and an API error yields a failing check.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, cast

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

API_URL = "https://api.github.com"
WORKFLOWS_PREFIX = ".github/workflows/"
REVIEWER_APP_SLUG = "webbpulse-reviewer"
REVIEWER_APP_ID = 6281094
PAGE_SIZE = 100
FILE_LIMIT = 3000
DECISIVE_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED"})
CHECK_NAME = "workflow review"
STAGING_BRANCH = "staging"
SIGNATURE_PREFIX = "sha256="
PULL_ACTIONS = frozenset({"opened", "synchronize", "reopened", "edited"})
REVIEW_ACTIONS = frozenset({"submitted", "dismissed", "edited"})

VerdictState = Literal["not-needed", "approved", "missing"]
type JsonValue = (
    dict[str, JsonValue] | list[JsonValue] | str | int | float | bool | None
)


class PullBranch(TypedDict, total=False):
    """One side of a pull request.

    Attributes:
        ref: The branch name.
        sha: The branch's commit.
    """

    ref: str
    sha: str


class Pull(TypedDict, total=False):
    """The fields of a pull request this tool reads.

    Attributes:
        number: The pull request number.
        state: open or closed.
        base: The branch it merges into.
        head: Its head branch.
    """

    number: int
    state: str
    base: PullBranch
    head: PullBranch


class PullFile(TypedDict, total=False):
    """One file a pull request changes.

    Attributes:
        filename: The file's path after the change.
        previous_filename: The file's path before a rename.
    """

    filename: str
    previous_filename: str


class ReviewUser(TypedDict, total=False):
    """The account that submitted a review.

    Attributes:
        id: The account's numeric id.
        login: The account's login.
    """

    id: int
    login: str


class Review(TypedDict, total=False):
    """The fields of a pull request review this tool reads.

    Attributes:
        id: The review id, which grows with each new review.
        state: APPROVED, CHANGES_REQUESTED, COMMENTED, DISMISSED or PENDING.
        commit_id: The head commit the review was submitted against.
        user: The reviewer, None when the account was deleted.
    """

    id: int
    state: str
    commit_id: str
    user: ReviewUser | None


@dataclass(frozen=True)
class Verdict:
    """Whether a pull request has the review its workflow changes need, and why.

    Attributes:
        state: not-needed when it changes no workflow, approved when the Reviewer App
            approved its head, missing otherwise.
        title: A one-line verdict.
        summary: The verdict in Markdown, naming the workflow files it read.
    """

    state: VerdictState
    title: str
    summary: str


class ApiError(RuntimeError):
    """A GitHub API request failed or answered something unexpected."""


class ReviewsApi(Protocol):
    """The GitHub reads this tool makes."""

    def pull(self, repository: str, number: int) -> Pull:
        """Read one pull request.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.

        Returns:
            The pull request.

        Raises:
            ApiError: When the request fails.
        """
        ...

    def files(self, repository: str, number: int) -> list[PullFile]:
        """List the files one pull request changes.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.

        Returns:
            The changed files, up to the API's limit of 3000.

        Raises:
            ApiError: When the request fails.
        """
        ...

    def reviews(self, repository: str, number: int) -> list[Review]:
        """List the reviews of one pull request.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.

        Returns:
            Every submitted review, oldest first.

        Raises:
            ApiError: When the request fails.
        """
        ...

    def app_id(self, slug: str) -> int:
        """Read the numeric id of a GitHub App.

        Args:
            slug: The App's slug.

        Returns:
            The App's id.

        Raises:
            ApiError: When the request fails.
        """
        ...

    def bot_user_id(self, slug: str) -> int:
        """Read the numeric id of a GitHub App's bot user.

        Args:
            slug: The App's slug.

        Returns:
            The id of the `<slug>[bot]` account its reviews carry.

        Raises:
            ApiError: When the request fails.
        """
        ...


class RestClient:
    """A read-only GitHub REST client over urllib, authenticated with a bearer token."""

    def __init__(self, token: str, *, base_url: str = API_URL) -> None:
        """Keep the token and API root.

        Args:
            token: The token sent as the bearer credential.
            base_url: The API root.
        """
        self._token = token
        self._base_url = base_url.rstrip("/")

    def pull(self, repository: str, number: int) -> Pull:
        """Read one pull request.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.

        Returns:
            The pull request.

        Raises:
            ApiError: When the request fails or the body is not an object.
        """
        body = self._get(f"repos/{repository}/pulls/{number}")
        if not isinstance(body, dict):
            message = f"Pull request #{number} is not an object."
            raise ApiError(message)
        return cast("Pull", body)

    def files(self, repository: str, number: int) -> list[PullFile]:
        """List the files one pull request changes.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.

        Returns:
            The changed files, up to the API's limit of 3000.

        Raises:
            ApiError: When a request fails or a page is not a list.
        """
        return cast(
            "list[PullFile]",
            self._pages(f"repos/{repository}/pulls/{number}/files", FILE_LIMIT),
        )

    def reviews(self, repository: str, number: int) -> list[Review]:
        """List the reviews of one pull request.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.

        Returns:
            Every submitted review, oldest first.

        Raises:
            ApiError: When a request fails or a page is not a list.
        """
        return cast(
            "list[Review]",
            self._pages(f"repos/{repository}/pulls/{number}/reviews", None),
        )

    def app_id(self, slug: str) -> int:
        """Read the numeric id of a GitHub App.

        Args:
            slug: The App's slug.

        Returns:
            The App's id.

        Raises:
            ApiError: When the request fails or the body carries no integer id.
        """
        return self._id(f"apps/{urllib.parse.quote(slug, safe='')}", f"App {slug}")

    def bot_user_id(self, slug: str) -> int:
        """Read the numeric id of a GitHub App's bot user.

        Args:
            slug: The App's slug.

        Returns:
            The id of the `<slug>[bot]` account its reviews carry.

        Raises:
            ApiError: When the request fails or the body carries no integer id.
        """
        login = urllib.parse.quote(f"{slug}[bot]", safe="")
        return self._id(f"users/{login}", f"User {slug}[bot]")

    def _id(self, path: str, what: str) -> int:
        """Read the integer `id` of one object.

        Args:
            path: The path after the API root.
            what: The object, for the error message.

        Returns:
            The id.

        Raises:
            ApiError: When the request fails or the body carries no integer id.
        """
        body = self._get(path)
        value = body.get("id") if isinstance(body, dict) else None
        if not isinstance(value, int) or isinstance(value, bool):
            message = f"{what} has no numeric id."
            raise ApiError(message)
        return value

    def _pages(self, path: str, limit: int | None) -> list[JsonValue]:
        """Read every page of one list endpoint.

        Args:
            path: The path after the API root, without a query string.
            limit: Stop once this many items are read, or None to read every page.

        Returns:
            The items of every page, in order.

        Raises:
            ApiError: When a request fails or a page is not a list.
        """
        items: list[JsonValue] = []
        page = 1
        while True:
            body = self._get(f"{path}?per_page={PAGE_SIZE}&page={page}")
            if not isinstance(body, list):
                message = f"GET {path} page {page} is not a list."
                raise ApiError(message)
            items.extend(body)
            if len(body) < PAGE_SIZE or (limit is not None and len(items) >= limit):
                return items
            page += 1

    def _get(self, path: str) -> JsonValue:
        """Send one GET request.

        Args:
            path: The path after the API root, with its query string.

        Returns:
            The decoded JSON body, or None for an empty one.

        Raises:
            ApiError: When the request does not succeed.
        """
        request = urllib.request.Request(  # noqa: S310
            f"{self._base_url}/{path}",
            method="GET",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "webbpulse-workflow-review",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                raw = response.read()
        except urllib.error.HTTPError as error:
            message = f"GET {path} returned HTTP {error.code}"
            raise ApiError(message) from error
        except urllib.error.URLError as error:
            message = f"GET {path} failed: {error.reason}"
            raise ApiError(message) from error
        return cast("JsonValue", json.loads(raw)) if raw else None


def workflow_files(files: Sequence[PullFile]) -> list[str]:
    """List the workflow files a pull request touches, under either name of a rename.

    Args:
        files: The files the pull request changes.

    Returns:
        Every path under `.github/workflows/`, sorted and without repeats.
    """
    paths = {
        path
        for entry in files
        for path in (entry.get("filename", ""), entry.get("previous_filename", ""))
        if path.startswith(WORKFLOWS_PREFIX)
    }
    return sorted(paths)


def deciding_review(reviews: Sequence[Review], reviewer_id: int, head_sha: str) -> Review | None:
    """Find the Reviewer App's newest decisive review of the current head.

    Args:
        reviews: Every review of the pull request.
        reviewer_id: The id of the Reviewer App's bot user.
        head_sha: The pull request's current head commit.

    Returns:
        The newest APPROVED or CHANGES_REQUESTED review the Reviewer App submitted against
        `head_sha`, or None when there is none.
    """
    decisive = [
        review
        for review in reviews
        if (review.get("user") or {}).get("id") == reviewer_id
        and review.get("commit_id") == head_sha
        and review.get("state") in DECISIVE_STATES
    ]
    return max(decisive, key=lambda review: review.get("id", 0)) if decisive else None


def decide(
    number: int,
    head_sha: str,
    files: Sequence[PullFile],
    reviews: Sequence[Review],
    reviewer_id: int,
    reviewer_slug: str,
) -> Verdict:
    """Judge whether a pull request has the review its workflow changes need.

    Args:
        number: The pull request number.
        head_sha: Its current head commit.
        files: The files it changes.
        reviews: Every review of it.
        reviewer_id: The id of the Reviewer App's bot user.
        reviewer_slug: The Reviewer App's slug.

    Returns:
        not-needed when it changes no workflow and its file list is complete, approved when
        the Reviewer App's newest decisive review of the head approves it, missing otherwise.
    """
    short = head_sha[:7]
    paths = workflow_files(files)
    truncated = len(files) >= FILE_LIMIT
    if not paths and not truncated:
        return Verdict(
            state="not-needed",
            title=f"No workflow review needed: #{number} changes no workflow.",
            summary=f"#{number} changes nothing under `{WORKFLOWS_PREFIX}` at {short}.",
        )
    lines = [f"- `{path}`" for path in paths]
    if truncated:
        lines.append(
            f"- The pull request changes {FILE_LIMIT} or more files, more than the API lists, "
            "so a workflow change cannot be ruled out."
        )
    review = deciding_review(reviews, reviewer_id, head_sha)
    reviewer = f"`{reviewer_slug}[bot]`"
    if review is not None and review.get("state") == "APPROVED":
        return Verdict(
            state="approved",
            title=f"Workflow review: {reviewer} approved #{number} at {short}.",
            summary="\n".join(
                [
                    f"{reviewer} approved #{number} at its head {short} in review {review.get('id')}.",
                    "",
                    *lines,
                ]
            ),
        )
    if review is not None:
        reason = f"{reviewer}'s newest review of {short} requests changes."
    else:
        reason = f"{reviewer} has not approved its head {short}."
    return Verdict(
        state="missing",
        title=f"Workflow review missing: #{number} changes a workflow and {reason}",
        summary="\n".join(
            [
                f"#{number} changes a workflow, so it needs an APPROVED review from {reviewer} "
                f"at its head {short} before it merges into staging. {reason} "
                "The check is decided again when a review is submitted or dismissed.",
                "",
                *lines,
            ]
        ),
    )


class CheckOutput(TypedDict):
    """The output block of a check run.

    Attributes:
        title: The one-line verdict.
        summary: The verdict in Markdown.
    """

    title: str
    summary: str


class CheckRun(TypedDict):
    """The body of the `POST /repos/{repository}/check-runs` request the gate App sends.

    Attributes:
        name: The check name the staging ruleset requires.
        head_sha: The commit the check is posted on.
        status: Always completed.
        conclusion: success for a proven pass, failure otherwise.
        output: The verdict.
    """

    name: str
    head_sha: str
    status: Literal["completed"]
    conclusion: Literal["success", "failure"]
    output: CheckOutput


@dataclass(frozen=True)
class Target:
    """The pull request a webhook delivery asks the gate to judge.

    Attributes:
        repository: The repository as owner/name.
        number: The pull request number.
    """

    repository: str
    number: int


@dataclass(frozen=True)
class Decision:
    """The check run to post, and where.

    Attributes:
        repository: The repository as owner/name.
        check: The check run body.
    """

    repository: str
    check: CheckRun


class SignatureError(ValueError):
    """A webhook delivery whose signature is missing or does not match the secret."""


def verify_signature(secret: bytes, body: bytes, header: str | None) -> None:
    """Verify a webhook delivery's `X-Hub-Signature-256` header against the shared secret.

    Args:
        secret: The webhook secret.
        body: The raw request body, exactly as delivered.
        header: The `X-Hub-Signature-256` header, or None when absent.

    Raises:
        SignatureError: When the secret is empty, or the header is absent, malformed or wrong.
    """
    if not secret:
        message = "The webhook secret is empty, so no delivery can be trusted."
        raise SignatureError(message)
    if header is None or not header.startswith(SIGNATURE_PREFIX):
        message = "The delivery carries no sha256 signature."
        raise SignatureError(message)
    expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(header.removeprefix(SIGNATURE_PREFIX), expected):
        message = "The delivery's signature does not match the webhook secret."
        raise SignatureError(message)


def target(event: str, payload: Mapping[str, JsonValue], staging_branch: str) -> Target | None:
    """Pick the pull request a delivery asks the gate to judge.

    Args:
        event: The `X-GitHub-Event` header.
        payload: The decoded delivery body.
        staging_branch: The branch the gate guards.

    Returns:
        The pull request, or None when the event, action or base branch is not one the gate
        judges.
    """
    actions = {"pull_request": PULL_ACTIONS, "pull_request_review": REVIEW_ACTIONS}.get(event)
    if actions is None or payload.get("action") not in actions:
        return None
    pull = payload.get("pull_request")
    repository = payload.get("repository")
    if not isinstance(pull, dict) or not isinstance(repository, dict):
        return None
    base = pull.get("base")
    number = pull.get("number")
    name = repository.get("full_name")
    if not isinstance(base, dict) or base.get("ref") != staging_branch:
        return None
    if not isinstance(number, int) or isinstance(number, bool) or not isinstance(name, str):
        return None
    return Target(repository=name, number=number)


def check_run(head_sha: str, verdict: Verdict) -> CheckRun:
    """Build the check run for a verdict.

    Args:
        head_sha: The commit to post it on.
        verdict: The verdict.

    Returns:
        A completed check run that succeeds only when the verdict is not-needed or approved.
    """
    return {
        "name": CHECK_NAME,
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": "failure" if verdict.state == "missing" else "success",
        "output": {"title": verdict.title, "summary": verdict.summary},
    }


def judge(
    api: ReviewsApi,
    where: Target,
    staging_branch: str,
    reviewer_slug: str = REVIEWER_APP_SLUG,
    reviewer_app_id: int = REVIEWER_APP_ID,
) -> tuple[str, Verdict] | None:
    """Read a pull request and its reviews and judge its current head.

    Args:
        api: The GitHub reads.
        where: The pull request.
        staging_branch: The branch the gate guards.
        reviewer_slug: The Reviewer App's slug.
        reviewer_app_id: The numeric id that slug must resolve to.

    Returns:
        The current head and its verdict, or None when the pull request is closed or no
        longer targets the staging branch.

    Raises:
        ApiError: When a read fails, or the Reviewer App's slug resolves to another App.
    """
    pull = api.pull(where.repository, where.number)
    if pull.get("state") != "open" or (pull.get("base") or {}).get("ref") != staging_branch:
        return None
    head_sha = (pull.get("head") or {}).get("sha", "")
    if not head_sha:
        message = f"Pull request #{where.number} has no head commit."
        raise ApiError(message)
    files = api.files(where.repository, where.number)
    if not workflow_files(files) and len(files) < FILE_LIMIT:
        return head_sha, decide(where.number, head_sha, files, [], 0, reviewer_slug)
    app_id = api.app_id(reviewer_slug)
    if app_id != reviewer_app_id:
        message = f"App {reviewer_slug} has id {app_id}, not the Reviewer App's {reviewer_app_id}."
        raise ApiError(message)
    reviewer_id = api.bot_user_id(reviewer_slug)
    reviews = api.reviews(where.repository, where.number)
    return head_sha, decide(where.number, head_sha, files, reviews, reviewer_id, reviewer_slug)


def handle_webhook(
    headers: Mapping[str, str],
    body: bytes,
    secret: bytes,
    api: ReviewsApi,
    staging_branch: str = STAGING_BRANCH,
) -> Decision | None:
    """Turn one webhook delivery into the check run the gate App posts.

    Args:
        headers: The delivery's headers, with lower-case names.
        body: The raw delivery body.
        secret: The webhook secret.
        api: The GitHub reads.
        staging_branch: The branch the gate guards.

    Returns:
        The check run to post on the pull request's current head, or None when the delivery
        is not one the gate judges. An API error yields a failing check on the head the
        delivery names, so the gate never passes on a read it could not make.

    Raises:
        SignatureError: When the delivery's signature does not verify.
    """
    verify_signature(secret, body, headers.get("x-hub-signature-256"))
    decoded = cast("JsonValue", json.loads(body))
    if not isinstance(decoded, dict):
        return None
    where = target(headers.get("x-github-event", ""), decoded, staging_branch)
    if where is None:
        return None
    try:
        judged = judge(api, where, staging_branch)
    except ApiError as error:
        pull = decoded.get("pull_request")
        head = pull.get("head") if isinstance(pull, dict) else None
        sha = head.get("sha") if isinstance(head, dict) else None
        if not isinstance(sha, str) or not sha:
            raise
        failed = Verdict(
            state="missing",
            title=f"Workflow review could not be read for #{where.number}.",
            summary=f"The gate fails closed because a GitHub read failed: {error}",
        )
        return Decision(where.repository, check_run(sha, failed))
    if judged is None:
        return None
    head_sha, verdict = judged
    return Decision(where.repository, check_run(head_sha, verdict))
