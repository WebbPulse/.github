"""Find the commit a branch push should be compared with (PLAT-1156).

A change filter on a push compares with the push before it. When that push's run was cancelled in
the queue, nothing ever checks its changes. This finds the nearest earlier commit whose run of the
same workflow passed, so the filter sees everything since. A failed run does not count, because it
may have stopped before some of its jobs ran.

Whenever the answer is in doubt, every job runs: that costs time, and a wrong base skips checks.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

FULL_SHA = re.compile(r"[0-9a-f]{40}")
WORKFLOW_REF = re.compile(r"[^/]+/[^/]+/\.github/workflows/(?P<file>[A-Za-z0-9._-]+\.ya?ml)@.+")
PAGE_SIZE = 100
TIMEOUT_SECONDS = 30
USER_AGENT = "webbpulse-last-passing-base"

Read = Callable[[str, Mapping[str, str]], object]
"""Reads one path of the repository's API with a query, and returns the decoded JSON."""


class ReadError(Exception):
    """GitHub did not give a usable answer."""


@dataclass(frozen=True)
class Push:
    """The push being checked.

    Attributes:
        sha: The commit it put at the head of the branch.
        branch: The branch.
        workflow: The file name of the workflow that is running.
    """

    sha: str
    branch: str
    workflow: str


@dataclass(frozen=True)
class Verdict:
    """What the change filter should do.

    Attributes:
        base: The commit to compare with, or empty to leave the filter's own choice.
        run_all: Whether every job has to run.
        reason: One line for the log.
    """

    base: str
    run_all: bool
    reason: str


def _sha(entry: object, key: str) -> str:
    """Read a full commit sha from one API entry.

    Args:
        entry: The entry.
        key: The member that holds the sha.

    Returns:
        The sha.

    Raises:
        ReadError: The entry holds no full sha there.
    """
    value = entry.get(key) if isinstance(entry, dict) else None
    if not isinstance(value, str) or FULL_SHA.fullmatch(value) is None:
        message = f"GitHub returned an entry without a full commit sha in {key}"
        raise ReadError(message)
    return value


def earlier_commits(read: Read, sha: str) -> list[str]:
    """List the commits before one, newest first.

    Args:
        read: Reads the API.
        sha: The commit to start from, which is left out.

    Returns:
        Up to PAGE_SIZE - 1 ancestors.

    Raises:
        ReadError: GitHub did not give a usable answer.
    """
    answer = read("commits", {"sha": sha, "per_page": str(PAGE_SIZE)})
    if not isinstance(answer, list):
        message = "GitHub did not return a list of commits"
        raise ReadError(message)
    return [found for found in (_sha(entry, "sha") for entry in answer) if found != sha]


def passed_commits(read: Read, push: Push) -> set[str]:
    """List the commits whose push run of the workflow passed on the branch.

    The conclusion is checked again here, so a filter GitHub ignores cannot let a cancelled run in.

    Args:
        read: Reads the API.
        push: The push being checked.

    Returns:
        The commits of the most recent passing runs.

    Raises:
        ReadError: GitHub did not give a usable answer.
    """
    answer = read(
        f"actions/workflows/{push.workflow}/runs",
        {"branch": push.branch, "event": "push", "status": "success", "per_page": str(PAGE_SIZE)},
    )
    runs = answer.get("workflow_runs") if isinstance(answer, dict) else None
    if not isinstance(runs, list):
        message = "GitHub did not return a list of workflow runs"
        raise ReadError(message)
    return {
        _sha(run, "head_sha")
        for run in runs
        if isinstance(run, dict)
        and run.get("conclusion") == "success"
        and run.get("event") == "push"
        and run.get("head_branch") == push.branch
    }


def find_base(read: Read, push: Push) -> Verdict:
    """Find the nearest earlier commit that passed.

    Args:
        read: Reads the API.
        push: The push being checked.

    Returns:
        The commit to compare with, or a verdict that runs everything when there is none or GitHub
        did not answer.
    """
    try:
        passed = passed_commits(read, push)
        commits = earlier_commits(read, push.sha)
    except ReadError as error:
        return Verdict("", run_all=True, reason=f"{error}, so every job runs.")
    for distance, sha in enumerate(commits, start=1):
        if sha in passed:
            return Verdict(sha, run_all=False, reason=f"Comparing with {sha}, the last commit that passed ({distance} back).")
    return Verdict("", run_all=True, reason=f"None of the last {len(commits)} commits has a passing run, so every job runs.")


def judge(environment: Mapping[str, str], read: Read) -> Verdict:
    """Decide from the workflow's environment what the change filter should do.

    Args:
        environment: The GitHub Actions variables.
        read: Reads the API.

    Returns:
        The verdict. Any event but a push keeps the filter's own base.
    """
    event = environment.get("GITHUB_EVENT_NAME", "")
    if event != "push":
        return Verdict("", run_all=False, reason=f"This is a {event or 'nameless'} event, so the filter keeps its own base.")
    sha = environment.get("GITHUB_SHA", "")
    branch = environment.get("GITHUB_REF_NAME", "")
    workflow = WORKFLOW_REF.fullmatch(environment.get("GITHUB_WORKFLOW_REF", ""))
    if FULL_SHA.fullmatch(sha) is None or environment.get("GITHUB_REF_TYPE") != "branch" or not branch or workflow is None:
        return Verdict("", run_all=True, reason="This push names no branch, commit or workflow file to look up, so every job runs.")
    return find_base(read, Push(sha, branch, workflow["file"]))


def github_reader(api_url: str, repository: str, token: str) -> Read:
    """Build a reader of one repository's API.

    Args:
        api_url: The API's address, such as https://api.github.com.
        repository: The repository as owner/name.
        token: The job's token.

    Returns:
        The reader. It raises ReadError when GitHub refuses, fails or answers with something else
        than JSON, and the error never holds the token.
    """

    def read(path: str, query: Mapping[str, str]) -> object:
        """Read one path of the repository's API.

        Args:
            path: The path below the repository.
            query: The query.

        Returns:
            The decoded JSON.

        Raises:
            ReadError: GitHub did not give a usable answer.
        """
        request = urllib.request.Request(
            f"{api_url}/repos/{repository}/{path}?{urllib.parse.urlencode(query)}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": USER_AGENT,
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            message = f"GitHub answered HTTP {error.code} for {path}"
            raise ReadError(message) from error
        except (OSError, ValueError) as error:
            message = f"GitHub did not answer for {path} ({type(error).__name__})"
            raise ReadError(message) from error

    return read


def render(verdict: Verdict) -> Sequence[str]:
    """Write a verdict as step output lines.

    Args:
        verdict: The verdict.

    Returns:
        The `base` and `run-all` lines.
    """
    return [f"base={verdict.base}", f"run-all={'true' if verdict.run_all else 'false'}"]


def main() -> int:
    """Judge this run, log why and write the step's outputs.

    Returns:
        The exit code, always 0.
    """
    environment = os.environ
    read = github_reader(
        environment.get("GITHUB_API_URL", "https://api.github.com"),
        environment["GITHUB_REPOSITORY"],
        environment.get("GH_TOKEN", ""),
    )
    verdict = judge(environment, read)
    sys.stdout.write(f"{'::warning::' if verdict.run_all else ''}{verdict.reason}\n")
    with Path(environment["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write("".join(f"{line}\n" for line in render(verdict)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
