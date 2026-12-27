"""Create Flagvane's SDK release tags from WebbPulse/.github with the Release App.

Flagvane publishes its Python and TypeScript SDKs when a `v-py-<version>` or
`v-ts-<version>` tag is pushed. Its `release-tags` ruleset lets no workflow in Flagvane
create one, and Flagvane holds no Release App key. sdk-release-tags.yml runs this script
from `main` of WebbPulse/.github instead, where the key already lives in the main-only
`release-tag` Environment.

The plan stage (`--stage plan`) reads with the workflow's `GITHUB_TOKEN` and decides
whether there is anything to tag. The tag stage (`--stage tag`) recomputes every check
itself, trusting nothing from the plan stage, then creates each missing tag with the
Release App token. A tag is created only when all of these hold:

- the commit is the current head of Flagvane's `main`;
- it is the merge commit of a merged release pull request into `main` from Flagvane
  itself, and its second parent is that pull request's head;
- that pull request's branch is `staging`, or the `release/<UTC date>-<short sha>` snapshot
  auto-release cuts, named for its own head, and that head is contained in `staging`;
- `all-checks-passed`, reported by GitHub Actions, succeeded on that head;
- the SDK version in the manifest at that commit is a strict `MAJOR.MINOR.PATCH`;
- no ref of that tag name exists yet.

The only write is `POST git/refs` for a lightweight tag at that commit. A tag that already
exists is never moved, and nothing is ever deleted.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast

type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None
type ManifestKind = Literal["pyproject", "package-json"]
type Stage = Literal["plan", "tag"]

API_URL = "https://api.github.com"
REPOSITORY = "WebbPulse/Flagvane"
MAIN = "main"
STAGING = "staging"
REQUIRED_CHECK = "all-checks-passed"
ACTIONS_APP_SLUG = "github-actions"
HTTP_NOT_FOUND = 404
MERGE_PARENTS = 2
SEMVER = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
SHA = re.compile(r"[0-9a-f]{40}")
SNAPSHOT_BRANCH = re.compile(r"release/[0-9]{4}-[0-9]{2}-[0-9]{2}-([0-9a-f]{7,40})")
CONTAINED_STATUSES = frozenset({"ahead", "identical"})


@dataclass(frozen=True)
class Sdk:
    """One SDK whose version is read from a manifest and tagged under a prefix.

    Attributes:
        prefix: The tag name before the version, such as `v-py-`.
        manifest: The manifest path in the repository.
        kind: How the version is read from the manifest.
    """

    prefix: str
    manifest: str
    kind: ManifestKind


SDKS: tuple[Sdk, ...] = (
    Sdk(prefix="v-py-", manifest="sdks/python/pyproject.toml", kind="pyproject"),
    Sdk(prefix="v-ts-", manifest="sdks/typescript/package.json", kind="package-json"),
)


class ApiError(Exception):
    """A GitHub API request that did not succeed."""

    def __init__(self, message: str, *, status: int) -> None:
        """Keep the HTTP status with the message.

        Args:
            message: What failed.
            status: The HTTP status, or 0 when no response arrived.
        """
        super().__init__(message)
        self.status = status


class RefusalError(Exception):
    """A check that a release tag must pass did not hold."""


class GitHubReader(Protocol):
    """Reads GitHub API paths."""

    def get(self, path: str) -> JsonValue:
        """Read one API path.

        Args:
            path: The path after the API root, with its query string.

        Returns:
            The decoded JSON body.
        """
        ...


class GitHubWriter(Protocol):
    """Creates resources at GitHub API paths."""

    def post(self, path: str, body: dict[str, JsonValue]) -> JsonValue:
        """Create something at one API path.

        Args:
            path: The path after the API root.
            body: The JSON body.

        Returns:
            The decoded JSON response.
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

    def get(self, path: str) -> JsonValue:
        """Read one API path, never retrying.

        Args:
            path: The path after the API root, with its query string.

        Returns:
            The decoded JSON body.

        Raises:
            ApiError: When the request does not succeed.
        """
        return self._send("GET", path, None)

    def post(self, path: str, body: dict[str, JsonValue]) -> JsonValue:
        """Create something at one API path, never retrying.

        Args:
            path: The path after the API root.
            body: The JSON body.

        Returns:
            The decoded JSON response.

        Raises:
            ApiError: When the request does not succeed.
        """
        return self._send("POST", path, body)

    def _send(self, method: str, path: str, body: dict[str, JsonValue] | None) -> JsonValue:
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
                "User-Agent": "webbpulse-sdk-release-tags",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                raw = response.read()
        except urllib.error.HTTPError as error:
            message = f"{method} {path} returned HTTP {error.code}"
            raise ApiError(message, status=error.code) from error
        except urllib.error.URLError as error:
            message = f"{method} {path} failed: {error.reason}"
            raise ApiError(message, status=0) from error
        return cast("JsonValue", json.loads(raw)) if raw else None


@dataclass(frozen=True)
class Plan:
    """The commit to tag and the tags it still lacks.

    Attributes:
        sha: The head of `main` that passed every check.
        tags: The tag names to create at it, in SDK order.
    """

    sha: str
    tags: tuple[str, ...]


def _as_dict(value: JsonValue, what: str) -> dict[str, JsonValue]:
    """Narrow a JSON value to an object.

    Args:
        value: The decoded JSON.
        what: What the value is, for the error.

    Returns:
        The object.

    Raises:
        RefusalError: When the value is not an object.
    """
    if not isinstance(value, dict):
        message = f"{what} is not a JSON object"
        raise RefusalError(message)
    return value


def _as_list(value: JsonValue, what: str) -> list[JsonValue]:
    """Narrow a JSON value to an array.

    Args:
        value: The decoded JSON.
        what: What the value is, for the error.

    Returns:
        The array.

    Raises:
        RefusalError: When the value is not an array.
    """
    if not isinstance(value, list):
        message = f"{what} is not a JSON array"
        raise RefusalError(message)
    return value


def _string(value: JsonValue, what: str) -> str:
    """Narrow a JSON value to a string.

    Args:
        value: The decoded JSON.
        what: What the value is, for the error.

    Returns:
        The string.

    Raises:
        RefusalError: When the value is not a string.
    """
    if not isinstance(value, str):
        message = f"{what} is not a string"
        raise RefusalError(message)
    return value


def _sha(value: JsonValue, what: str) -> str:
    """Narrow a JSON value to a full commit sha.

    Args:
        value: The decoded JSON.
        what: What the value is, for the error.

    Returns:
        The 40 character lowercase hex sha.

    Raises:
        RefusalError: When the value is not a full sha.
    """
    text = _string(value, what)
    if SHA.fullmatch(text) is None:
        message = f"{what} is not a full commit sha"
        raise RefusalError(message)
    return text


def main_head(reader: GitHubReader) -> str:
    """Read the commit at the head of `main`.

    Args:
        reader: The API reader.

    Returns:
        The head commit's sha.
    """
    ref = _as_dict(reader.get(f"repos/{REPOSITORY}/git/ref/heads/{MAIN}"), "the main ref")
    target = _as_dict(ref.get("object"), "the main ref's object")
    return _sha(target.get("sha"), "the main ref's sha")


def is_release_branch(ref: JsonValue, head: str) -> bool:
    """Decide whether a pull request's branch is one a release merges from.

    Args:
        ref: The pull request's head branch name.
        head: The pull request's head sha.

    Returns:
        True for `staging`, and for a `release/<UTC date>-<short sha>` snapshot whose short
        sha is the start of its own head.
    """
    if ref == STAGING:
        return True
    snapshot = SNAPSHOT_BRANCH.fullmatch(ref) if isinstance(ref, str) else None
    return snapshot is not None and head.startswith(snapshot.group(1))


def require_on_staging(reader: GitHubReader, sha: str) -> None:
    """Confirm a release head is contained in Flagvane's `staging`.

    Args:
        reader: The API reader.
        sha: The merged pull request's head.

    Raises:
        RefusalError: When `staging` does not contain the commit.
    """
    comparison = _as_dict(reader.get(f"repos/{REPOSITORY}/compare/{sha}...{STAGING}"), "the comparison")
    status = comparison.get("status")
    if status not in CONTAINED_STATUSES:
        message = f"{sha} is not contained in {STAGING}: the comparison is {status}"
        raise RefusalError(message)


def release_head(reader: GitHubReader, sha: str) -> str:
    """Confirm a commit is the merge of a merged release pull request into `main`.

    Args:
        reader: The API reader.
        sha: The commit on `main`.

    Returns:
        The merged pull request's head sha, which is the commit's second parent.

    Raises:
        RefusalError: When no such pull request merged as this commit.
    """
    commit = _as_dict(reader.get(f"repos/{REPOSITORY}/commits/{sha}"), "the commit")
    parents = _as_list(commit.get("parents"), "the commit's parents")
    if len(parents) != MERGE_PARENTS:
        message = f"{sha} has {len(parents)} parents, so it is not a release merge commit"
        raise RefusalError(message)
    second_parent = _sha(_as_dict(parents[1], "a parent").get("sha"), "the second parent's sha")
    pulls = _as_list(reader.get(f"repos/{REPOSITORY}/commits/{sha}/pulls"), "the commit's pulls")
    for entry in pulls:
        pull = _as_dict(entry, "a pull request")
        base = _as_dict(pull.get("base"), "a pull request base")
        head = _as_dict(pull.get("head"), "a pull request head")
        head_repo = head.get("repo")
        head_name = _as_dict(head_repo, "a head repository").get("full_name") if head_repo else None
        if (
            base.get("ref") == MAIN
            and is_release_branch(head.get("ref"), second_parent)
            and head_name == REPOSITORY
            and pull.get("merged_at") is not None
            and pull.get("merge_commit_sha") == sha
            and head.get("sha") == second_parent
        ):
            require_on_staging(reader, second_parent)
            return second_parent
    message = f"{sha} is not the merge commit of a merged release pull request into {MAIN}"
    raise RefusalError(message)


def require_green(reader: GitHubReader, sha: str) -> None:
    """Confirm the required check succeeded on a commit, as reported by GitHub Actions.

    Args:
        reader: The API reader.
        sha: The commit the check ran on.

    Raises:
        RefusalError: When the check is missing, unfinished or did not succeed.
    """
    body = _as_dict(
        reader.get(f"repos/{REPOSITORY}/commits/{sha}/check-runs?check_name={REQUIRED_CHECK}&filter=latest"),
        "the check runs",
    )
    runs = [
        run
        for run in (_as_dict(entry, "a check run") for entry in _as_list(body.get("check_runs"), "check_runs"))
        if run.get("name") == REQUIRED_CHECK
        and _as_dict(run.get("app"), "a check run's app").get("slug") == ACTIONS_APP_SLUG
    ]
    if not runs:
        message = f"{REQUIRED_CHECK} from GitHub Actions has not run on {sha}"
        raise RefusalError(message)
    if any(run.get("status") != "completed" or run.get("conclusion") != "success" for run in runs):
        message = f"{REQUIRED_CHECK} did not succeed on {sha}"
        raise RefusalError(message)


def manifest_version(sdk: Sdk, text: str) -> str:
    """Read and validate the version an SDK manifest declares.

    Args:
        sdk: The SDK.
        text: The manifest's contents.

    Returns:
        The version, a strict `MAJOR.MINOR.PATCH`.

    Raises:
        RefusalError: When the manifest has no version or it is not strict semver.
    """
    try:
        if sdk.kind == "pyproject":
            project = tomllib.loads(text).get("project")
            version: object = project.get("version") if isinstance(project, dict) else None
        else:
            document: object = json.loads(text)
            version = document.get("version") if isinstance(document, dict) else None
    except (tomllib.TOMLDecodeError, json.JSONDecodeError) as error:
        message = f"{sdk.manifest} does not parse: {error}"
        raise RefusalError(message) from error
    if not isinstance(version, str) or SEMVER.fullmatch(version) is None:
        message = f"{sdk.manifest} declares {version!r}, which is not a MAJOR.MINOR.PATCH version"
        raise RefusalError(message)
    return version


def read_manifest(reader: GitHubReader, sdk: Sdk, sha: str) -> str:
    """Read an SDK manifest at a commit.

    Args:
        reader: The API reader.
        sdk: The SDK.
        sha: The commit.

    Returns:
        The manifest's decoded text.

    Raises:
        RefusalError: When the contents API does not return a base64 file.
    """
    body = _as_dict(reader.get(f"repos/{REPOSITORY}/contents/{sdk.manifest}?ref={sha}"), sdk.manifest)
    if body.get("encoding") != "base64":
        message = f"{sdk.manifest} at {sha} is not served as a base64 file"
        raise RefusalError(message)
    return base64.b64decode(_string(body.get("content"), f"{sdk.manifest} content")).decode("utf-8")


def tag_exists(reader: GitHubReader, tag: str) -> bool:
    """Say whether a tag ref exists.

    Args:
        reader: The API reader.
        tag: The tag name.

    Returns:
        True when `refs/tags/<tag>` exists.

    Raises:
        ApiError: When the lookup fails for any reason but the ref being absent.
    """
    try:
        reader.get(f"repos/{REPOSITORY}/git/ref/tags/{tag}")
    except ApiError as error:
        if error.status == HTTP_NOT_FOUND:
            return False
        raise
    return True


def plan(reader: GitHubReader) -> Plan:
    """Check `main`'s head and list the SDK tags it still lacks.

    Args:
        reader: The API reader.

    Returns:
        The head sha and the missing tags. No tags when every SDK version is tagged.

    Raises:
        RefusalError: When there are missing tags but the head is not a green release merge.
    """
    sha = main_head(reader)
    missing = tuple(
        tag
        for tag in (f"{sdk.prefix}{manifest_version(sdk, read_manifest(reader, sdk, sha))}" for sdk in SDKS)
        if not tag_exists(reader, tag)
    )
    if not missing:
        return Plan(sha=sha, tags=())
    require_green(reader, release_head(reader, sha))
    if main_head(reader) != sha:
        message = f"{MAIN} moved off {sha} while it was being checked"
        raise RefusalError(message)
    return Plan(sha=sha, tags=missing)


def create_tags(reader: GitHubReader, writer: GitHubWriter) -> Plan:
    """Recompute the plan and create each missing tag at `main`'s head.

    Before each tag, `main` is read again and must still be at the planned commit. The
    create is a `POST git/refs`, which GitHub refuses for a ref that already exists.

    Args:
        reader: The API reader.
        writer: The API writer holding the Release App token.

    Returns:
        The plan that was carried out.

    Raises:
        RefusalError: When `main` moves before a tag is created.
    """
    result = plan(reader)
    for tag in result.tags:
        if main_head(reader) != result.sha:
            message = f"{MAIN} moved off {result.sha} before {tag} was created"
            raise RefusalError(message)
        writer.post(f"repos/{REPOSITORY}/git/refs", {"ref": f"refs/tags/{tag}", "sha": result.sha})
    return result


def write_lines(variable: str, lines: list[str]) -> None:
    """Append lines to the file a GitHub Actions variable names, when it is set.

    Args:
        variable: The environment variable naming the file, such as GITHUB_OUTPUT.
        lines: The lines to append.
    """
    target = os.environ.get(variable)
    if not target:
        return
    with Path(target).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{line}\n" for line in lines)


def run(stage: Stage, reader: GitHubReader, writer: GitHubWriter | None) -> int:
    """Run one stage and report it to the job's outputs and summary.

    Args:
        stage: `plan` to decide, `tag` to create.
        reader: The API reader.
        writer: The API writer, required for the tag stage.

    Returns:
        The process exit code.
    """
    try:
        if stage == "plan":
            result = plan(reader)
        elif writer is None:
            print("::error::The tag stage needs WRITE_TOKEN", file=sys.stderr)  # noqa: T201
            return 1
        else:
            result = create_tags(reader, writer)
    except (ApiError, RefusalError) as error:
        print(f"::error::{error}", file=sys.stderr)  # noqa: T201
        return 1
    write_lines("GITHUB_OUTPUT", [f"sha={result.sha}", f"tags={' '.join(result.tags)}"])
    if not result.tags:
        print(f"Every SDK version at {result.sha} is already tagged.")  # noqa: T201
        return 0
    verb = "Tagged" if stage == "tag" else "Will tag"
    lines = [f"- {verb} `{tag}` at `{result.sha}`" for tag in result.tags]
    for line in lines:
        print(line)  # noqa: T201
    write_lines("GITHUB_STEP_SUMMARY", lines)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the stage and run it with tokens from the environment.

    Args:
        argv: The arguments, or None for sys.argv.

    Returns:
        The process exit code.
    """
    parser = argparse.ArgumentParser(description="Create Flagvane SDK release tags.")
    parser.add_argument("--stage", choices=["plan", "tag"], required=True)
    arguments = parser.parse_args(argv)
    stage: Stage = "tag" if arguments.stage == "tag" else "plan"
    read_token = os.environ.get("READ_TOKEN", "")
    if not read_token:
        print("::error::READ_TOKEN is not set", file=sys.stderr)  # noqa: T201
        return 1
    write_token = os.environ.get("WRITE_TOKEN", "")
    writer = RestClient(write_token) if stage == "tag" and write_token else None
    return run(stage, RestClient(read_token), writer)


if __name__ == "__main__":
    sys.exit(main())
