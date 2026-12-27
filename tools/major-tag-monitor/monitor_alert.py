"""Raise a failed major tag monitor run as one open GitHub issue.

The first failure opens the issue. A later failure that says something new is added as a
comment, so earlier evidence stays; the same failure again changes nothing, so an hourly
schedule does not repeat itself. The issue is never closed here, because a tag that was moved
and put back still needs someone to look at it.

The exit status is 0 when the failure is on the issue and 1 when it could not be put there.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

from major_tag_monitor import ApiError, RestClient

if TYPE_CHECKING:
    from collections.abc import Sequence

    from major_tag_monitor import JsonValue

ISSUE_MARKER = "<!-- major-tag-monitor -->"
ISSUE_TITLE = "Major tag monitor: v3 or a release workflow needs a look"
ISSUE_AUTHOR = "github-actions[bot]"
NO_REPORT = "The monitor stopped before it could say what it found. Read its run."


class User(TypedDict, total=False):
    """The author of an issue or comment.

    Attributes:
        login: The account name.
    """

    login: str


class Post(TypedDict, total=False):
    """The fields of an issue or comment this tool reads.

    Attributes:
        number: The issue number; comments have none.
        body: The Markdown body.
        user: The author.
        pull_request: Present only when the issue is a pull request.
    """

    number: int
    body: str | None
    user: User | None
    pull_request: dict[str, JsonValue]


class IssueApi(Protocol):
    """The GitHub issue calls this tool makes."""

    def open_issues(self, repository: str) -> list[Post]:
        """List the open issues.

        Args:
            repository: The repository as owner/name.

        Returns:
            The issues, pull requests included.

        Raises:
            ApiError: When the request fails.
        """
        ...

    def comments(self, repository: str, number: int) -> list[Post]:
        """List the comments of one issue.

        Args:
            repository: The repository as owner/name.
            number: The issue.

        Returns:
            The comments.

        Raises:
            ApiError: When the request fails.
        """
        ...

    def open_issue(self, repository: str, title: str, body: str) -> None:
        """Open an issue.

        Args:
            repository: The repository as owner/name.
            title: The title.
            body: The Markdown body.

        Raises:
            ApiError: When the request fails.
        """
        ...

    def comment(self, repository: str, number: int, body: str) -> None:
        """Comment on an issue.

        Args:
            repository: The repository as owner/name.
            number: The issue.
            body: The Markdown body.

        Raises:
            ApiError: When the request fails.
        """
        ...


class IssueClient(RestClient):
    """The GitHub REST client with the issue calls added."""

    def open_issues(self, repository: str) -> list[Post]:
        """List the open issues.

        Args:
            repository: The repository as owner/name.

        Returns:
            Up to 100 issues, newest first, pull requests included.

        Raises:
            ApiError: When the request fails or the body is not a list.
        """
        return self._posts(f"repos/{repository}/issues?state=open&per_page=100")

    def comments(self, repository: str, number: int) -> list[Post]:
        """List the comments of one issue.

        Args:
            repository: The repository as owner/name.
            number: The issue.

        Returns:
            Up to 100 comments, oldest first.

        Raises:
            ApiError: When the request fails or the body is not a list.
        """
        return self._posts(f"repos/{repository}/issues/{number}/comments?per_page=100")

    def open_issue(self, repository: str, title: str, body: str) -> None:
        """Open an issue.

        Args:
            repository: The repository as owner/name.
            title: The title.
            body: The Markdown body.

        Raises:
            ApiError: When the request fails.
        """
        self._send("POST", f"repos/{repository}/issues", {"title": title, "body": body})

    def comment(self, repository: str, number: int, body: str) -> None:
        """Comment on an issue.

        Args:
            repository: The repository as owner/name.
            number: The issue.
            body: The Markdown body.

        Raises:
            ApiError: When the request fails.
        """
        self._send(
            "POST", f"repos/{repository}/issues/{number}/comments", {"body": body}
        )

    def _posts(self, path: str) -> list[Post]:
        """Read a listing of issues or comments.

        Args:
            path: The path after the API root, with its query string.

        Returns:
            The items.

        Raises:
            ApiError: When the request fails or the body is not a list.
        """
        body = self._get(path)
        if not isinstance(body, list):
            message = f"GET {path} answered without a list"
            raise ApiError(message)
        return cast("list[Post]", body)


def written_here(post: Post, marker: str) -> bool:
    """Tell whether the workflow's own token wrote a post carrying a marker.

    Anyone can open an issue on a public repository and quote the marker, so the author
    counts too.

    Args:
        post: The issue or comment.
        marker: The marker to look for.

    Returns:
        True when both match.
    """
    author = (post.get("user") or {}).get("login")
    return author == ISSUE_AUTHOR and marker in (post.get("body") or "")


def raise_alert(api: IssueApi, repository: str, report: str, run_url: str) -> str:
    """Put one failure on the tracking issue, opening it when none is open.

    Args:
        api: The GitHub issue calls.
        repository: The repository as owner/name.
        report: What the monitor found, in Markdown; empty when it did not say.
        run_url: The failed run's page.

    Returns:
        A sentence naming what was done, for the log.

    Raises:
        ApiError: When a request fails.
    """
    text = report.strip() or NO_REPORT
    fingerprint = f"<!-- report {hashlib.sha256(text.encode()).hexdigest()} -->"
    body = f"{ISSUE_MARKER}\n{fingerprint}\n{text}\n\nFound by [this run]({run_url}).\n"
    issue = next(
        (
            post
            for post in api.open_issues(repository)
            if "pull_request" not in post and written_here(post, ISSUE_MARKER)
        ),
        None,
    )
    if issue is None:
        api.open_issue(
            repository,
            ISSUE_TITLE,
            f"{body}\nClose this issue once the cause is known and fixed. "
            "The monitor never closes it.\n",
        )
        return "Opened the tracking issue."
    number = issue.get("number", 0)
    if any(
        written_here(post, fingerprint)
        for post in (issue, *api.comments(repository, number))
    ):
        return f"Issue #{number} already reports this."
    api.comment(repository, number, body)
    return f"Commented on issue #{number}."


def main(argv: Sequence[str] | None = None, api: IssueApi | None = None) -> int:
    """Raise the alert from the command line, reading GH_TOKEN and REPORT.

    Args:
        argv: The arguments after the program name, or None for sys.argv.
        api: The GitHub issue calls, or None to build a REST client from GH_TOKEN.

    Returns:
        0 when the failure is on the issue, 1 when it could not be put there.
    """
    parser = argparse.ArgumentParser(
        description="Raise a failed monitor run as an issue."
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-url", required=True)
    namespace = parser.parse_args(argv)
    repository = cast("str", namespace.repository)
    run_url = cast("str", namespace.run_url)
    issues = api or IssueClient(os.environ.get("GH_TOKEN", ""))
    try:
        print(raise_alert(issues, repository, os.environ.get("REPORT", ""), run_url))
    except ApiError as error:
        print(f"::error title=Major tag monitor::The alert was not raised. {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
