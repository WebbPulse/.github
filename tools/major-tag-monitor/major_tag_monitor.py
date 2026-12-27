"""Report when a moving major tag points anywhere the release workflow did not put it.

`release.yml` is the only workflow that may move `v3`. It runs on a push to main, and its
tagging job has a step that moves the major tag to the commit the run was started for. The
newest such run therefore says where the tag must be: at that run's own commit. Anything
else, whether a commit no release run tagged or an older release the tag was moved back to,
means the tag moved outside a release run.

Runs whose commit is not a release of this major, or is a prerelease, never move the tag and
are passed over. So is a run whose tag moving step has not succeeded, which covers a release
that failed or is still going. The step is read rather than the run's conclusion, because a
run can move the tag and then fail to create the GitHub release.

A release that lands between the reads looks like a mismatch for a moment, so a mismatch is
read again before it is reported. The check only samples: a tag moved and put back between
two runs is not seen.

It also reads the state of the workflows named in `WATCHED_WORKFLOWS` and reports any that is
not active, since a disabled workflow stops without a failed run. A disabled monitor cannot
run, so it cannot report itself; its own entry only catches a listing that lost it.

It reads with GET requests alone and changes nothing. What it found wrong is written to the
`report` step output, which monitor_alert.py turns into an issue.

The exit status is 0 when both checks pass, 1 when either found something wrong, and 2 when
neither did but one could not be read.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

API_URL = "https://api.github.com"
RELEASE_WORKFLOW = "release.yml"
RELEASE_BRANCH = "main"
RELEASE_EVENT = "push"
MOVE_STEP = "Move the major tag"
RELEASE_SUBJECT = re.compile(r", release (\d+)\.\d+\.\d+( \(#\d+\))?$")
MAJOR_TAG = re.compile(r"v(\d+)")
WATCHED_WORKFLOWS = (
    ".github/workflows/major-tag-monitor.yml",
    ".github/workflows/auto-release.yml",
    ".github/workflows/promote-hub.yml",
    ".github/workflows/release.yml",
    ".github/workflows/code-scanning-baseline.yml",
)
ACTIVE = "active"
MAX_TAG_DEPTH = 5
ATTEMPTS = 3
RETRY_SECONDS = 60.0

type JsonValue = (
    dict[str, JsonValue] | list[JsonValue] | str | int | float | bool | None
)


class HeadCommit(TypedDict, total=False):
    """The commit a workflow run was started for.

    Attributes:
        message: The whole commit message.
    """

    message: str


class WorkflowRun(TypedDict, total=False):
    """The fields of a workflow run this tool reads.

    Attributes:
        id: The run id.
        event: The event that started it.
        head_branch: The branch it ran on.
        head_sha: The commit it ran on.
        head_commit: That commit's details.
        html_url: The run's page.
    """

    id: int
    event: str
    head_branch: str | None
    head_sha: str
    head_commit: HeadCommit | None
    html_url: str


class Step(TypedDict, total=False):
    """One step of a job.

    Attributes:
        name: The step name.
        conclusion: The conclusion once completed, otherwise None.
    """

    name: str
    conclusion: str | None


class Job(TypedDict, total=False):
    """One job of a workflow run.

    Attributes:
        name: The job name.
        steps: Its steps.
    """

    name: str
    steps: list[Step]


class Workflow(TypedDict, total=False):
    """The fields of a workflow this tool reads.

    Attributes:
        path: The workflow file, from the repository root.
        state: `active`, or how it was disabled.
    """

    path: str
    state: str


@dataclass(frozen=True)
class Verdict:
    """The outcome of one check.

    Attributes:
        matches: True when the state is the expected one.
        title: A one-line verdict.
        summary: The verdict in Markdown, with its evidence.
    """

    matches: bool
    title: str
    summary: str


class ApiError(RuntimeError):
    """A GitHub API request failed or answered something unexpected."""


class ReleaseApi(Protocol):
    """The GitHub reads this tool makes."""

    def tag_commit(self, repository: str, tag: str) -> str | None:
        """Read the commit a tag points at.

        Args:
            repository: The repository as owner/name.
            tag: The tag name.

        Returns:
            The commit, or None when the tag does not exist.

        Raises:
            ApiError: When a request fails.
        """
        ...

    def release_runs(self, repository: str) -> list[WorkflowRun]:
        """List the newest runs of the release workflow.

        Args:
            repository: The repository as owner/name.

        Returns:
            The runs, newest first.

        Raises:
            ApiError: When the request fails.
        """
        ...

    def run_jobs(self, repository: str, run_id: int) -> list[Job]:
        """List the jobs of every attempt of one run.

        Args:
            repository: The repository as owner/name.
            run_id: The run.

        Returns:
            The jobs.

        Raises:
            ApiError: When the request fails.
        """
        ...

    def workflows(self, repository: str) -> list[Workflow]:
        """List the repository's workflows with their states.

        Args:
            repository: The repository as owner/name.

        Returns:
            The workflows.

        Raises:
            ApiError: When the request fails.
        """
        ...


class RestClient:
    """A GitHub REST client over urllib whose public methods only read."""

    def __init__(self, token: str, *, base_url: str = API_URL) -> None:
        """Keep the token and API root.

        Args:
            token: The token sent as the bearer credential.
            base_url: The API root.
        """
        self._token = token
        self._base_url = base_url.rstrip("/")

    def tag_commit(self, repository: str, tag: str) -> str | None:
        """Read the commit a tag points at, through any annotated tag objects.

        Args:
            repository: The repository as owner/name.
            tag: The tag name.

        Returns:
            The commit, or None when the tag does not exist.

        Raises:
            ApiError: When a request fails or the tag does not lead to a commit.
        """
        body = self._get(f"repos/{repository}/git/ref/tags/{tag}", missing_ok=True)
        if body is None:
            return None
        for _ in range(MAX_TAG_DEPTH):
            target = body.get("object") if isinstance(body, dict) else None
            sha = target.get("sha") if isinstance(target, dict) else None
            kind = target.get("type") if isinstance(target, dict) else None
            if not isinstance(sha, str):
                break
            if kind == "commit":
                return sha
            if kind != "tag":
                break
            body = self._get(f"repos/{repository}/git/tags/{sha}")
        message = f"The tag {tag} does not lead to a commit."
        raise ApiError(message)

    def release_runs(self, repository: str) -> list[WorkflowRun]:
        """List the newest runs of the release workflow on a push to main.

        Args:
            repository: The repository as owner/name.

        Returns:
            Up to 100 runs, newest first.

        Raises:
            ApiError: When the request fails or the body is not a run listing.
        """
        runs = self._listing(
            f"repos/{repository}/actions/workflows/{RELEASE_WORKFLOW}/runs"
            f"?branch={RELEASE_BRANCH}&event={RELEASE_EVENT}&per_page=100",
            "workflow_runs",
        )
        return cast("list[WorkflowRun]", runs)

    def run_jobs(self, repository: str, run_id: int) -> list[Job]:
        """List the jobs of every attempt of one run.

        Args:
            repository: The repository as owner/name.
            run_id: The run.

        Returns:
            The jobs, up to 100.

        Raises:
            ApiError: When the request fails or the body is not a job listing.
        """
        jobs = self._listing(
            f"repos/{repository}/actions/runs/{run_id}/jobs?filter=all&per_page=100",
            "jobs",
        )
        return cast("list[Job]", jobs)

    def workflows(self, repository: str) -> list[Workflow]:
        """List the repository's workflows with their states.

        Args:
            repository: The repository as owner/name.

        Returns:
            The workflows, up to 100.

        Raises:
            ApiError: When the request fails or the body is not a workflow listing.
        """
        workflows = self._listing(
            f"repos/{repository}/actions/workflows?per_page=100", "workflows"
        )
        return cast("list[Workflow]", workflows)

    def _listing(self, path: str, key: str) -> list[JsonValue]:
        """Read a listing that wraps its items in an object.

        Args:
            path: The path after the API root, with its query string.
            key: The field that holds the items.

        Returns:
            The items.

        Raises:
            ApiError: When the request fails or the body has no such list.
        """
        body = self._get(path)
        items = body.get(key) if isinstance(body, dict) else None
        if not isinstance(items, list):
            message = f"GET {path} answered without a {key} list"
            raise ApiError(message)
        return items

    def _get(self, path: str, *, missing_ok: bool = False) -> JsonValue:
        """Send one GET request.

        Args:
            path: The path after the API root, with its query string.
            missing_ok: Answer None for a 404 instead of raising.

        Returns:
            The decoded JSON body, or None for an allowed 404.

        Raises:
            ApiError: When the request does not succeed or the body is not JSON.
        """
        return self._send("GET", path, missing_ok=missing_ok)

    def _send(
        self,
        method: str,
        path: str,
        payload: dict[str, str] | None = None,
        *,
        missing_ok: bool = False,
    ) -> JsonValue:
        """Send one request.

        Args:
            method: The HTTP method.
            path: The path after the API root, with its query string.
            payload: The JSON body to send, if any.
            missing_ok: Answer None for a 404 instead of raising.

        Returns:
            The decoded JSON body, or None for an allowed 404.

        Raises:
            ApiError: When the request does not succeed or the body is not JSON.
        """
        request = urllib.request.Request(  # noqa: S310
            f"{self._base_url}/{path}",
            method=method,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "webbpulse-major-tag-monitor",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                return cast("JsonValue", json.loads(response.read()))
        except urllib.error.HTTPError as error:
            if missing_ok and error.code == 404:  # noqa: PLR2004
                return None
            message = f"{method} {path} returned HTTP {error.code}"
            raise ApiError(message) from error
        except (OSError, ValueError) as error:
            message = f"{method} {path} failed: {error}"
            raise ApiError(message) from error


def releases_major(run: WorkflowRun, tag: str) -> bool:
    """Tell whether a run was started for a commit that should move the major tag.

    Args:
        run: A run of the release workflow.
        tag: The major tag, such as v3.

    Returns:
        True for a push to main whose commit subject ends in `, release X.Y.Z` with the
        tag's major and no prerelease part.
    """
    if run.get("event") != RELEASE_EVENT or run.get("head_branch") != RELEASE_BRANCH:
        return False
    message = (run.get("head_commit") or {}).get("message", "")
    subject = message.partition("\n")[0].rstrip("\r")
    match = RELEASE_SUBJECT.search(subject)
    return match is not None and f"v{match[1]}" == tag


def moved_the_tag(jobs: Sequence[Job]) -> bool:
    """Tell whether any attempt of a run finished the step that moves the major tag.

    Args:
        jobs: The jobs of every attempt of the run.

    Returns:
        True when that step succeeded.
    """
    return any(
        step.get("name") == MOVE_STEP and step.get("conclusion") == "success"
        for job in jobs
        for step in job.get("steps", [])
    )


def newest_release(api: ReleaseApi, repository: str, tag: str) -> WorkflowRun | None:
    """Find the newest release run that moved the major tag.

    Args:
        api: The GitHub reads.
        repository: The repository as owner/name.
        tag: The major tag, such as v3.

    Returns:
        The run, or None when no listed run moved it.

    Raises:
        ApiError: When a read fails.
    """
    for run in api.release_runs(repository):
        if releases_major(run, tag) and moved_the_tag(
            api.run_jobs(repository, run.get("id", 0))
        ):
            return run
    return None


def judge(api: ReleaseApi, repository: str, tag: str) -> Verdict:
    """Compare the major tag with the newest release run that moved it.

    Args:
        api: The GitHub reads.
        repository: The repository as owner/name.
        tag: The major tag, such as v3.

    Returns:
        The verdict.

    Raises:
        ApiError: When a read fails, or no listed run moved the tag.
    """
    actual = api.tag_commit(repository, tag)
    run = newest_release(api, repository, tag)
    if run is None:
        message = f"none of the listed {RELEASE_WORKFLOW} runs moved {tag}"
        raise ApiError(message)
    expected = run.get("head_sha", "")
    evidence = (
        f"- `{tag}` points at: `{actual or 'nothing, the tag does not exist'}`\n"
        f"- Newest {RELEASE_WORKFLOW} run that moved it: `{expected}` {run.get('html_url', '')}"
    ).rstrip()
    if actual == expected:
        return Verdict(
            matches=True,
            title=f"{tag} is where the newest release run put it.",
            summary=evidence,
        )
    return Verdict(
        matches=False,
        title=f"{tag} moved outside a release run.",
        summary=(
            f"{evidence}\n\n"
            f"Every caller pinned to `@{tag}` runs the commit it points at. Find out what moved "
            "it before the next release, and treat the release App key as exposed until then."
        ),
    )


def settle(
    api: ReleaseApi,
    repository: str,
    tag: str,
    sleep: Callable[[float], None] = time.sleep,
) -> Verdict:
    """Judge the tag, reading a mismatch again in case a release was landing.

    Args:
        api: The GitHub reads.
        repository: The repository as owner/name.
        tag: The major tag, such as v3.
        sleep: Waits the given number of seconds between reads.

    Returns:
        The first matching verdict, or the last mismatch.

    Raises:
        ApiError: When a read fails, or no listed run moved the tag.
    """
    verdict = judge(api, repository, tag)
    for _ in range(ATTEMPTS - 1):
        if verdict.matches:
            break
        sleep(RETRY_SECONDS)
        verdict = judge(api, repository, tag)
    return verdict


def judge_workflows(api: ReleaseApi, repository: str) -> Verdict:
    """Check that every watched workflow is active.

    Args:
        api: The GitHub reads.
        repository: The repository as owner/name.

    Returns:
        The verdict, naming each workflow that is disabled or not listed.

    Raises:
        ApiError: When the read fails.
    """
    states = {
        workflow.get("path"): workflow.get("state", "unknown")
        for workflow in api.workflows(repository)
    }
    found = {path: states.get(path, "not listed") for path in WATCHED_WORKFLOWS}
    evidence = "\n".join(f"- `{path}`: `{state}`" for path, state in found.items())
    if all(state == ACTIVE for state in found.values()):
        return Verdict(
            matches=True, title="Every watched workflow is active.", summary=evidence
        )
    return Verdict(
        matches=False,
        title="A watched workflow is not active.",
        summary=(
            f"{evidence}\n\n"
            "Find out who disabled it before enabling it again. If nobody did, treat every "
            "key that can write to Actions here as exposed."
        ),
    )


def write_report(sections: Sequence[str]) -> None:
    """Write what was found wrong to the `report` step output, where one exists.

    Args:
        sections: The Markdown of each failed check.
    """
    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file and sections:
        delimiter = f"report-{uuid.uuid4()}"
        body = "\n\n".join(sections)
        with Path(output_file).open("a", encoding="utf-8") as handle:
            handle.write(f"report<<{delimiter}\n{body}\n{delimiter}\n")


def write_summary(title: str, body: str) -> None:
    """Append a heading and text to the step summary, where one exists.

    Args:
        title: The heading.
        body: The Markdown under it.
    """
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as handle:
            handle.write(f"### {title}\n\n{body}\n")


def major_tag(value: str) -> str:
    """Validate a major tag given on the command line.

    Args:
        value: The argument.

    Returns:
        The same tag.

    Raises:
        argparse.ArgumentTypeError: When it is not `v` and a number.
    """
    if not MAJOR_TAG.fullmatch(value):
        message = f"{value!r} is not a major tag such as v3"
        raise argparse.ArgumentTypeError(message)
    return value


def main(
    argv: Sequence[str] | None = None,
    api: ReleaseApi | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the monitor from the command line, reading the token from GH_TOKEN.

    Args:
        argv: The arguments after the program name, or None for sys.argv.
        api: The GitHub reads, or None to build a REST client from GH_TOKEN.
        sleep: Waits the given number of seconds between reads.

    Returns:
        0 when both checks pass, 1 when either found something wrong, 2 when neither did
        but one could not be read.
    """
    parser = argparse.ArgumentParser(
        description="Report a moved major tag or a disabled release workflow."
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--tag", required=True, type=major_tag)
    namespace = parser.parse_args(argv)
    repository = cast("str", namespace.repository)
    tag = cast("str", namespace.tag)
    reads = api or RestClient(os.environ.get("GH_TOKEN", ""))
    checks: tuple[tuple[str, Callable[[], Verdict]], ...] = (
        (tag, lambda: settle(reads, repository, tag, sleep)),
        ("The workflow states", lambda: judge_workflows(reads, repository)),
    )
    statuses: set[int] = set()
    failed: list[str] = []
    for subject, check in checks:
        try:
            verdict = check()
            status = 0 if verdict.matches else 1
        except ApiError as error:
            verdict = Verdict(
                matches=False,
                title=f"{subject} could not be checked.",
                summary=f"{error}",
            )
            status = 2
        statuses.add(status)
        write_summary(verdict.title, verdict.summary)
        print(verdict.summary)
        if verdict.matches:
            print(verdict.title)
        else:
            failed.append(f"### {verdict.title}\n\n{verdict.summary}")
            print(f"::error title=Major tag monitor::{verdict.title}")
    write_report(failed)
    if 1 in statuses:
        return 1
    return max(statuses)


if __name__ == "__main__":
    sys.exit(main())
