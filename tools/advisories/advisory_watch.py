"""Report every known advisory in the lockfiles on the long-lived branches.

A new advisory should be found here first, not by whichever pull request runs next. The scan
reads the lockfiles of every public repository of the organisation on its default branch and
on `staging`, looks the packages up in OSV, and lists everything it finds in the job summary.

With a Standupless API key each advisory also gets one ticket in the owning team's triage.
The ticket carries a marker, so a later scan recognises it in any team. A cancelled ticket is
not filed again; a completed one is, because the advisory is still there.

The exit status is 0 when every advisory has a ticket, 1 when one has none, and 2 when a
repository or the advisory database could not be read or filing failed. It never changes a
repository and no pull request waits for it.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Protocol, TypedDict, cast

from lockfiles import LockfileError, Package, is_lockfile, read_packages
from osv import Advisory, OsvError, find_advisories

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from http.client import HTTPMessage

GITHUB_API = "https://api.github.com"
STAGING = "staging"
PAGE_SIZE = 100
MAX_PAGES = 20
MAX_NEW_TICKETS = 25
TITLE_LIMIT = 200
HTTP_NOT_FOUND = 404
MARKER_PREFIX = "advisory-watch"
NOT_COVERED = "Not covered: private repositories, `go.sum` and `requirements*.txt` files."
TEAMS_FILE = Path(__file__).with_name("teams.json")


class WatchError(RuntimeError):
    """A read or write the scan needs that did not succeed."""


class NotFoundError(WatchError):
    """The address does not exist."""


class Teams(TypedDict):
    """Which Standupless team owns each repository.

    Attributes:
        default: The team id for a repository that is not listed.
        teams: Team ids by owner/name.
    """

    default: str
    teams: dict[str, str]


class Repository(TypedDict):
    """The fields of a GitHub repository the scan reads.

    Attributes:
        full_name: The owner/name.
        default_branch: The default branch.
        archived: Whether it is archived.
    """

    full_name: str
    default_branch: str
    archived: bool


class TreeEntry(TypedDict):
    """One entry of a git tree.

    Attributes:
        path: The path inside the repository.
        type: blob, tree or commit.
    """

    path: str
    type: str


class Tree(TypedDict):
    """A recursive git tree.

    Attributes:
        sha: The commit or tree id.
        tree: Its entries.
        truncated: Whether GitHub left entries out.
    """

    sha: str
    tree: list[TreeEntry]
    truncated: bool


class Issue(TypedDict):
    """The fields of a Standupless issue the scan reads.

    Attributes:
        key: The key, such as PLAT-1.
        body: The description, or None.
        completed_at: When it was done, or None. A cancelled issue has None.
    """

    key: str
    body: str | None
    completed_at: str | None


class IssuePage(TypedDict):
    """One page of Standupless issues.

    Attributes:
        issues: The issues, which can be none although more pages follow.
        next_cursor: Where the next page starts, or None on the last one.
    """

    issues: list[Issue]
    next_cursor: str | None


class TicketPayload(TypedDict):
    """The body of a create issue call.

    Attributes:
        team_id: The team that receives it.
        title: The title.
        body: The Markdown body.
        priority: The priority.
        triage: Whether it waits in triage.
    """

    team_id: str
    title: str
    body: str
    priority: str
    triage: bool


class Source(Protocol):
    """Reads lockfiles from the organisation's repositories."""

    def repositories(self) -> list[Repository]:
        """List the repositories to scan.

        Returns:
            The repositories that are not archived.

        Raises:
            WatchError: The listing failed.
        """
        ...

    def lockfiles(self, repository: str, branch: str) -> dict[str, str] | None:
        """Read the lockfiles on one branch.

        Args:
            repository: The repository as owner/name.
            branch: The branch.

        Returns:
            Contents by path, or None when the branch does not exist.

        Raises:
            WatchError: A read failed.
        """
        ...


class Tracker(Protocol):
    """Finds and files tickets."""

    def find(self, marker: str) -> str | None:
        """Find the ticket carrying a marker.

        Args:
            marker: The marker text.

        Returns:
            The ticket's key, or None.

        Raises:
            WatchError: The search failed.
        """
        ...

    def file(self, ticket: TicketPayload) -> str:
        """File a ticket.

        Args:
            ticket: The create issue body.

        Returns:
            The new ticket's key.

        Raises:
            WatchError: The ticket was not created.
        """
        ...


@dataclass(order=True)
class Finding:
    """One advisory in one repository.

    Attributes:
        repository: The repository as owner/name.
        advisory_id: The advisory's shown id, for sorting.
        advisory: The advisory.
        package: The affected package name.
        versions: The affected locked versions.
        places: Where they are locked, as `branch: path`.
        ticket: The ticket's key once one is known.
    """

    repository: str
    advisory_id: str
    advisory: Advisory = field(compare=False)
    package: str
    versions: set[str] = field(default_factory=set, compare=False)
    places: set[str] = field(default_factory=set, compare=False)
    ticket: str | None = field(default=None, compare=False)

    @property
    def marker(self) -> str:
        """The text that identifies this finding's ticket."""
        return f"{MARKER_PREFIX} {self.repository} {self.advisory_id} {self.package}"


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Turns a redirect into an error, because urllib would send the key on to its target."""

    def redirect_request(  # noqa: PLR0913, PLR0917
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> None:
        """Follow nothing, which makes urllib raise the redirect as an HTTP error.

        Args:
            req: The request.
            fp: The answer's body.
            code: The HTTP status.
            msg: The status text.
            headers: The answer's headers.
            newurl: Where it points.
        """


OPENER = urllib.request.build_opener(RefuseRedirects)


def send(url: str, headers: Mapping[str, str], payload: TicketPayload | None = None) -> bytes:
    """Send one request.

    Args:
        url: The address.
        headers: The request headers.
        payload: A JSON body to POST, or None for a GET.

    Returns:
        The response body.

    Raises:
        NotFoundError: The address does not exist.
        WatchError: The request failed in any other way.
    """
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, headers=dict(headers))  # noqa: S310
    path = urllib.parse.urlsplit(url).path
    try:
        with OPENER.open(request, timeout=30) as response:
            return bytes(response.read())
    except urllib.error.HTTPError as error:
        message = f"{path} answered HTTP {error.code}"
        if error.code == HTTP_NOT_FOUND:
            raise NotFoundError(message) from error
        raise WatchError(message) from error
    except (OSError, http.client.HTTPException) as error:
        message = f"{path} failed: {error}"
        raise WatchError(message) from error


@dataclass(frozen=True)
class GitHubSource:
    """Reads public repositories through the GitHub REST API.

    Attributes:
        organisation: The organisation to scan.
        token: A token that only needs to read public repositories.
    """

    organisation: str
    token: str

    def repositories(self) -> list[Repository]:
        """List the organisation's public repositories.

        Returns:
            The repositories that are not archived, by name.

        Raises:
            WatchError: The listing failed, was empty or never ended.
        """
        found: list[Repository] = []
        for page in range(1, MAX_PAGES + 1):
            path = f"orgs/{self.organisation}/repos?type=public&per_page={PAGE_SIZE}&page={page}"
            items = cast("list[Repository]", json.loads(self._get(path)))
            found.extend(items)
            if len(items) < PAGE_SIZE:
                break
        else:
            message = f"{self.organisation} has more than {MAX_PAGES} pages of repositories"
            raise WatchError(message)
        if not found:
            message = f"{self.organisation} lists no public repositories"
            raise WatchError(message)
        return sorted(
            (item for item in found if not item["archived"]),
            key=lambda item: item["full_name"],
        )

    def lockfiles(self, repository: str, branch: str) -> dict[str, str] | None:
        """Read the lockfiles on one branch.

        Args:
            repository: The repository as owner/name.
            branch: The branch.

        Returns:
            Contents by path, or None when the branch does not exist.

        Raises:
            WatchError: A read failed or the file listing was incomplete.
        """
        try:
            raw = self._get(f"repos/{repository}/git/trees/{branch}?recursive=1")
        except NotFoundError:
            return None
        tree = cast("Tree", json.loads(raw))
        if tree["truncated"]:
            message = f"{repository} has too many files for one listing"
            raise WatchError(message)
        return {
            entry["path"]: self._get(
                f"repos/{repository}/contents/{urllib.parse.quote(entry['path'])}?ref={branch}",
                accept="application/vnd.github.raw+json",
            ).decode()
            for entry in tree["tree"]
            if entry["type"] == "blob" and is_lockfile(entry["path"])
        }

    def _get(self, path: str, accept: str = "application/vnd.github+json") -> bytes:
        """Read one API path.

        Args:
            path: The path after the API root.
            accept: The media type to ask for.

        Returns:
            The response body.

        Raises:
            WatchError: The request failed.
        """
        headers = {"Authorization": f"Bearer {self.token}", "Accept": accept}
        return send(f"{GITHUB_API}/{path}", headers)


@dataclass(frozen=True)
class StanduplessTracker:
    """Finds and files tickets through the Standupless API.

    Attributes:
        api_url: The API origin.
        workspace_id: The workspace.
        api_key: A key that can read and create issues.
    """

    api_url: str
    workspace_id: str
    api_key: str = field(repr=False)

    def find(self, marker: str) -> str | None:
        """Find the ticket carrying a marker, in any team, that is not completed.

        Args:
            marker: The marker text.

        Returns:
            The ticket's key, or None.

        Raises:
            WatchError: The search failed, did not end or gave an unexpected answer.
        """
        query = {
            "content": marker,
            "include_archived": "true",
            "include_triage": "true",
            "limit": str(PAGE_SIZE),
        }
        for _ in range(MAX_PAGES):
            answer = send(f"{self._issues}?{urllib.parse.urlencode(query)}", self._headers)
            try:
                page = cast("IssuePage", json.loads(answer))
                for issue in page["issues"]:
                    if f"`{marker}`" in (issue["body"] or "") and not issue["completed_at"]:
                        return issue["key"]
                cursor = page["next_cursor"]
            except (KeyError, TypeError, ValueError) as error:
                message = f"the ticket search gave an unexpected answer: {error!r}"
                raise WatchError(message) from error
            if cursor is None:
                return None
            query["cursor"] = cursor
        message = f"the ticket search did not end after {MAX_PAGES} pages"
        raise WatchError(message)

    def file(self, ticket: TicketPayload) -> str:
        """File a ticket.

        Args:
            ticket: The create issue body.

        Returns:
            The new ticket's key.

        Raises:
            WatchError: The ticket was not created, or the answer does not name it.
        """
        answer = send(self._issues, self._headers, ticket)
        try:
            return cast("Issue", json.loads(answer))["key"]
        except (KeyError, TypeError, ValueError) as error:
            message = f"creating the ticket gave an unexpected answer: {error!r}"
            raise WatchError(message) from error

    @property
    def _issues(self) -> str:
        """The address of the workspace's issues."""
        return f"{self.api_url.rstrip('/')}/api/workspaces/{self.workspace_id}/issues"

    @property
    def _headers(self) -> dict[str, str]:
        """The headers of every call."""
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }


def scan(
    source: Source, lookup: Callable[[set[Package]], dict[Package, list[Advisory]]]
) -> tuple[list[Finding], list[str]]:
    """Find every advisory on the long-lived branches.

    Args:
        source: Reads the repositories.
        lookup: Finds the advisories of a set of packages.

    Returns:
        The findings, and one sentence for each repository that could not be read.

    Raises:
        OsvError: The advisory database could not be read.
        WatchError: The repositories could not be listed.
    """
    places: dict[Package, set[tuple[str, str]]] = {}
    problems: list[str] = []
    for repository in source.repositories():
        name = repository["full_name"]
        for branch in dict.fromkeys((repository["default_branch"], STAGING)):
            try:
                files = source.lockfiles(name, branch)
                if files is None and branch == repository["default_branch"]:
                    problems.append(f"{name}: the branch {branch} does not exist.")
                for path, text in (files or {}).items():
                    for package in read_packages(path, text):
                        places.setdefault(package, set()).add((name, f"{branch}: {path}"))
            except (WatchError, LockfileError) as error:
                problems.append(f"{name} on {branch}: {error}")
    findings: dict[str, Finding] = {}
    for package, advisories in lookup(set(places)).items():
        for advisory in advisories:
            for name, place in places[package]:
                candidate = Finding(name, advisory.id, advisory, package.name)
                finding = findings.setdefault(candidate.marker, candidate)
                finding.versions.add(package.version)
                finding.places.add(place)
    return sorted(findings.values()), problems


def quote(text: str) -> str:
    """Show text from an advisory as one line of inline code.

    Anybody can publish an advisory and agents read the tickets, so its text must not become
    headings, mentions, links or a second marker.

    Args:
        text: The text.

    Returns:
        The Markdown.
    """
    line = " ".join(text.replace("`", " ").split())
    return f"`{line.replace(MARKER_PREFIX, 'advisory watch')}`"


def build_ticket(finding: Finding, team_id: str) -> TicketPayload:
    """Write the ticket for one finding.

    Args:
        finding: The finding.
        team_id: The team that receives it.

    Returns:
        The create issue body.
    """
    advisory = finding.advisory
    versions = ", ".join(sorted(finding.versions))
    title = f"Fix {advisory.id} in {finding.package} {versions} ({finding.repository})"
    lines = [
        "## Problem",
        f"`{finding.package}` {versions} in `{finding.repository}` has a known advisory.",
        "",
        f"- Advisory: [{advisory.id}](https://osv.dev/vulnerability/{advisory.id})",
        f"- Other ids: {', '.join(map(quote, sorted(advisory.aliases - {advisory.id}))) or 'none'}",
        f"- Severity: {advisory.severity.lower()}",
        f"- Summary: {quote(advisory.summary) if advisory.summary else 'none given'}",
        f"- First fixed in: {', '.join(map(quote, advisory.fixed)) or 'no fix published'}",
        "- Locked in:",
        *(f"  - `{place}`" for place in sorted(finding.places)),
        "",
        "## Done when",
        (
            "No lockfile on a long-lived branch pins an affected version, or this ticket is "
            "cancelled with the reason the advisory does not apply."
        ),
        "",
        f"`{finding.marker}`",
    ]
    return TicketPayload(
        team_id=team_id,
        title=title[:TITLE_LIMIT],
        body="\n".join(lines),
        priority="high" if advisory.serious else "medium",
        triage=True,
    )


def file_tickets(findings: Sequence[Finding], tracker: Tracker, teams: Teams) -> list[str]:
    """Give every finding a ticket, reusing the one it already has.

    Args:
        findings: The findings, whose `ticket` is filled in.
        tracker: Finds and files the tickets.
        teams: The team of each repository.

    Returns:
        One sentence for each finding that was left without a ticket by a failure.
    """
    problems: list[str] = []
    filed = 0
    for finding in findings:
        try:
            finding.ticket = tracker.find(finding.marker)
            if finding.ticket is None and filed < MAX_NEW_TICKETS:
                team_id = teams["teams"].get(finding.repository, teams["default"])
                finding.ticket = tracker.file(build_ticket(finding, team_id))
                filed += 1
        except WatchError as error:
            problems.append(f"No ticket for {finding.marker}: {error}")
    return problems


def render(findings: Sequence[Finding], problems: Sequence[str]) -> str:
    """Write the job summary.

    Args:
        findings: Every advisory found.
        problems: What could not be read or filed.

    Returns:
        The Markdown.
    """
    lines = ["## Advisories on long-lived branches", "", NOT_COVERED, ""]
    if findings:
        lines += [
            "| Repository | Advisory | Severity | Package | Fixed in | Locked in | Ticket |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        lines += [
            f"| {finding.repository} "
            f"| [{finding.advisory_id}](https://osv.dev/vulnerability/{finding.advisory_id}) "
            f"| {finding.advisory.severity.lower()} "
            f"| {finding.package} {', '.join(sorted(finding.versions))} "
            f"| {', '.join(map(quote, finding.advisory.fixed)) or 'no fix'} "
            f"| {'<br>'.join(sorted(finding.places))} "
            f"| {finding.ticket or '**none**'} |"
            for finding in findings
        ]
    else:
        lines.append("None found in the lockfiles that were read.")
    if problems:
        lines += ["", "### Not completed", "", *(f"- {problem}" for problem in problems)]
    return "\n".join(lines) + "\n"


def watch(
    source: Source,
    tracker: Tracker | None,
    teams: Teams,
    lookup: Callable[[set[Package]], dict[Package, list[Advisory]]] = find_advisories,
) -> tuple[int, str]:
    """Scan, file the tickets and write the summary.

    Args:
        source: Reads the repositories.
        tracker: Files the tickets, or None without an API key.
        teams: The team of each repository.
        lookup: Finds the advisories of a set of packages.

    Returns:
        The exit status and the summary.
    """
    try:
        findings, problems = scan(source, lookup)
    except (WatchError, OsvError) as error:
        return 2, render([], [str(error)])
    if tracker is not None:
        problems += file_tickets(findings, tracker, teams)
    summary = render(findings, problems)
    if problems:
        return 2, summary
    return int(any(finding.ticket is None for finding in findings)), summary


def main(argv: Sequence[str] | None = None) -> int:
    """Run the scan, reading GH_TOKEN and the optional STANDUPLESS_API_KEY.

    Args:
        argv: The arguments after the program name, or None for sys.argv.

    Returns:
        0 when every advisory has a ticket, 1 when one has none, 2 when the scan or filing
        could not be completed.
    """
    parser = argparse.ArgumentParser(description="Report advisories on long-lived branches.")
    parser.add_argument("--organisation", required=True)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--workspace-id", required=True)
    namespace = parser.parse_args(argv)
    api_key = os.environ.get("STANDUPLESS_API_KEY", "")
    tracker = (
        StanduplessTracker(
            cast("str", namespace.api_url), cast("str", namespace.workspace_id), api_key
        )
        if api_key
        else None
    )
    source = GitHubSource(cast("str", namespace.organisation), os.environ.get("GH_TOKEN", ""))
    teams = cast("Teams", json.loads(TEAMS_FILE.read_text()))
    status, summary = watch(source, tracker, teams)
    print(summary)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a") as handle:
            handle.write(summary)
    if tracker is None:
        print("::warning title=Advisory watch::No Standupless API key, so no ticket was filed.")
    if status:
        print("::error title=Advisory watch::An advisory has no ticket or the scan is incomplete.")
    return status


if __name__ == "__main__":
    sys.exit(main())
