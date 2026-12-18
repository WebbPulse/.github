"""Judge whether a pull request into staging falls inside a release freeze.

A release freeze exists only while a ready release pull request is open: a non-draft pull
request into the production branch whose head is the staging branch or a `release/*`
branch of the same repository. While such a pull request's head commit has no finished
`e2e (staging)` check run from GitHub Actions, staging is frozen, because a merge into
staging would change what that release is being validated against. Once its e2e finishes,
or the release pull request merges or closes, or no release pull request is open, there is
no freeze.

The verdict is report-only unless `--enforce` is given: a freeze then fails the check, and
so does an API error, so an enforced freeze never passes on a call it could not make.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, cast

if TYPE_CHECKING:
    from collections.abc import Sequence

API_URL = "https://api.github.com"
CHECK_NAME = "e2e (staging)"
CHECK_APP = "github-actions"
RELEASE_PREFIX = "release/"

E2eState = Literal["completed", "pending", "missing"]
type JsonValue = (
    dict[str, JsonValue] | list[JsonValue] | str | int | float | bool | None
)


class CheckRunApp(TypedDict, total=False):
    """The app that published a check run.

    Attributes:
        slug: The app's slug, `github-actions` for GitHub Actions.
    """

    slug: str


class CheckRun(TypedDict, total=False):
    """The fields of a check run this tool reads.

    Attributes:
        id: The check run id, which grows with each new run.
        name: The check run name.
        status: queued, in_progress or completed.
        conclusion: The conclusion once completed, otherwise None.
        app: The app that published it.
    """

    id: int
    name: str
    status: str
    conclusion: str | None
    app: CheckRunApp


class PullRepo(TypedDict, total=False):
    """The repository a pull request branch lives in.

    Attributes:
        full_name: The repository as owner/name.
    """

    full_name: str


class PullBranch(TypedDict, total=False):
    """One side of a pull request.

    Attributes:
        ref: The branch name.
        sha: The branch's commit.
        repo: The repository holding the branch, None when it was deleted.
    """

    ref: str
    sha: str
    repo: PullRepo | None


class Pull(TypedDict, total=False):
    """The fields of a pull request this tool reads.

    Attributes:
        number: The pull request number.
        title: Its title.
        html_url: Its page.
        draft: Whether it is a draft.
        head: Its head branch.
    """

    number: int
    title: str
    html_url: str
    draft: bool
    head: PullBranch


@dataclass(frozen=True)
class Release:
    """One open, ready release pull request and the state of its staging e2e.

    Attributes:
        number: The pull request number.
        title: Its title.
        url: Its page.
        sha: Its head commit.
        e2e: The state of `e2e (staging)` on that commit.
    """

    number: int
    title: str
    url: str
    sha: str
    e2e: E2eState


@dataclass(frozen=True)
class Verdict:
    """Whether staging is frozen, and why.

    Attributes:
        frozen: True while a ready release pull request awaits its staging e2e.
        title: A one-line verdict.
        summary: The verdict in Markdown, naming each release pull request it read.
    """

    frozen: bool
    title: str
    summary: str


class ApiError(RuntimeError):
    """A GitHub API request failed or answered something unexpected."""


class PullsApi(Protocol):
    """The GitHub reads this tool makes."""

    def open_pulls(self, repository: str, base: str) -> list[Pull]:
        """List the open pull requests into one branch.

        Args:
            repository: The repository as owner/name.
            base: The base branch.

        Returns:
            The open pull requests into that branch.

        Raises:
            ApiError: When the request fails.
        """
        ...

    def check_runs(self, repository: str, sha: str) -> list[CheckRun]:
        """List the `e2e (staging)` check runs on one commit.

        Args:
            repository: The repository as owner/name.
            sha: The commit.

        Returns:
            Every check run by that name on the commit, from any app.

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

    def open_pulls(self, repository: str, base: str) -> list[Pull]:
        """List the open pull requests into one branch.

        Args:
            repository: The repository as owner/name.
            base: The base branch.

        Returns:
            The open pull requests into that branch, up to 100.

        Raises:
            ApiError: When the request fails or the body is not a list.
        """
        quoted = urllib.parse.quote(base, safe="")
        body = self._get(
            f"repos/{repository}/pulls?state=open&base={quoted}&per_page=100"
        )
        if not isinstance(body, list):
            message = f"The open pull requests into {base} are not a list."
            raise ApiError(message)
        return cast("list[Pull]", body)

    def check_runs(self, repository: str, sha: str) -> list[CheckRun]:
        """List the `e2e (staging)` check runs on one commit.

        Args:
            repository: The repository as owner/name.
            sha: The commit.

        Returns:
            Every check run by that name on the commit, from any app.

        Raises:
            ApiError: When the request fails or the body is not a check run listing.
        """
        name = urllib.parse.quote(CHECK_NAME, safe="")
        body = self._get(
            f"repos/{repository}/commits/{sha}/check-runs?check_name={name}&filter=all&per_page=100"
        )
        if not isinstance(body, dict) or not isinstance(body.get("check_runs"), list):
            message = f"The check runs listing for {sha} has no check_runs list."
            raise ApiError(message)
        return cast("list[CheckRun]", body["check_runs"])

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
                "User-Agent": "webbpulse-release-freeze",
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


def is_release(pull: Pull, repository: str, staging_branch: str) -> bool:
    """Tell whether an open pull request into production is a ready release.

    Args:
        pull: An open pull request into the production branch.
        repository: The repository as owner/name.
        staging_branch: The staging branch name.

    Returns:
        True for a non-draft pull request whose head is the staging branch or a
        `release/*` branch of the same repository.
    """
    if pull.get("draft", False):
        return False
    head = pull.get("head") or {}
    repo = head.get("repo") or {}
    if repo.get("full_name") != repository:
        return False
    ref = head.get("ref", "")
    return ref == staging_branch or ref.startswith(RELEASE_PREFIX)


def e2e_state(runs: Sequence[CheckRun]) -> E2eState:
    """Read the state of the newest `e2e (staging)` check run from GitHub Actions.

    Args:
        runs: The check runs named `e2e (staging)` on one commit.

    Returns:
        completed when the newest run finished with any conclusion, pending when it has
        not finished, and missing when GitHub Actions published none.
    """
    ours = [
        run
        for run in runs
        if run.get("name") == CHECK_NAME
        and (run.get("app") or {}).get("slug") == CHECK_APP
    ]
    if not ours:
        return "missing"
    newest = max(ours, key=lambda run: run.get("id", 0))
    return "completed" if newest.get("status") == "completed" else "pending"


def read_releases(
    api: PullsApi, repository: str, production_branch: str, staging_branch: str
) -> list[Release]:
    """Read every open, ready release pull request and its staging e2e.

    Args:
        api: The GitHub reads.
        repository: The repository as owner/name.
        production_branch: The production branch name.
        staging_branch: The staging branch name.

    Returns:
        The release pull requests, lowest number first.

    Raises:
        ApiError: When a read fails.
    """
    releases: list[Release] = []
    for pull in api.open_pulls(repository, production_branch):
        if not is_release(pull, repository, staging_branch):
            continue
        sha = (pull.get("head") or {}).get("sha", "")
        if not sha:
            message = f"Release pull request #{pull.get('number')} has no head commit."
            raise ApiError(message)
        releases.append(
            Release(
                number=pull.get("number", 0),
                title=pull.get("title", ""),
                url=pull.get("html_url", ""),
                sha=sha,
                e2e=e2e_state(api.check_runs(repository, sha)),
            )
        )
    return sorted(releases, key=lambda release: release.number)


def decide(releases: Sequence[Release], staging_branch: str) -> Verdict:
    """Judge whether staging is frozen.

    Args:
        releases: The open, ready release pull requests and their staging e2e.
        staging_branch: The staging branch name.

    Returns:
        A frozen verdict naming the release pull requests still awaiting e2e, or an
        unfrozen one saying why there is no freeze.
    """
    if not releases:
        return Verdict(
            frozen=False,
            title="No release freeze: no release pull request is open.",
            summary=f"No ready release pull request is open, so {staging_branch} is not frozen.",
        )
    waiting = [release for release in releases if release.e2e != "completed"]
    lines = [
        f"- #{release.number} {release.title} ({release.sha[:7]}): `{CHECK_NAME}` is {release.e2e}. {release.url}".rstrip()
        for release in releases
    ]
    if not waiting:
        return Verdict(
            frozen=False,
            title=f"No release freeze: every open release pull request has finished `{CHECK_NAME}`.",
            summary="\n".join(
                [
                    f"Every open release pull request has finished `{CHECK_NAME}`, so {staging_branch} is not frozen.",
                    "",
                    *lines,
                ]
            ),
        )
    names = ", ".join(f"#{release.number}" for release in waiting)
    return Verdict(
        frozen=True,
        title=f"Release freeze: {names} awaits `{CHECK_NAME}`, so {staging_branch} is frozen.",
        summary="\n".join(
            [
                f"{staging_branch} is frozen while release pull request {names} awaits `{CHECK_NAME}`. "
                "Re-run this check once that e2e finishes or the release pull request merges or closes.",
                "",
                *lines,
            ]
        ),
    )


@dataclass(frozen=True)
class Options:
    """The command line options.

    Attributes:
        repository: The repository as owner/name.
        staging_branch: The staging branch name.
        production_branch: The production branch name.
        enforce: Fail the check on a freeze or an API error, rather than report it.
    """

    repository: str
    staging_branch: str
    production_branch: str
    enforce: bool


def parse_options(argv: Sequence[str]) -> Options:
    """Parse the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The parsed options.
    """
    parser = argparse.ArgumentParser(
        description="Judge whether a pull request into staging falls inside a release freeze."
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--staging-branch", default="staging")
    parser.add_argument("--production-branch", default="main")
    parser.add_argument("--enforce", action="store_true")
    namespace = parser.parse_args(argv)
    return Options(
        repository=cast("str", namespace.repository),
        staging_branch=cast("str", namespace.staging_branch),
        production_branch=cast("str", namespace.production_branch),
        enforce=cast("bool", namespace.enforce),
    )


def run(options: Options, api: PullsApi) -> Verdict:
    """Read the release pull requests and judge the freeze.

    Args:
        options: The parsed options.
        api: The GitHub reads.

    Returns:
        The verdict.

    Raises:
        ApiError: When a read fails.
    """
    releases = read_releases(
        api, options.repository, options.production_branch, options.staging_branch
    )
    return decide(releases, options.staging_branch)


def write_outputs(verdict: Verdict) -> None:
    """Append the verdict to the step summary and the step outputs, where they exist.

    Args:
        verdict: The verdict.
    """
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as handle:
            handle.write(f"### {verdict.title}\n\n{verdict.summary}\n")
    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        with Path(output_file).open("a", encoding="utf-8") as handle:
            handle.write(f"frozen={'true' if verdict.frozen else 'false'}\n")


def main(argv: Sequence[str] | None = None, api: PullsApi | None = None) -> int:
    """Run the tool from the command line, reading the token from GH_TOKEN.

    Args:
        argv: The arguments after the program name, or None for sys.argv.
        api: The GitHub reads, or None to build a REST client from GH_TOKEN.

    Returns:
        1 when enforced and staging is frozen or the freeze could not be read, otherwise 0.
    """
    options = parse_options(sys.argv[1:] if argv is None else argv)
    level = "error" if options.enforce else "warning"
    if api is None:
        token = os.environ.get("GH_TOKEN", "")
        if not token:
            print(f"::{level}::GH_TOKEN is empty, so the release freeze cannot be read.")
            return 1 if options.enforce else 0
        api = RestClient(token)
    try:
        verdict = run(options, api)
    except ApiError as error:
        print(f"::{level}::The release freeze could not be read: {error}")
        return 1 if options.enforce else 0
    write_outputs(verdict)
    if not verdict.frozen:
        print(verdict.title)
        return 0
    if options.enforce:
        print(f"::error title=Release freeze::{verdict.summary.splitlines()[0]}")
        return 1
    print(
        f"::warning title=Release freeze (report-only)::{verdict.summary.splitlines()[0]}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
