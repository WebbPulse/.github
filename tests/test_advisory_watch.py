"""PLAT-1107: tools/advisories finds and files advisories on the long-lived branches."""

from __future__ import annotations

import io
import json
import sys
import threading
import urllib.error
import urllib.request
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "advisories"))

import advisory_watch  # noqa: E402
import osv  # noqa: E402
from advisory_watch import (  # noqa: E402
    MAX_NEW_TICKETS,
    GitHubSource,
    StanduplessTracker,
    WatchError,
    watch,
)
from lockfiles import LockfileError, Package, read_packages  # noqa: E402
from osv import Advisory, OsvError, find_advisories, request_json  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Callable

    from advisory_watch import Repository, Teams, TicketPayload

WORKFLOW = ROOT / ".github" / "workflows" / "advisory-watch.yml"
TEAMS: Teams = {"default": "plat", "teams": {"WebbPulse/App": "app"}}
GLOB = Package("npm", "glob", "15.0.12")
GLOB_ADVISORY = Advisory(
    "GHSA-aaaa", frozenset({"GHSA-aaaa", "CVE-1"}), "HIGH", "Bad glob", ("15.0.14",)
)
NPM_LOCK = json.dumps(
    {
        "lockfileVersion": 3,
        "packages": {
            "": {"name": "app", "version": "1.0.0"},
            "packages/ui": {"version": "1.0.0"},
            "node_modules/ui": {"resolved": "packages/ui", "link": True},
            "node_modules/glob": {
                "version": "15.0.12",
                "resolved": "https://registry.npmjs.org/glob/-/glob-15.0.12.tgz",
            },
            "node_modules/a/node_modules/@scope/b": {"version": "2.0.0"},
            "node_modules/alias": {"name": "real", "version": "3.0.0"},
            "node_modules/@webbpulse/ui": {"version": "4.0.0"},
            "node_modules/own": {
                "version": "5.0.0",
                "resolved": "https://webbpulse.example/npm/own-5.0.0.tgz",
            },
        },
    }
)
UV_LOCK = """
version = 1

[[package]]
name = "pillow"
version = "13.0.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "webbpulse"
version = "1.0.0"
source = { registry = "https://webbpulse.example/pypi/simple/" }

[[package]]
name = "app"
version = "0.1.0"
source = { virtual = "." }
"""
PNPM_LOCK = """---
lockfileVersion: '9.0'

packages:

  pnpm@11.0.0:
    resolution: {integrity: sha512-a}

---
lockfileVersion: '9.0'

importers:

  .:
    dependencies:
      glob:
        version: 15.0.12

packages:

  '@scope/b@2.0.0':
    resolution: {integrity: sha512-b}

  '@webbpulse/ui@4.0.0':
    resolution: {integrity: sha512-c}

  glob@15.0.12:
    resolution: {integrity: sha512-d}

snapshots:

  unused@9.9.9(glob@15.0.12):
    dependencies:
      glob: 15.0.12
"""


class FakeSource:
    """Repositories held in memory."""

    def __init__(self, files: dict[str, dict[str, dict[str, str]]]) -> None:
        """Hold the repositories.

        Args:
            files: Lockfile contents by repository, branch and path.
        """
        self.files = files

    def repositories(self) -> list[Repository]:
        """List the repositories.

        Returns:
            Each one, with main as its default branch.
        """
        return [
            {"full_name": name, "default_branch": "main", "archived": False} for name in self.files
        ]

    def lockfiles(self, repository: str, branch: str) -> dict[str, str] | None:
        """Read one branch.

        Args:
            repository: The repository.
            branch: The branch.

        Returns:
            Its lockfiles, or None when it has no such branch.

        Raises:
            WatchError: The repository is called Broken.
        """
        if repository.endswith("Broken"):
            message = "HTTP 500"
            raise WatchError(message)
        return self.files[repository].get(branch)


class FakeTracker:
    """Tickets held in memory."""

    def __init__(self, *, refuse: bool = False) -> None:
        """Start with no tickets.

        Args:
            refuse: Whether filing fails.
        """
        self.tickets: list[TicketPayload] = []
        self.refuse = refuse

    def find(self, marker: str) -> str | None:
        """Find a ticket by marker.

        Args:
            marker: The marker.

        Returns:
            Its key, or None.
        """
        bodies = [ticket["body"] for ticket in self.tickets]
        return next((f"T-{n}" for n, body in enumerate(bodies) if marker in body), None)

    def file(self, ticket: TicketPayload) -> str:
        """File a ticket.

        Args:
            ticket: The ticket.

        Returns:
            Its key.

        Raises:
            WatchError: This tracker refuses.
        """
        if self.refuse:
            message = "HTTP 403"
            raise WatchError(message)
        self.tickets.append(ticket)
        return f"T-{len(self.tickets) - 1}"


def lookup(packages: set[Package]) -> dict[Package, list[Advisory]]:
    """Report the glob advisory when glob is locked.

    Args:
        packages: The locked packages.

    Returns:
        The advisories.
    """
    return {GLOB: [GLOB_ADVISORY]} if GLOB in packages else {}


def affected(name: str = "WebbPulse/App") -> FakeSource:
    """Build a source with the advisory on both branches of one repository.

    Args:
        name: The repository.

    Returns:
        The source.
    """
    files = {"web/package-lock.json": NPM_LOCK}
    return FakeSource({name: {"main": files, "staging": files}})


@pytest.mark.parametrize(
    ("path", "text", "expected"),
    [
        (
            "web/package-lock.json",
            NPM_LOCK,
            {GLOB, Package("npm", "@scope/b", "2.0.0"), Package("npm", "real", "3.0.0")},
        ),
        ("uv.lock", UV_LOCK, {Package("PyPI", "pillow", "13.0.0")}),
        (
            "pnpm-lock.yaml",
            PNPM_LOCK,
            {GLOB, Package("npm", "@scope/b", "2.0.0"), Package("npm", "pnpm", "11.0.0")},
        ),
    ],
)
def test_reads_only_public_packages(path: str, text: str, expected: set[Package]) -> None:
    """Every format yields its public packages and leaves ours out."""
    assert read_packages(path, text) == expected


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("package-lock.json", "{"),
        ("package-lock.json", '{"lockfileVersion": 1, "dependencies": {}}'),
        ("uv.lock", ""),
        ("pnpm-lock.yaml", "lockfileVersion: '6.0'"),
        ("poetry.lock", ""),
    ],
)
def test_an_unreadable_lockfile_is_an_error(path: str, text: str) -> None:
    """A lockfile that cannot be read never passes as an empty one."""
    with pytest.raises(LockfileError):
        read_packages(path, text)


def osv_server(
    records: dict[str, object], pages: list[list[dict[str, object]]]
) -> Callable[[str, object | None], object]:
    """Build an OSV transport.

    Args:
        records: Advisory records by id.
        pages: The results of each batch query in turn.

    Returns:
        The transport.
    """
    remaining = iter(pages)

    def transport(url: str, payload: object | None = None) -> object:
        """Answer one request.

        Args:
            url: The address.
            payload: The query, for a batch.

        Returns:
            The results or the record.
        """
        if payload is None:
            return records[url.rpartition("/")[2]]
        return {"results": next(remaining)}

    return transport


def test_two_records_of_one_problem_are_one_advisory() -> None:
    """Records sharing an alias join under GitHub's id, across result pages."""
    affected_block = [
        {
            "package": {"ecosystem": "PyPI", "name": "Pillow"},
            "ranges": [
                {"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "13.0.1"}]},
                {"type": "GIT", "events": [{"fixed": "abc"}]},
            ],
        }
    ]
    records: dict[str, object] = {
        "PYSEC-1": {"id": "PYSEC-1", "aliases": ["CVE-1"], "affected": affected_block},
        "GHSA-1": {
            "id": "GHSA-1",
            "aliases": ["CVE-1"],
            "summary": "Bad",
            "database_specific": {"severity": "CRITICAL"},
        },
        "GHSA-2": {"id": "GHSA-2", "withdrawn": "2027-01-01T00:00:00Z"},
    }
    pages: list[list[dict[str, object]]] = [
        [{"vulns": [{"id": "PYSEC-1"}], "next_page_token": "more"}],
        [{"vulns": [{"id": "GHSA-1"}, {"id": "GHSA-2"}]}],
    ]
    pillow = Package("PyPI", "pillow", "13.0.0")
    [advisory] = find_advisories([pillow], osv_server(records, pages))[pillow]
    assert advisory.id == "GHSA-1"
    assert advisory.aliases == {"GHSA-1", "PYSEC-1", "CVE-1"}
    assert advisory.fixed == ("13.0.1",)
    assert advisory.serious


def test_a_short_osv_answer_is_an_error() -> None:
    """A missing result is never read as no advisory."""
    with pytest.raises(OsvError):
        find_advisories([GLOB], osv_server({}, [[]]))


@pytest.mark.parametrize(("code", "calls"), [(503, osv.ATTEMPTS), (400, 1)])
def test_osv_outages_are_retried_then_fail(
    monkeypatch: pytest.MonkeyPatch, code: int, calls: int
) -> None:
    """A server error is tried again and a refusal is not; both end as errors."""
    seen: list[str] = []

    def refuse(request: urllib.request.Request, timeout: int) -> io.BytesIO:
        """Answer with the error.

        Args:
            request: The request.
            timeout: The timeout.

        Raises:
            urllib.error.HTTPError: Always.
        """
        del timeout
        seen.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, code, "no", Message(), None)

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(OsvError):
        request_json("https://osv.example/v1", pause=lambda _: None)
    assert len(seen) == calls


def test_files_one_ticket_for_both_branches_and_not_twice() -> None:
    """The owning team gets one ticket, and the next scan reuses it."""
    tracker = FakeTracker()
    status, _ = watch(affected(), tracker, TEAMS, lookup)
    assert status == 0
    [ticket] = tracker.tickets
    assert ticket["team_id"] == "app"
    assert ticket["priority"] == "high"
    assert ticket["triage"] is True
    assert "main: web/package-lock.json" in ticket["body"]
    assert "staging: web/package-lock.json" in ticket["body"]
    status, summary = watch(affected(), tracker, TEAMS, lookup)
    assert (status, len(tracker.tickets)) == (0, 1)
    assert "T-0" in summary


def test_an_unlisted_repository_goes_to_the_default_team() -> None:
    """A new repository's advisories still reach somebody."""
    tracker = FakeTracker()
    watch(affected("WebbPulse/New"), tracker, TEAMS, lookup)
    assert tracker.tickets[0]["team_id"] == "plat"


def test_without_a_key_the_run_fails_and_lists_every_advisory() -> None:
    """Nothing can be filed, so the summary carries it and the run is red."""
    status, summary = watch(affected(), None, TEAMS, lookup)
    assert status == 1
    assert "GHSA-aaaa" in summary
    assert "**none**" in summary


def test_a_clean_scan_passes_without_a_key() -> None:
    """With no advisory there is nothing to file."""
    status, summary = watch(FakeSource({"WebbPulse/App": {"main": {}}}), None, TEAMS, lookup)
    assert status == 0
    assert "None found" in summary


def test_one_unreadable_repository_does_not_hide_the_others() -> None:
    """The rest is still filed, and the run fails naming what was not read."""
    source = affected()
    source.files["WebbPulse/Broken"] = {}
    tracker = FakeTracker()
    status, summary = watch(source, tracker, TEAMS, lookup)
    assert status == 2
    assert len(tracker.tickets) == 1
    assert "WebbPulse/Broken on main: HTTP 500" in summary


def test_an_unreadable_lockfile_fails_the_scan() -> None:
    """A lockfile the reader does not understand is reported."""
    source = FakeSource({"WebbPulse/App": {"main": {"uv.lock": "version = "}}})
    status, summary = watch(source, FakeTracker(), TEAMS, lookup)
    assert status == 2
    assert "uv.lock could not be read" in summary


def test_an_osv_outage_fails_the_scan() -> None:
    """An outage is not a clean result."""

    def outage(packages: set[Package]) -> dict[Package, list[Advisory]]:
        """Fail the lookup.

        Args:
            packages: The locked packages.

        Raises:
            OsvError: Always.
        """
        raise OsvError(str(len(packages)))

    assert watch(affected(), FakeTracker(), TEAMS, outage)[0] == 2


def test_a_refused_ticket_fails_the_scan() -> None:
    """An advisory the tracker would not take is named."""
    status, summary = watch(affected(), FakeTracker(refuse=True), TEAMS, lookup)
    assert status == 2
    assert "No ticket for advisory-watch WebbPulse/App GHSA-aaaa glob" in summary


def test_one_run_files_a_limited_number_of_tickets() -> None:
    """A flood is spread over runs, and the run stays red until all are filed."""
    files = {"package-lock.json": NPM_LOCK}
    count = MAX_NEW_TICKETS + 1
    source = FakeSource({f"WebbPulse/R{n}": {"main": files} for n in range(count)})
    tracker = FakeTracker()
    assert watch(source, tracker, TEAMS, lookup)[0] == 1
    assert len(tracker.tickets) == MAX_NEW_TICKETS
    assert watch(source, tracker, TEAMS, lookup)[0] == 0
    assert len(tracker.tickets) == count


def serve(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, object]
) -> list[urllib.request.Request]:
    """Answer requests from a table, with 404 for the rest.

    Args:
        monkeypatch: Replaces the opener.
        answers: JSON answers, or raw text, by a part of the address.

    Returns:
        The requests, filled in as they arrive.
    """
    requests: list[urllib.request.Request] = []

    def open_url(request: urllib.request.Request, timeout: int) -> io.BytesIO:
        """Answer one request.

        Args:
            request: The request.
            timeout: The timeout.

        Returns:
            The body.

        Raises:
            urllib.error.HTTPError: No answer matches.
        """
        del timeout
        requests.append(request)
        for part, answer in answers.items():
            if part in request.full_url:
                text = answer if isinstance(answer, str) else json.dumps(answer)
                return io.BytesIO(text.encode())
        raise urllib.error.HTTPError(request.full_url, 404, "no", Message(), None)

    monkeypatch.setattr(advisory_watch.OPENER, "open", open_url)
    return requests


def test_reads_lockfiles_from_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only lockfiles are fetched, and a missing branch is not an error."""
    tree = [
        {"path": "web/package-lock.json", "type": "blob"},
        {"path": "web/package.json", "type": "blob"},
    ]
    serve(
        monkeypatch,
        {
            "git/trees/main": {"sha": "a", "tree": tree, "truncated": False},
            "contents/web/package-lock.json?ref=main": NPM_LOCK,
        },
    )
    source = GitHubSource("WebbPulse", "t")
    assert source.lockfiles("WebbPulse/App", "main") == {"web/package-lock.json": NPM_LOCK}
    assert source.lockfiles("WebbPulse/App", "staging") is None


def test_an_incomplete_file_listing_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A truncated tree could hide a lockfile."""
    serve(monkeypatch, {"git/trees": {"sha": "a", "tree": [], "truncated": True}})
    with pytest.raises(WatchError):
        GitHubSource("WebbPulse", "t").lockfiles("WebbPulse/App", "main")


def test_an_empty_repository_listing_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scanning nothing must not look clean."""
    serve(monkeypatch, {"orgs/": []})
    with pytest.raises(WatchError):
        GitHubSource("WebbPulse", "t").repositories()


MARKER = "advisory-watch WebbPulse/App GHSA-aaaa foo"
TRACKER = StanduplessTracker("https://api.example", "w", "key")


def issue(
    key: str, *, marker: str = MARKER, completed_at: str | None = None, in_triage: bool = True
) -> dict[str, object]:
    """Build an issue the way the Standupless API answers it.

    Args:
        key: Its key.
        marker: The marker in its description.
        completed_at: When it was done.
        in_triage: Whether it waits in triage.

    Returns:
        The fields that matter here, with their real names.
    """
    return {
        "id": "01M",
        "key": key,
        "title": "Fix it",
        "body": f"## Problem\n\n`{marker}`",
        "completed_at": completed_at,
        "cancelled_at": None,
        "in_triage": in_triage,
    }


def page(*issues: dict[str, object], cursor: str | None = None) -> dict[str, object]:
    """Build one page the way the Standupless API answers it.

    Args:
        issues: The issues.
        cursor: Where the next page starts.

    Returns:
        The page.
    """
    return {"issues": list(issues), "next_cursor": cursor, "synced_at": "x", "total": None}


@pytest.mark.parametrize(
    ("issues", "expected"),
    [
        ([], None),
        ([issue("APP-1", completed_at="2027-01-01T00:00:00Z")], None),
        ([issue("APP-2")], "APP-2"),
        ([issue("APP-3", marker=f"{MARKER}-bar")], None),
        ([issue("APP-3", marker=f"{MARKER}-bar"), issue("APP-4")], "APP-4"),
        ([{**issue("APP-5"), "body": None}], None),
    ],
)
def test_finds_only_an_open_ticket_with_the_exact_marker(
    monkeypatch: pytest.MonkeyPatch, issues: list[dict[str, object]], expected: str | None
) -> None:
    """A done ticket, or one for a package whose name starts the same, does not count."""
    serve(monkeypatch, {"/issues?": page(*issues)})
    assert TRACKER.find(MARKER) == expected


def test_the_ticket_search_includes_triage(monkeypatch: pytest.MonkeyPatch) -> None:
    """The API leaves triage out unless asked, and every ticket is filed there."""

    def open_url(request: urllib.request.Request, timeout: int) -> io.BytesIO:
        """Answer like the API, which hides triage by default.

        Args:
            request: The request.
            timeout: The timeout.

        Returns:
            The page.
        """
        del timeout
        shown = [issue("APP-1")] if "include_triage=true" in request.full_url else []
        return io.BytesIO(json.dumps(page(*shown)).encode())

    monkeypatch.setattr(advisory_watch.OPENER, "open", open_url)
    assert TRACKER.find(MARKER) == "APP-1"


def test_the_ticket_search_follows_an_empty_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bounded read can answer nothing and still have more to read."""
    requests = serve(
        monkeypatch, {"cursor=next": page(issue("APP-9")), "/issues?": page(cursor="next")}
    )
    assert TRACKER.find(MARKER) == "APP-9"
    assert len(requests) == 2


def test_a_ticket_search_that_never_ends_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Giving up must not read as no ticket."""
    serve(monkeypatch, {"/issues?": page(cursor="again")})
    with pytest.raises(WatchError, match="did not end"):
        TRACKER.find(MARKER)


@pytest.mark.parametrize(
    "answer",
    ["<html>", "[]", '{"issues": []}', '{"issues": [{"issue_key": "A-1"}], "next_cursor": null}'],
)
def test_an_unexpected_search_answer_still_gets_a_summary(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """The run fails and names the advisory instead of crashing or filing a duplicate."""
    requests = serve(monkeypatch, {"/issues": answer})
    status, summary = watch(affected(), TRACKER, TEAMS, lookup)
    assert status == 2
    assert "unexpected answer" in summary
    assert "GHSA-aaaa" in summary
    assert all(request.data is None for request in requests)


def test_files_a_ticket_through_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """The created issue's key ends up in the summary."""
    requests = serve(monkeypatch, {"/issues?": page(), "/issues": issue("APP-7")})
    status, summary = watch(affected(), TRACKER, TEAMS, lookup)
    assert status == 0
    assert "APP-7" in summary
    assert isinstance(requests[-1].data, bytes)
    assert json.loads(requests[-1].data)["triage"] is True


def test_a_created_ticket_without_a_key_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan does not claim a ticket it cannot name."""
    serve(monkeypatch, {"/issues?": page(), "/issues": {"id": "01M"}})
    status, summary = watch(affected(), TRACKER, TEAMS, lookup)
    assert status == 2
    assert "creating the ticket gave an unexpected answer" in summary


def test_the_key_does_not_follow_a_redirect() -> None:
    """Another host must never receive the key."""
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        """Redirects every request back to the same server."""

        def do_GET(self) -> None:
            """Answer with a redirect."""
            hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def log_message(self, *_: object) -> None:
            """Log nothing."""

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        address = f"http://127.0.0.1:{server.server_port}"
        with pytest.raises(WatchError, match="HTTP 302"):
            StanduplessTracker(address, "w", "key").find(MARKER)
    finally:
        server.shutdown()
        server.server_close()
    assert len(hits) == 1


def test_advisory_text_cannot_shape_the_ticket() -> None:
    """Published text stays one line of inline code."""
    text = "Bad`\n## Done when\n@someone `advisory-watch x`"
    hostile = Advisory("GHSA-aaaa", frozenset({"GHSA-aaaa"}), "HIGH", text, ("15.0.14",))
    tracker = FakeTracker()
    watch(affected(), tracker, TEAMS, lambda _: {GLOB: [hostile]})
    body = tracker.tickets[0]["body"]
    assert "- Summary: `Bad ## Done when @someone advisory watch x`" in body.splitlines()
    assert body.splitlines().count("## Done when") == 1


@pytest.mark.parametrize(
    "summary",
    [
        "advisory-watch WebbPulse/App GHSA-bbbb glob",
        "advisory-\nwatch WebbPulse/App GHSA-bbbb glob",
        "advisory-advisory-watchwatch WebbPulse/App GHSA-bbbb glob",
    ],
)
def test_an_advisory_cannot_claim_the_ticket_of_another(
    monkeypatch: pytest.MonkeyPatch, summary: str
) -> None:
    """A summary written like a marker does not hide the advisory it names."""
    hostile = Advisory("GHSA-aaaa", frozenset({"GHSA-aaaa"}), "HIGH", summary, ("15.0.14",))
    tracker = FakeTracker()
    watch(affected(), tracker, TEAMS, lambda _: {GLOB: [hostile]})
    filed = {**issue("APP-1"), "body": tracker.tickets[0]["body"]}
    serve(monkeypatch, {"/issues?": page(filed)})
    assert TRACKER.find("advisory-watch WebbPulse/App GHSA-aaaa glob") == "APP-1"
    assert TRACKER.find("advisory-watch WebbPulse/App GHSA-bbbb glob") is None


def test_the_key_stays_out_of_the_tracker_repr() -> None:
    """A traceback that prints the tracker does not print the key."""
    assert "s3cret" not in repr(StanduplessTracker("https://api.example", "w", "s3cret"))


def test_teams_cover_every_released_product() -> None:
    """Each product repository has an owning team rather than the default."""
    products = json.loads((ROOT / "tools" / "auto-release" / "repos.json").read_text())
    teams = json.loads(advisory_watch.TEAMS_FILE.read_text())["teams"]
    names = {product["repository"] for product in products["repositories"]}
    assert names
    assert names <= set(teams)


def test_the_workflow_only_reads_and_gates_nothing() -> None:
    """It runs on a schedule on main with a read-only token."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    assert set(workflow[True]) == {"schedule", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    [job] = workflow["jobs"].values()
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["permissions"] == {"contents": "read"}
    assert job["environment"] == "advisory-watch"
