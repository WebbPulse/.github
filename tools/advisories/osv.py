"""Look up known advisories for locked packages in the OSV database.

OSV carries the GitHub advisories that `npm audit` and `pnpm audit` read and the PyPI ones
that `pip-audit` reads, and it takes a name and version, so nothing has to be installed. A
lookup that cannot be completed raises: an outage must not look like a clean result.
"""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, NotRequired, Protocol, TypedDict, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from lockfiles import Package

API_URL = "https://api.osv.dev/v1"
BATCH_SIZE = 500
MAX_PAGES = 20
ATTEMPTS = 4
HTTP_TOO_MANY = 429
HTTP_SERVER_ERROR = 500
SERIOUS = frozenset({"HIGH", "CRITICAL"})
MARKER_PREFIX = "advisory-watch"


class OsvError(RuntimeError):
    """An advisory lookup that could not be completed."""


class OsvEvent(TypedDict, total=False):
    """One boundary of an affected range.

    Attributes:
        introduced: The first affected version.
        fixed: The first version that is no longer affected.
        last_affected: The last affected version, when no fix is known.
    """

    introduced: str
    fixed: str
    last_affected: str


class OsvRange(TypedDict, total=False):
    """One affected range.

    Attributes:
        type: SEMVER, ECOSYSTEM or GIT.
        events: Its boundaries.
    """

    type: str
    events: list[OsvEvent]


class OsvPackage(TypedDict, total=False):
    """The package an affected block names.

    Attributes:
        ecosystem: The OSV ecosystem.
        name: The package name.
    """

    ecosystem: str
    name: str


class OsvAffected(TypedDict, total=False):
    """One affected package of an advisory.

    Attributes:
        package: The package.
        ranges: The affected ranges.
    """

    package: OsvPackage
    ranges: list[OsvRange]


class OsvSpecific(TypedDict, total=False):
    """The database specific block of an advisory.

    Attributes:
        severity: GitHub's rating, such as HIGH.
    """

    severity: str


class OsvVulnerability(TypedDict):
    """The fields of an OSV record this tool reads.

    Attributes:
        id: The advisory id.
        aliases: Other ids for the same problem.
        summary: One line on the problem.
        withdrawn: When it was withdrawn, if it was.
        affected: The affected packages.
        database_specific: Extra fields of the source database.
    """

    id: str
    aliases: NotRequired[list[str]]
    summary: NotRequired[str]
    withdrawn: NotRequired[str]
    affected: NotRequired[list[OsvAffected]]
    database_specific: NotRequired[OsvSpecific]


class OsvMatch(TypedDict):
    """One advisory named by a batch query.

    Attributes:
        id: The advisory id.
    """

    id: str


class OsvResult(TypedDict, total=False):
    """One answer of a batch query.

    Attributes:
        vulns: The matching advisories.
        next_page_token: Present when more remain.
    """

    vulns: list[OsvMatch]
    next_page_token: str


@dataclass(frozen=True)
class Advisory:
    """One problem that affects one locked package.

    Attributes:
        id: The id to show, GitHub's where there is one.
        aliases: Every id of the problem, the shown one included.
        severity: GitHub's rating in capitals, or UNKNOWN.
        summary: One line on the problem.
        fixed: The versions that first fix it, one for each affected range.
    """

    id: str
    aliases: frozenset[str]
    severity: str
    summary: str
    fixed: tuple[str, ...]

    @property
    def serious(self) -> bool:
        """Whether the rating is high or critical."""
        return self.severity in SERIOUS


class Transport(Protocol):
    """Sends one JSON request and returns the decoded answer."""

    def __call__(self, url: str, payload: object | None = None) -> object:
        """Send the request.

        Args:
            url: The address.
            payload: The JSON body to POST, or None for a GET.

        Returns:
            The decoded JSON.

        Raises:
            OsvError: The request failed.
        """
        ...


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


def request_json(
    url: str,
    payload: object | None = None,
    pause: Callable[[float], None] = time.sleep,
) -> object:
    """Send one JSON request, trying again when the server or network fails.

    Args:
        url: The address.
        payload: The JSON body to POST, or None for a GET.
        pause: Waits between attempts; tests replace it.

    Returns:
        The decoded JSON.

    Raises:
        OsvError: The server refused the request or every attempt failed.
    """
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(  # noqa: S310
        url, data=data, headers={"Content-Type": "application/json"}
    )
    reason = ""
    for attempt in range(ATTEMPTS):
        if attempt:
            pause(5 * 2 ** (attempt - 1))
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            reason = f"HTTP {error.code}"
            if error.code != HTTP_TOO_MANY and error.code < HTTP_SERVER_ERROR:
                break
        except (OSError, http.client.HTTPException, ValueError) as error:
            reason = str(error)
    message = f"{url} failed: {reason}"
    raise OsvError(message)


def find_advisories(
    packages: Iterable[Package], transport: Transport = request_json
) -> dict[Package, list[Advisory]]:
    """Find the advisories that affect each package.

    Args:
        packages: The locked packages.
        transport: Sends the requests; tests replace it.

    Returns:
        The affected packages with their advisories, one for each distinct problem.

    Raises:
        OsvError: A lookup could not be completed.
    """
    matches: dict[Package, set[str]] = {}
    for batch in batched(sorted(set(packages)), BATCH_SIZE, strict=False):
        for package, ids in _query(batch, transport).items():
            matches.setdefault(package, set()).update(ids)
    records = {
        identifier: cast("OsvVulnerability", transport(f"{API_URL}/vulns/{identifier}"))
        for identifier in sorted(set().union(*matches.values()))
    }
    found = {
        package: merge_records(package, [records[identifier] for identifier in sorted(ids)])
        for package, ids in matches.items()
    }
    return {package: advisories for package, advisories in found.items() if advisories}


def _query(batch: tuple[Package, ...], transport: Transport) -> Mapping[Package, set[str]]:
    """Ask for the advisory ids of one batch, following every page.

    Args:
        batch: The packages.
        transport: Sends the requests.

    Returns:
        The ids for each affected package.

    Raises:
        OsvError: The answer is malformed or never ends.
    """
    found: dict[Package, set[str]] = {}
    pending = [(package, "") for package in batch]
    for _ in range(MAX_PAGES):
        queries = [
            {
                "package": {"ecosystem": package.ecosystem, "name": package.name},
                "version": package.version,
                **({"page_token": token} if token else {}),
            }
            for package, token in pending
        ]
        answer = transport(f"{API_URL}/querybatch", {"queries": queries})
        results = (
            cast("list[OsvResult] | None", answer.get("results"))
            if isinstance(answer, dict)
            else None
        )
        if results is None or len(results) != len(pending):
            message = "OSV answered without one result for each package"
            raise OsvError(message)
        following: list[tuple[Package, str]] = []
        for (package, _), result in zip(pending, results, strict=True):
            ids = {match["id"] for match in result.get("vulns", [])}
            if ids:
                found.setdefault(package, set()).update(ids)
            token = result.get("next_page_token")
            if token:
                following.append((package, token))
        if not following:
            return found
        pending = following
    message = f"OSV still had more results after {MAX_PAGES} pages"
    raise OsvError(message)


def merge_records(package: Package, records: Iterable[OsvVulnerability]) -> list[Advisory]:
    """Turn OSV records into advisories, joining the ones that share an id.

    PyPI problems are usually published twice, as a GitHub and a PYSEC record.

    Args:
        package: The affected package.
        records: The records that match it.

    Returns:
        One advisory for each problem that is not withdrawn, by id.
    """
    groups: list[tuple[set[str], list[OsvVulnerability]]] = []
    for record in records:
        if record.get("withdrawn"):
            continue
        names = {record["id"], *record.get("aliases", [])}
        members = [record]
        separate: list[tuple[set[str], list[OsvVulnerability]]] = []
        for group_names, group_members in groups:
            if group_names & names:
                names |= group_names
                members = [*group_members, *members]
            else:
                separate.append((group_names, group_members))
        groups = [*separate, (names, members)]
    return sorted(
        (_describe(package, names, members) for names, members in groups),
        key=lambda advisory: advisory.id,
    )


def _describe(package: Package, names: set[str], members: list[OsvVulnerability]) -> Advisory:
    """Describe one problem from all its records.

    Args:
        package: The affected package.
        names: Every id of the problem.
        members: Its records.

    Returns:
        The advisory.
    """
    lead = min(members, key=lambda record: (not record["id"].startswith("GHSA-"), record["id"]))
    severity = lead.get("database_specific", {}).get("severity", "UNKNOWN").upper()
    fixed = {
        event["fixed"]
        for record in members
        for affected in record.get("affected", [])
        if affected.get("package", {}).get("name", "").lower() == package.name.lower()
        for affected_range in affected.get("ranges", [])
        if affected_range.get("type") != "GIT"
        for event in affected_range.get("events", [])
        if "fixed" in event
    }
    summary = next((text for record in [lead, *members] if (text := record.get("summary"))), "")
    return Advisory(lead["id"], frozenset(names), severity, summary, tuple(sorted(fixed)))
