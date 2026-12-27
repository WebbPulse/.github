"""Publish `e2e (staging)` on a hotfix pull request whose change already passed on staging.

A hotfix branches from `main` and opens a pull request into `main`. Where `main` requires
`e2e (staging)`, that pull request can only merge if the check sits on its head commit, and
the staging suite never runs on a hotfix commit. This tool earns the check instead of
bypassing it: it passes only when every file the pull request changes against `main` has
the same mode and content on the staging head as on the pull request head, a file the pull
request deletes or renames away is gone from staging too, and the staging head carries a
green `e2e (staging)` check run from GitHub Actions. Anything else publishes a failure that
tells the author to land the change on staging first.

A head commit that is already on the staging branch, such as a `release/*` branch cut from an
older staging commit, is judged first by its own `e2e (staging)`: when the staging pipeline
published a green one on that very commit, the pull request passes without comparing it with
the newer staging head. Only check runs the staging pipeline marked with its external ids
count there, so a check run this tool published can never certify a commit.

A pull request whose head branch is the staging branch is a release and keeps the push
flow, so the tool publishes nothing for it.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

API_URL = "https://api.github.com"
CHECK_NAME = "e2e (staging)"
CHECK_APP = "github-actions"
MISMATCH_LIMIT = 50
DEFAULT_ATTEMPTS = 15
DEFAULT_POLL_SECONDS = 120
PIPELINE_EXTERNAL_IDS = frozenset(
    {"e2e-run", "e2e-slot:waiting", "e2e-slot:held", "e2e-slot:yielded"}
)

Conclusion = Literal["success", "failure", "skipped"]
E2eState = Literal["success", "failure", "pending", "missing"]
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
        external_id: The id its publisher set, which marks the staging pipeline's runs.
    """

    id: int
    name: str
    status: str
    conclusion: str | None
    app: CheckRunApp
    external_id: str


@dataclass(frozen=True)
class TreeEntry:
    """One path in a commit's tree.

    Attributes:
        mode: The git file mode, such as 100644 or 100755.
        kind: The object type, blob for a file or commit for a submodule.
        sha: The object id, equal for byte-identical content.
    """

    mode: str
    kind: str
    sha: str


@dataclass(frozen=True)
class Mismatch:
    """A changed path whose staging state differs from the pull request head.

    Attributes:
        path: The repository-relative path.
        reason: Why staging does not already hold this change.
    """

    path: str
    reason: str


@dataclass(frozen=True)
class Verdict:
    """The check run this tool publishes, or skips.

    Attributes:
        conclusion: success, failure, or skipped when nothing is published.
        title: The check run title.
        summary: The check run summary in Markdown.
    """

    conclusion: Conclusion
    title: str
    summary: str


class GitError(RuntimeError):
    """A git command failed."""


class ApiError(RuntimeError):
    """A GitHub API request failed."""


class ChecksApi(Protocol):
    """The GitHub check run calls this tool makes."""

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

    def create_check_run(self, repository: str, body: Mapping[str, object]) -> None:
        """Create one check run.

        Args:
            repository: The repository as owner/name.
            body: The check run request body.

        Raises:
            ApiError: When the request fails.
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
        body = self._send(
            "GET",
            f"repos/{repository}/commits/{sha}/check-runs?check_name={name}&filter=all&per_page=100",
            None,
        )
        if not isinstance(body, dict) or not isinstance(body.get("check_runs"), list):
            message = f"The check runs listing for {sha} has no check_runs list."
            raise ApiError(message)
        return cast("list[CheckRun]", body["check_runs"])

    def create_check_run(self, repository: str, body: Mapping[str, object]) -> None:
        """Create one check run.

        Args:
            repository: The repository as owner/name.
            body: The check run request body.

        Raises:
            ApiError: When the request fails.
        """
        self._send("POST", f"repos/{repository}/check-runs", body)

    def _send(
        self, method: str, path: str, body: Mapping[str, object] | None
    ) -> JsonValue:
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
                "User-Agent": "webbpulse-hotfix-e2e",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                raw = response.read()
        except urllib.error.HTTPError as error:
            message = f"{method} {path} returned HTTP {error.code}"
            raise ApiError(message) from error
        except urllib.error.URLError as error:
            message = f"{method} {path} failed: {error.reason}"
            raise ApiError(message) from error
        return cast("JsonValue", json.loads(raw)) if raw else None


def git(repo: Path, *args: str) -> bytes:
    """Run one git command in a repository.

    Args:
        repo: The repository's working directory.
        *args: The git arguments.

    Returns:
        The command's standard output.

    Raises:
        GitError: When git exits non-zero.
    """
    result = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        message = f"git {' '.join(args)} failed: {result.stderr.decode('utf-8', 'replace').strip()}"
        raise GitError(message)
    return result.stdout


def resolve_commit(repo: Path, rev: str) -> str:
    """Resolve a revision to its full commit id.

    Args:
        repo: The repository's working directory.
        rev: Any revision git accepts, such as origin/staging.

    Returns:
        The 40 character commit id.

    Raises:
        GitError: When the revision does not name a commit.
    """
    return (
        git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}")
        .decode()
        .strip()
    )


def changed_paths(repo: Path, base: str, head: str) -> list[str]:
    """List every path the pull request changes, as its diff against the merge base shows it.

    Renames are not detected, so a renamed file is listed under both its old and new path.

    Args:
        repo: The repository's working directory.
        base: The base branch revision.
        head: The pull request head commit.

    Returns:
        The changed paths, sorted.

    Raises:
        GitError: When the diff fails.
    """
    output = git(
        repo,
        "diff",
        "--no-renames",
        "--no-ext-diff",
        "--name-only",
        "-z",
        f"{base}...{head}",
    )
    return sorted(
        path for path in output.decode("utf-8", "surrogateescape").split("\0") if path
    )


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """Tell whether one commit is reachable from another.

    Args:
        repo: The repository's working directory.
        ancestor: The commit that may be an ancestor.
        descendant: The commit whose history is searched.

    Returns:
        True when ancestor is descendant or one of its ancestors.

    Raises:
        GitError: When git cannot answer.
    """
    result = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if result.returncode in {0, 1}:
        return result.returncode == 0
    message = f"git merge-base --is-ancestor failed: {result.stderr.decode('utf-8', 'replace').strip()}"
    raise GitError(message)


def tree_entries(repo: Path, rev: str) -> dict[str, TreeEntry]:
    """Read every path in a commit's tree.

    Args:
        repo: The repository's working directory.
        rev: The commit.

    Returns:
        Each path mapped to its mode, type and object id.

    Raises:
        GitError: When the tree cannot be read.
    """
    entries: dict[str, TreeEntry] = {}
    output = git(repo, "ls-tree", "-r", "-z", "--full-tree", rev)
    for record in output.decode("utf-8", "surrogateescape").split("\0"):
        if not record:
            continue
        meta, path = record.split("\t", 1)
        mode, kind, sha = meta.split(" ")
        entries[path] = TreeEntry(mode=mode, kind=kind, sha=sha)
    return entries


def compare_trees(
    paths: Sequence[str],
    head: Mapping[str, TreeEntry],
    staging: Mapping[str, TreeEntry],
) -> list[Mismatch]:
    """Find the changed paths staging does not already hold exactly as the head does.

    Args:
        paths: The paths the pull request changes.
        head: The pull request head's tree.
        staging: The staging head's tree.

    Returns:
        One mismatch per path whose staging state differs, in path order.
    """
    mismatches: list[Mismatch] = []
    for path in paths:
        wanted = head.get(path)
        found = staging.get(path)
        if wanted == found:
            continue
        if wanted is None:
            reason = "deleted by this pull request but still present on staging"
        elif found is None:
            reason = "missing on staging"
        elif wanted.sha == found.sha:
            reason = f"mode {found.mode} on staging, {wanted.mode} here"
        else:
            reason = "content differs on staging"
        mismatches.append(Mismatch(path=path, reason=reason))
    return mismatches


def e2e_state(runs: Sequence[CheckRun], *, pipeline_only: bool = False) -> E2eState:
    """Judge the newest `e2e (staging)` check run GitHub Actions published.

    Args:
        runs: The check runs on the commit.
        pipeline_only: Count only runs the staging pipeline marked with one of
            PIPELINE_EXTERNAL_IDS, leaving out the ones this tool published.

    Returns:
        missing when GitHub Actions published none, pending while the newest is not
        completed, success when it succeeded, and failure for any other conclusion.
    """
    ours = [
        run
        for run in runs
        if run.get("name") == CHECK_NAME
        and run.get("app", {}).get("slug") == CHECK_APP
        and (not pipeline_only or run.get("external_id") in PIPELINE_EXTERNAL_IDS)
    ]
    if not ours:
        return "missing"
    newest = max(ours, key=lambda run: run.get("id", 0))
    if newest.get("status") != "completed":
        return "pending"
    return "success" if newest.get("conclusion") == "success" else "failure"


def wait_for_e2e(
    api: ChecksApi,
    options: Options,
    sha: str,
    sleep: Callable[[float], None] = time.sleep,
    *,
    pipeline_only: bool = False,
) -> E2eState:
    """Read a commit's e2e state, waiting while it is pending.

    Args:
        api: The check runs API.
        options: The parsed options, which carry the repository, the number of reads
            before giving up on a pending run and the wait between them.
        sha: The commit, the staging head or a head already on staging.
        sleep: The wait function.
        pipeline_only: Count only the staging pipeline's own check runs.

    Returns:
        The last state read, pending only when every attempt saw it pending.

    Raises:
        ApiError: When a read fails.
    """
    state: E2eState = "missing"
    for attempt in range(max(options.attempts, 1)):
        if attempt:
            sleep(options.poll_seconds)
        state = e2e_state(
            api.check_runs(options.repository, sha), pipeline_only=pipeline_only
        )
        if state != "pending":
            return state
        print(
            f"e2e (staging) on {sha} is still running; reading it again in {options.poll_seconds} seconds."
        )
    return state


LAND_ON_STAGING = (
    "Land this change on staging first: open the same change as a pull request into "
    "staging, merge it, and let `e2e (staging)` pass on the staging head. Then re-run this "
    "job, and the hotfix can merge into main without a release."
)


def decide(
    *,
    head_ref: str,
    staging_branch: str,
    staging_sha: str,
    mismatches: Sequence[Mismatch],
    state: E2eState | None,
) -> Verdict:
    """Decide the check run a hotfix pull request earns.

    Args:
        head_ref: The pull request's head branch.
        staging_branch: The staging branch name.
        staging_sha: The staging head the change was compared with.
        mismatches: The changed paths staging does not already hold.
        state: The staging head's e2e state, or None when it was not read.

    Returns:
        skipped for a release pull request from the staging branch, success when the
        change is already on a staging head whose e2e passed, and failure otherwise.
    """
    if head_ref == staging_branch:
        return Verdict(
            conclusion="skipped",
            title=f"{CHECK_NAME}: release pull request",
            summary=f"The head branch is {staging_branch}, so the staging push run publishes this check.",
        )
    short = staging_sha[:7]
    if mismatches:
        lines = [
            f"- `{item.path}`: {item.reason}" for item in mismatches[:MISMATCH_LIMIT]
        ]
        if len(mismatches) > MISMATCH_LIMIT:
            lines.append(f"- and {len(mismatches) - MISMATCH_LIMIT} more")
        return Verdict(
            conclusion="failure",
            title=f"{CHECK_NAME}: change not on staging ({len(mismatches)} paths)",
            summary="\n".join(
                [
                    f"Staging at {staging_sha} does not hold this change:",
                    "",
                    *lines,
                    "",
                    LAND_ON_STAGING,
                ]
            ),
        )
    reasons: dict[E2eState, str] = {
        "failure": f"`{CHECK_NAME}` failed on the staging head {staging_sha}.",
        "missing": f"The staging head {staging_sha} has no `{CHECK_NAME}` check run from GitHub Actions.",
        "pending": f"`{CHECK_NAME}` on the staging head {staging_sha} did not finish in time.",
    }
    if state is None or state != "success":
        reason = reasons[state or "missing"]
        return Verdict(
            conclusion="failure",
            title=f"{CHECK_NAME}: staging {short} is not green",
            summary=f"The change is identical on staging, but {reason[0].lower()}{reason[1:]}\n\n{LAND_ON_STAGING}",
        )
    return Verdict(
        conclusion="success",
        title=f"{CHECK_NAME}: change already passed on staging {short}",
        summary=(
            f"Every file this pull request changes is identical on staging at {staging_sha}, "
            f"and `{CHECK_NAME}` passed on that commit."
        ),
    )


def on_staging_verdict(head_sha: str, staging_sha: str) -> Verdict:
    """Build the success a head already on staging earns from its own green e2e.

    Args:
        head_sha: The pull request head, an ancestor of the staging head.
        staging_sha: The staging head it was found under.

    Returns:
        The success verdict.
    """
    return Verdict(
        conclusion="success",
        title=f"{CHECK_NAME}: commit already passed on staging {head_sha[:7]}",
        summary=(
            f"The head {head_sha} is on staging (an ancestor of {staging_sha}), and the "
            f"staging pipeline's `{CHECK_NAME}` passed on that commit."
        ),
    )


def check_run_body(
    verdict: Verdict, head_sha: str, details_url: str
) -> dict[str, object]:
    """Build the check run request for a verdict.

    Args:
        verdict: The decided verdict, success or failure.
        head_sha: The pull request head commit the ruleset reads the check from.
        details_url: The workflow run to link from the check.

    Returns:
        The request body for the create check run endpoint.
    """
    summary = (
        f"[View the workflow run]({details_url})\n\n{verdict.summary}"
        if details_url
        else verdict.summary
    )
    return {
        "name": CHECK_NAME,
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": verdict.conclusion,
        "details_url": details_url,
        "output": {"title": verdict.title, "summary": summary},
    }


@dataclass(frozen=True)
class Options:
    """The command line options.

    Attributes:
        repo_dir: The checked out repository, with the base and staging branches fetched.
        repository: The repository as owner/name.
        head_sha: The pull request head commit.
        head_ref: The pull request head branch.
        base_ref: The pull request base branch.
        staging_branch: The staging branch name.
        attempts: Reads of a pending staging e2e before giving up.
        poll_seconds: The wait between those reads.
        details_url: The workflow run URL.
    """

    repo_dir: Path
    repository: str
    head_sha: str
    head_ref: str
    base_ref: str
    staging_branch: str
    attempts: int
    poll_seconds: int
    details_url: str


def parse_options(argv: Sequence[str]) -> Options:
    """Parse the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The parsed options.
    """
    parser = argparse.ArgumentParser(
        description="Publish e2e (staging) on a hotfix pull request whose change already passed on staging."
    )
    parser.add_argument("--repo-dir", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--head-ref", required=True)
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--staging-branch", default="staging")
    parser.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS)
    parser.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    parser.add_argument("--details-url", default="")
    namespace = parser.parse_args(argv)
    return Options(
        repo_dir=cast("Path", namespace.repo_dir),
        repository=cast("str", namespace.repository),
        head_sha=cast("str", namespace.head_sha),
        head_ref=cast("str", namespace.head_ref),
        base_ref=cast("str", namespace.base_ref),
        staging_branch=cast("str", namespace.staging_branch),
        attempts=cast("int", namespace.attempts),
        poll_seconds=cast("int", namespace.poll_seconds),
        details_url=cast("str", namespace.details_url),
    )


def run(
    options: Options, api: ChecksApi, *, sleep: Callable[[float], None] = time.sleep
) -> Verdict:
    """Judge a hotfix pull request and publish its `e2e (staging)` check run.

    Args:
        options: The parsed options.
        api: The check runs API.
        sleep: The wait function used while staging e2e is pending.

    Returns:
        The verdict, published unless it is skipped.

    Raises:
        GitError: When the trees cannot be read.
        ApiError: When a check run cannot be read or published.
    """
    if options.head_ref == options.staging_branch:
        verdict = decide(
            head_ref=options.head_ref,
            staging_branch=options.staging_branch,
            staging_sha="",
            mismatches=[],
            state=None,
        )
        print(f"{verdict.summary} Nothing is published.")
        return verdict
    staging_sha = resolve_commit(
        options.repo_dir, f"refs/remotes/origin/{options.staging_branch}"
    )
    head_sha = resolve_commit(options.repo_dir, options.head_sha)
    if is_ancestor(options.repo_dir, head_sha, staging_sha):
        own = wait_for_e2e(api, options, head_sha, sleep, pipeline_only=True)
        if own == "success":
            verdict = on_staging_verdict(head_sha, staging_sha)
            api.create_check_run(
                options.repository,
                check_run_body(verdict, head_sha, options.details_url),
            )
            return verdict
        print(
            f"{head_sha} is on staging, but its own {CHECK_NAME} is {own}; comparing it with the staging head instead."
        )
    paths = changed_paths(
        options.repo_dir, f"refs/remotes/origin/{options.base_ref}", head_sha
    )
    mismatches = compare_trees(
        paths,
        tree_entries(options.repo_dir, head_sha),
        tree_entries(options.repo_dir, staging_sha),
    )
    state = None if mismatches else wait_for_e2e(api, options, staging_sha, sleep)
    verdict = decide(
        head_ref=options.head_ref,
        staging_branch=options.staging_branch,
        staging_sha=staging_sha,
        mismatches=mismatches,
        state=state,
    )
    api.create_check_run(
        options.repository, check_run_body(verdict, head_sha, options.details_url)
    )
    return verdict


def main(argv: Sequence[str] | None = None) -> int:
    """Run the tool from the command line, reading the token from GH_TOKEN.

    Args:
        argv: The arguments after the program name, or None for sys.argv.

    Returns:
        0 when the check passed or was skipped, 1 when it failed or could not be decided.
    """
    options = parse_options(sys.argv[1:] if argv is None else argv)
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        print(
            "::error::GH_TOKEN is empty, so the check run cannot be read or published."
        )
        return 1
    try:
        verdict = run(options, RestClient(token))
    except (GitError, ApiError) as error:
        print(f"::error::{error}")
        return 1
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as handle:
            handle.write(f"### {verdict.title}\n\n{verdict.summary}\n")
    if verdict.conclusion == "failure":
        print(f"::error title={verdict.title}::{verdict.summary.splitlines()[0]}")
        return 1
    print(verdict.title)
    return 0


if __name__ == "__main__":
    sys.exit(main())
