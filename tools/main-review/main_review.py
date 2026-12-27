"""Judge whether the code in a pull request into main was reviewed.

A pull request into the production branch passes in exactly two cases:

- its head commit is contained in the staging branch, where it was reviewed. That covers a
  pull request from staging and the `release/<date>-<sha>` snapshots auto-release cuts. The
  commit decides, never the branch name;
- it is a hotfix, a branch of the same repository that carries no staging-only commits, and
  the WebbPulse Reviewer App's newest decision on it approves that exact head commit.

Anything else fails. The tool only reads from the GitHub API, waits on no other check and
never touches the pull request's code. The verdict is report-only unless `--enforce` is
given. Enforced, an answer GitHub did not give fails the check, so it never passes on a call
it could not make.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

type JsonValue = (
    dict[str, JsonValue] | list[JsonValue] | str | int | float | bool | None
)
type Outcome = Literal["pass", "fail", "unknown"]

API_URL = "https://api.github.com"
REVIEWER_LOGIN = "webbpulse-reviewer[bot]"
REVIEWER_ID = 370642450
CONTAINED_STATUSES = frozenset({"ahead", "identical"})
DECISIVE_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})
SHA = re.compile(r"[0-9a-f]{40}")
PAGE_SIZE = 100
ATTEMPTS = 3
RETRY_SECONDS = 2
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVER_ERROR = 500


class ApiError(RuntimeError):
    """A GitHub API request failed, or answered something unusable."""


class GitHubReader(Protocol):
    """Reads GitHub API paths."""

    def get(self, path: str) -> JsonValue:
        """Read one API path.

        Args:
            path: The path after the API root, with its query string.

        Returns:
            The decoded JSON body.

        Raises:
            ApiError: When the request fails.
        """
        ...


class RestClient:
    """A read-only GitHub REST client over urllib, authenticated with a bearer token."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = API_URL,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Keep the token, the API root and the wait function.

        Args:
            token: The token sent as the bearer credential.
            base_url: The API root.
            sleep: The wait between attempts.
        """
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._sleep = sleep

    def get(self, path: str) -> JsonValue:
        """Read one API path, retrying a dropped connection, a 429 or a 5xx twice.

        Args:
            path: The path after the API root, with its query string.

        Returns:
            The decoded JSON body.

        Raises:
            ApiError: When no attempt succeeds, or the body is not JSON.
        """
        request = urllib.request.Request(  # noqa: S310
            f"{self._base_url}/{path}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "webbpulse-main-review",
            },
        )
        message = ""
        for attempt in range(ATTEMPTS):
            if attempt:
                self._sleep(RETRY_SECONDS * attempt)
            try:
                with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
                    return cast("JsonValue", json.loads(response.read()))
            except urllib.error.HTTPError as error:
                message = f"GET {path} returned HTTP {error.code}"
                if (
                    error.code != HTTP_TOO_MANY_REQUESTS
                    and error.code < HTTP_SERVER_ERROR
                ):
                    raise ApiError(message) from error
            except (OSError, http.client.HTTPException) as error:
                message = f"GET {path} failed: {error}"
            except ValueError as error:
                message = f"GET {path} did not answer JSON"
                raise ApiError(message) from error
        raise ApiError(message)


@dataclass(frozen=True)
class Options:
    """The command line options.

    Attributes:
        repository: The repository as owner/name.
        pull_number: The pull request number.
        head_sha: The pull request head commit being judged.
        head_repository: The repository the head branch lives in, empty when it was deleted.
        base_ref: The branch the pull request targets.
        staging_branch: The staging branch name.
        production_branch: The production branch name.
        enforce: Fail on anything but a pass.
    """

    repository: str
    pull_number: int
    head_sha: str
    head_repository: str
    base_ref: str
    staging_branch: str
    production_branch: str
    enforce: bool


@dataclass(frozen=True)
class Verdict:
    """What the check says about a pull request.

    Attributes:
        outcome: pass, fail, or unknown when GitHub could not be read.
        reason: One line saying why.
    """

    outcome: Outcome
    reason: str


@dataclass(frozen=True)
class Comparison:
    """How a branch relates to a commit.

    Attributes:
        contained: Whether the branch contains the commit.
        merge_base: The best common ancestor of the two.
    """

    contained: bool
    merge_base: str


def compare(
    reader: GitHubReader, repository: str, commit: str, branch: str
) -> Comparison:
    """Compare a commit with a branch.

    Args:
        reader: The API reader.
        repository: The repository as owner/name.
        commit: The full commit sha.
        branch: The branch name.

    Returns:
        Whether the branch contains the commit, and their merge base.

    Raises:
        ApiError: When the request fails or the answer has no status or merge base.
    """
    body = reader.get(f"repos/{repository}/compare/{commit}...{branch}?per_page=1")
    status = body.get("status") if isinstance(body, dict) else None
    base = body.get("merge_base_commit") if isinstance(body, dict) else None
    merge_base = base.get("sha") if isinstance(base, dict) else None
    if (
        not isinstance(status, str)
        or not isinstance(merge_base, str)
        or SHA.fullmatch(merge_base) is None
    ):
        message = (
            f"the comparison of {commit} with {branch} has no status or merge base"
        )
        raise ApiError(message)
    return Comparison(contained=status in CONTAINED_STATUSES, merge_base=merge_base)


@dataclass(frozen=True)
class Decision:
    """A review by the Reviewer App that decided something.

    Attributes:
        state: APPROVED, CHANGES_REQUESTED or DISMISSED.
        commit: The commit it was submitted on.
    """

    state: str
    commit: str


def newest_decision(
    reader: GitHubReader, repository: str, pull_number: int
) -> Decision | None:
    """Read the Reviewer App's newest decision on a pull request.

    Args:
        reader: The API reader.
        repository: The repository as owner/name.
        pull_number: The pull request number.

    Returns:
        The newest approval, change request or dismissal on any commit, or None when the App
        decided nothing. Comments decide nothing.

    Raises:
        ApiError: When a page fails or is not a list of reviews.
    """
    newest_id = 0
    newest: Decision | None = None
    page = 1
    while True:
        body = reader.get(
            f"repos/{repository}/pulls/{pull_number}/reviews?per_page={PAGE_SIZE}&page={page}"
        )
        if not isinstance(body, list):
            message = f"the reviews of #{pull_number} are not a list"
            raise ApiError(message)
        for review in body:
            if not isinstance(review, dict):
                message = f"a review of #{pull_number} is not an object"
                raise ApiError(message)
            user = review.get("user")
            identity = review.get("id")
            state = review.get("state")
            if (
                isinstance(user, dict)
                and user.get("id") == REVIEWER_ID
                and user.get("login") == REVIEWER_LOGIN
                and isinstance(state, str)
                and state in DECISIVE_STATES
                and isinstance(identity, int)
                and identity > newest_id
            ):
                newest_id = identity
                newest = Decision(state=state, commit=str(review.get("commit_id")))
        if len(body) < PAGE_SIZE:
            return newest
        page += 1


def judge(options: Options, reader: GitHubReader) -> Verdict:
    """Decide whether a pull request's code was reviewed.

    Args:
        options: The pull request and the branch names.
        reader: The API reader.

    Returns:
        A pass or a fail, with its reason.

    Raises:
        ApiError: When GitHub cannot be read.
    """
    head = options.head_sha
    staging = options.staging_branch
    production = options.production_branch
    if options.base_ref != production:
        return Verdict(
            "fail",
            f"This check judges pull requests into {production}, and this one targets another branch.",
        )
    on_staging = compare(reader, options.repository, head, staging)
    if on_staging.contained:
        return Verdict(
            "pass", f"{head} is contained in {staging}, where it was reviewed."
        )
    if options.head_repository != options.repository:
        return Verdict(
            "fail",
            f"{head} is not on {staging}, and a hotfix must be a branch of this repository.",
        )
    if not compare(
        reader, options.repository, on_staging.merge_base, production
    ).contained:
        return Verdict(
            "fail",
            f"{head} is not on {staging}, and it is not a hotfix: it was cut from {staging}, "
            f"not {production}. Merge it into {staging} first.",
        )
    decision = newest_decision(reader, options.repository, options.pull_number)
    if decision == Decision(state="APPROVED", commit=head):
        return Verdict("pass", f"Hotfix approved by {REVIEWER_LOGIN} at {head}.")
    found = (
        f"its newest decision is {decision.state} at {decision.commit}"
        if decision
        else "it has no review yet"
    )
    return Verdict(
        "fail",
        f"This hotfix needs an approval from {REVIEWER_LOGIN} at {head}, and {found}. "
        "Re-run this job once it is approved.",
    )


def parse_options(argv: Sequence[str]) -> Options:
    """Parse the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The parsed options.
    """
    parser = argparse.ArgumentParser(
        description="Judge whether the code in a pull request into main was reviewed."
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--pull-number", type=int, required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--head-repository", default="")
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--staging-branch", default="staging")
    parser.add_argument("--production-branch", default="main")
    parser.add_argument("--enforce", action="store_true")
    namespace = parser.parse_args(argv)
    head_sha = cast("str", namespace.head_sha)
    if SHA.fullmatch(head_sha) is None:
        parser.error("--head-sha is not a full commit sha")
    return Options(
        repository=cast("str", namespace.repository),
        pull_number=cast("int", namespace.pull_number),
        head_sha=head_sha,
        head_repository=cast("str", namespace.head_repository),
        base_ref=cast("str", namespace.base_ref),
        staging_branch=cast("str", namespace.staging_branch),
        production_branch=cast("str", namespace.production_branch),
        enforce=cast("bool", namespace.enforce),
    )


def report(verdict: Verdict, *, enforce: bool) -> int:
    """Write the verdict to the log, the step summary and the step outputs.

    Args:
        verdict: The verdict.
        enforce: Whether anything but a pass fails the job.

    Returns:
        The exit code: 1 when enforced and the verdict is not a pass, otherwise 0.
    """
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as handle:
            handle.write(f"### Main review: {verdict.outcome}\n\n{verdict.reason}\n")
    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        with Path(output_file).open("a", encoding="utf-8") as handle:
            handle.write(f"verdict={verdict.outcome}\n")
    if verdict.outcome == "pass":
        print(verdict.reason)
        return 0
    if enforce:
        print(f"::error title=Main review::{verdict.reason}")
        return 1
    print(f"::warning title=Main review (report-only)::{verdict.reason}")
    return 0


def main(argv: Sequence[str] | None = None, reader: GitHubReader | None = None) -> int:
    """Run the tool from the command line, reading the token from GH_TOKEN.

    Args:
        argv: The arguments after the program name, or None for sys.argv.
        reader: The API reader, or None to build a REST client from GH_TOKEN.

    Returns:
        1 when enforced and the verdict is not a pass, otherwise 0.
    """
    options = parse_options(sys.argv[1:] if argv is None else argv)
    if reader is None:
        token = os.environ.get("GH_TOKEN", "")
        if not token:
            return report(
                Verdict("unknown", "GH_TOKEN is empty, so GitHub cannot be read."),
                enforce=options.enforce,
            )
        reader = RestClient(token)
    try:
        verdict = judge(options, reader)
    except ApiError as error:
        verdict = Verdict("unknown", f"GitHub could not be read: {error}")
    return report(verdict, enforce=options.enforce)


if __name__ == "__main__":
    sys.exit(main())
