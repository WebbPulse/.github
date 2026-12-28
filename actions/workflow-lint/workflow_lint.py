"""Enforce the WebbPulse CI standard on workflow and composite action files.

Three rules, on top of what actionlint already checks:

* Every `uses:` reference pins a full 40 character commit SHA, a `docker://` image
  pins a `sha256` digest, and only local `./` paths and repositories owned by a
  trusted owner may use a tag or branch.
* Every `uses:` of a `WebbPulse/.github` action or reusable workflow pins a full
  commit SHA with its `# vX.Y.Z` release tag in a trailing comment. The SHA must be
  an ancestor of WebbPulse/.github `main` and the tag must name that same commit,
  because GitHub resolves any commit in the fork network by SHA, and a tag alone
  proves nothing about where a commit lives. The floating `@v3` is still accepted
  while callers migrate (PLAT-932), with a warning unless the requirement is
  enforced. A literal `tooling-ref` passed to a shared workflow, or declared as an
  input default, must be a commit on `main` too.
* No job holds `statuses: write` or `checks: write` unless the check-grant
  allowlist names it, because a required check is satisfied by anything GitHub
  Actions posts under that name (SEC-75). The grant counts whether it is written
  on the job, inherited from the workflow, given by `write-all`, or passed to a
  reusable workflow by its caller.
* No job or workflow is named like a required check (`all-checks-passed`,
  `e2e (staging)`) outside the canonical places: the `all-checks-passed` job of
  `ci.yml`, and WebbPulse/.github's `e2e.yml`.
* Every workflow declares top-level `permissions` (or scopes every job itself, or
  is reusable only and so bounded by its caller), and every job that runs `steps:`
  declares `timeout-minutes`.
* No step calls `actions/upload-artifact` directly unless the upload allowlist gives
  the reason: `actions/scanned-upload` uploads the same files after scanning them for
  credentials. No script traces its commands (`set -x`) or prints a variable that
  holds a secret, and no pytest call shows local variables or long tracebacks,
  because each of those puts credentials in a log or a report (PLAT-1014). No script
  writes a password, token or secret to `$GITHUB_ENV`, because every later step of
  the job, test and browser runs included, would hold it (PLAT-1023).

Findings print as `path:line: message`, and as GitHub annotations when the script
runs inside GitHub Actions. Warnings come from the report-only gates (the SHA
requirement, the check-grant rules and the artifact rules) and print as `path:line: warning: message`. The exit status is 1 when any error was
found; warnings alone pass.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final, Literal

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

FULL_SHA = re.compile(r"[0-9a-f]{40}")
IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
WORKFLOWS_DIRECTORY = PurePosixPath(".github/workflows")
ACTION_FILE_NAMES = frozenset({"action.yml", "action.yaml"})
YAML_SUFFIXES = frozenset({".yml", ".yaml"})
SHARED_REPOSITORY: Final[str] = "webbpulse/.github"
FLOATING_SHARED_REF: Final[str] = "v3"
MAIN_REF: Final[str] = "refs/heads/main"
TOOLING_REF_INPUT: Final[str] = "tooling-ref"
VERSION_COMMENT = re.compile(r"\s*#\s*(v\d+\.\d+\.\d+)(?![\w.-])")
PIN_FORMAT: Final[str] = (
    "a full 40 character commit SHA on WebbPulse/.github main, with its release tag "
    "in a trailing comment (`@<sha> # vX.Y.Z`)"
)

CHECK_GRANTS: Final[frozenset[str]] = frozenset({"checks", "statuses"})
REQUIRED_CHECK_NAMES: Final[tuple[str, ...]] = ("all-checks-passed", "e2e (staging)")
CI_WORKFLOW: Final[str] = ".github/workflows/ci.yml"
SHARED_E2E_WORKFLOW: Final[str] = ".github/workflows/e2e.yml"
ALL_CHECKS_PASSED: Final[str] = "all-checks-passed"
DEFAULT_GRANT_ALLOWLIST: Final[Path] = (
    Path(__file__).resolve().parent / "check-grant-allowlist.toml"
)
EXPRESSION = re.compile(r"\$\{\{.*?\}\}")
DEFAULT_UPLOAD_ALLOWLIST: Final[Path] = (
    Path(__file__).resolve().parent / "upload-allowlist.toml"
)
UPLOAD_ACTION: Final[str] = "actions/upload-artifact"
SECRET_EXPRESSION = re.compile(r"\$\{\{[^}]*\b(?:secrets\s*[.\[]|github\.token\b)")
COMMAND_TRACE = re.compile(
    r"(?:^|[;&|(]\s*|\s)(?:set|bash|sh)\s+(?:-\w+\s+)*(?:-[a-zA-Z]*x[a-zA-Z]*|-o\s+xtrace)(?=\s|;|$)"
)
PRINT_COMMAND = re.compile(
    r"(?:^|;|&&|\|\||\bthen\b|\bdo\b|\belse\b|\{)\s*(?:echo|printf)\b(?P<rest>.*)"
)
QUOTED = re.compile(r"\"(?:\\.|[^\"\\])*\"|'[^']*'")
REDIRECT = re.compile(r"\||>(?!\s*(?:&|/dev/std))")
VARIABLE = re.compile(r"\$(?:\{(?P<braced>\w+)(?!\w|:?\+)|(?P<bare>\w+))")
VERBOSE_PYTEST = re.compile(
    r"(?:^|\s)(?:--showlocals|--tb(?:=|\s+)(?!(?:short|line|no)\b)\w+)(?=\s|$)"
)
ENVIRONMENT_FILE = re.compile(r"(?<!\\)\$\{?GITHUB_ENV\b")
CREDENTIAL_ASSIGNMENT = re.compile(r"(?i)(?:password|token|secret)[a-z0-9_]*\}?=")
SHOW_LOCALS_FLAG = re.compile(r"(?:^|\s)-l(?=\s|$)")

Level = Literal["error", "warning"]
Gate = Literal["shared-sha", "check-grants", "artifact-uploads"]


@dataclass(frozen=True)
class Finding:
    """One violation of the standard, located in a file.

    Attributes:
        path: The file, relative to the repository root.
        line: The 1-based line the violation sits on.
        message: What is wrong and how to fix it.
    """

    path: str
    line: int
    message: str
    level: Level = "error"

    def render(self) -> str:
        """Format the finding as a plain `path:line: message` line.

        Returns:
            The finding as one line of text, with `warning: ` before the message of a
            warning.
        """
        prefix = "warning: " if self.level == "warning" else ""
        return f"{self.path}:{self.line}: {prefix}{self.message}"

    def annotation(self) -> str:
        """Format the finding as a GitHub Actions annotation of its level.

        Returns:
            The workflow command that annotates the line in the pull request.
        """
        return f"::{self.level} file={self.path},line={self.line}::{self.message}"


@dataclass(frozen=True)
class Problem:
    """Why a value breaks a rule, before it is placed in a file.

    Attributes:
        message: What is wrong and how to fix it.
        gate: The report-only gate the problem belongs to, so it is a warning until
            that gate is enforced; None for a rule that always fails.
    """

    message: str
    gate: Gate | None = None


@dataclass(frozen=True)
class GrantAllowance:
    """One job the check-grant allowlist lets hold `checks` or `statuses` write.

    Attributes:
        repository: The repository, as `owner/name`, lowercased.
        workflow: The workflow file, relative to the repository root.
        job: The job's key in that workflow.
        permissions: The scopes the job may hold at `write`.
        reason: Why the job needs them.
    """

    repository: str
    workflow: str
    job: str
    permissions: frozenset[str]
    reason: str


@dataclass(frozen=True)
class UploadAllowance:
    """One direct `actions/upload-artifact` step the upload allowlist accepts.

    Attributes:
        repository: The repository, as `owner/name`, lowercased.
        file: The workflow or action file, relative to the repository root.
        step: The step's `name`.
        reason: Why its files cannot hold a credential.
    """

    repository: str
    file: str
    step: str
    reason: str


class AllowlistError(ValueError):
    """An allowlist file is malformed."""


@dataclass(frozen=True)
class Context:
    """Everything a file is linted against besides its own text.

    Attributes:
        trusted_owners: Lowercased repository owners allowed to use any ref.
        history: The fetched WebbPulse/.github `main` history, if any.
        repository: The repository being linted, as `owner/name`, lowercased; empty
            when unknown, which matches no allowlist entry or canonical place.
        allowances: The check-grant allowlist.
        uploads: The direct upload allowlist.
        enforced: The report-only gates that fail the run instead of warning.
    """

    trusted_owners: frozenset[str]
    history: SharedHistory | None = None
    repository: str = ""
    allowances: tuple[GrantAllowance, ...] = ()
    uploads: tuple[UploadAllowance, ...] = ()
    enforced: frozenset[Gate] = frozenset()


class SharedHistory:
    """The commit history of WebbPulse/.github `main` and its tags, in a local git directory.

    The directory is fetched from GitHub with only `main` and the `v*` tags, so a
    commit that lives only in the fork network or on another branch is either absent
    or not an ancestor of `main`. Lazy fetching is disabled so an absent commit is
    never pulled in on demand.
    """

    def __init__(self, git_dir: Path, main_ref: str = MAIN_REF) -> None:
        """Bind the history to a git directory.

        Args:
            git_dir: A git repository, bare or not, holding `main` and the release tags.
            main_ref: The ref that names WebbPulse/.github `main` inside it.
        """
        self.git_dir: Path = git_dir
        self.main_ref: str = main_ref

    def _git(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run git against the history without fetching anything.

        Args:
            *arguments: The git subcommand and its arguments.

        Returns:
            The finished process, whatever its exit status.
        """
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(self.git_dir), *arguments],  # noqa: S607
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )

    def is_on_main(self, sha: str) -> bool:
        """Tell whether a commit is `main` or one of its ancestors.

        Args:
            sha: A full commit SHA.

        Returns:
            True only when the commit exists here and `git merge-base --is-ancestor`
            confirms it is reachable from `main`.
        """
        if self._git("cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
            return False
        return (
            self._git("merge-base", "--is-ancestor", sha, self.main_ref).returncode == 0
        )

    def tag_commit(self, tag: str) -> str | None:
        """Resolve a release tag to the commit it names.

        Args:
            tag: A tag name such as `v3.169.0`.

        Returns:
            The full SHA of the tagged commit, or None when there is no such tag.
        """
        result = self._git(
            "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip()


def mapping_get(node: Node | None, key: str) -> Node | None:
    """Look up a key in a YAML mapping node.

    Args:
        node: The node to search; anything but a mapping yields nothing.
        key: The scalar key to find.

    Returns:
        The value node, or None when the node is not a mapping or lacks the key.
    """
    if not isinstance(node, MappingNode):
        return None
    for key_node, value_node in node.value:
        if isinstance(key_node, ScalarNode) and key_node.value == key:
            return value_node
    return None


def mapping_items(node: Node | None) -> Iterator[tuple[ScalarNode, Node]]:
    """Iterate a YAML mapping node's entries that have scalar keys.

    Args:
        node: The node to iterate; anything but a mapping yields nothing.

    Yields:
        Each scalar key node with its value node.
    """
    if not isinstance(node, MappingNode):
        return
    for key_node, value_node in node.value:
        if isinstance(key_node, ScalarNode):
            yield key_node, value_node


def sequence_items(node: Node | None) -> Iterator[Node]:
    """Iterate a YAML sequence node's items.

    Args:
        node: The node to iterate; anything but a sequence yields nothing.

    Yields:
        Each item node.
    """
    if isinstance(node, SequenceNode):
        yield from node.value


def line_of(node: Node) -> int:
    """Return the 1-based line a node starts on.

    Args:
        node: A composed YAML node.

    Returns:
        The line number.
    """
    return node.start_mark.line + 1


def is_shared_repository(target: str) -> bool:
    """Tell whether a `uses:` target lives in the shared `WebbPulse/.github` repository.

    Args:
        target: The part of a `uses:` value before the `@`.

    Returns:
        True when the target's owner and repository are `WebbPulse/.github`, in any case.
    """
    return "/".join(target.split("/", 2)[:2]).lower() == SHARED_REPOSITORY


def trailing_version(line: str) -> str | None:
    """Read the `# vX.Y.Z` comment that follows a value on its line.

    Args:
        line: The rest of the source line after the value.

    Returns:
        The version tag, or None when the line carries no such comment.
    """
    match = VERSION_COMMENT.match(line)
    return match.group(1) if match else None


def commit_problem(subject: str, sha: str, history: SharedHistory | None) -> str | None:
    """Check that a full SHA is a commit on WebbPulse/.github `main`.

    Args:
        subject: How to name the value in the message.
        sha: The value, already known to be 40 hex characters.
        history: The fetched `main` history, or None when none was given.

    Returns:
        Why the commit cannot be accepted, or None when it is on `main`.
    """
    if history is None:
        return (
            f"{subject} cannot be verified: pass --shared-history with a fetch of "
            "WebbPulse/.github main to prove the commit is on main"
        )
    if not history.is_on_main(sha):
        return (
            f"{subject} is not a commit on WebbPulse/.github main; a SHA from another "
            "branch or a fork resolves on GitHub but was never released"
        )
    return None


def shared_pin_problem(
    reference: str, ref: str, version: str | None, history: SharedHistory | None
) -> Problem | None:
    """Decide whether a `WebbPulse/.github` reference is pinned to a released commit.

    Args:
        reference: The whole `uses:` value.
        ref: The part after the `@`.
        version: The `# vX.Y.Z` comment on the same line, if any.
        history: The fetched `main` history, or None when none was given.

    Returns:
        Why the reference is rejected, or None when it is a released commit on `main`.
    """
    if ref == FLOATING_SHARED_REF:
        return Problem(
            f"`{reference}` floats on `@{FLOATING_SHARED_REF}`; pin it to {PIN_FORMAT}",
            gate="shared-sha",
        )
    if not FULL_SHA.fullmatch(ref):
        return Problem(f"`{reference}` must pin WebbPulse/.github to {PIN_FORMAT}")
    if version is None:
        return Problem(
            f"`{reference}` needs its release tag in a trailing `# vX.Y.Z` comment"
        )
    problem = commit_problem(f"`{reference}`", ref, history)
    if problem is not None:
        return Problem(problem)
    if history is not None and history.tag_commit(version) != ref:
        return Problem(
            f"`{reference}` is commented `# {version}`, but that release tag does not "
            "name this commit"
        )
    return None


def image_problem(reference: str) -> Problem | None:
    """Decide whether a `docker://` reference pins its image by digest.

    Args:
        reference: The value of a `uses:` key, starting `docker://`.

    Returns:
        Why the reference is rejected, or None when it pins a `sha256` digest.
    """
    _, _, digest = reference.partition("@")
    if IMAGE_DIGEST.fullmatch(digest):
        return None
    return Problem(f"`{reference}` must pin the image by digest (`@sha256:<64 hex>`)")


def pin_problem(
    reference: str,
    trusted_owners: frozenset[str],
    version: str | None = None,
    history: SharedHistory | None = None,
) -> Problem | None:
    """Decide whether a `uses:` reference is pinned well enough.

    Args:
        reference: The value of a `uses:` key.
        trusted_owners: Lowercased repository owners allowed to use any ref.
        version: The `# vX.Y.Z` comment on the same line, if any.
        history: The fetched WebbPulse/.github `main` history, if any.

    Returns:
        Why the reference is rejected, or None when it is acceptable.
    """
    if reference.startswith("./"):
        return None
    if reference.startswith("docker://"):
        return image_problem(reference)
    target, separator, ref = reference.partition("@")
    if not separator or not ref:
        return Problem(f"`{reference}` has no ref; pin it to a full commit SHA")
    if is_shared_repository(target):
        return shared_pin_problem(reference, ref, version, history)
    owner = target.split("/", 1)[0].lower()
    if owner in trusted_owners:
        return None
    if FULL_SHA.fullmatch(ref):
        return None
    return Problem(
        f"`{reference}` must be pinned to a full 40 character commit SHA, with the version in a trailing comment"
    )


def tooling_ref_problem(
    value: ScalarNode, history: SharedHistory | None
) -> Problem | None:
    """Decide whether a literal `tooling-ref` names a commit on WebbPulse/.github `main`.

    Args:
        value: The `tooling-ref` value or default.
        history: The fetched `main` history, if any.

    Returns:
        Why the value is rejected, or None when it is empty, an expression supplied at
        run time, or a full SHA on `main`. Every problem belongs to the report-only
        SHA requirement.
    """
    text = value.value.strip()
    if not text or "${{" in text:
        return None
    subject = f"`{TOOLING_REF_INPUT}: {text}`"
    if not FULL_SHA.fullmatch(text):
        return Problem(
            f"{subject} must be a full 40 character commit SHA on WebbPulse/.github main",
            gate="shared-sha",
        )
    problem = commit_problem(subject, text, history)
    return Problem(problem, gate="shared-sha") if problem is not None else None


def tooling_ref_nodes(document: Node, workflow: bool) -> Iterator[ScalarNode]:
    """Collect every literal `tooling-ref` a file passes or declares as a default.

    Args:
        document: The file's root node.
        workflow: True for a workflow file, False for an action.

    Yields:
        Each `tooling-ref` passed under `with:` to a WebbPulse/.github reusable
        workflow or action, and each `tooling-ref` input default the file declares.
    """
    if workflow:
        triggers_node = mapping_get(document, "on")
        inputs = mapping_get(mapping_get(triggers_node, "workflow_call"), "inputs")
        callers: list[Node] = []
        for _, job in mapping_items(mapping_get(document, "jobs")):
            callers.append(job)
            callers.extend(sequence_items(mapping_get(job, "steps")))
    else:
        inputs = mapping_get(document, "inputs")
        callers = list(
            sequence_items(mapping_get(mapping_get(document, "runs"), "steps"))
        )
    default = mapping_get(mapping_get(inputs, TOOLING_REF_INPUT), "default")
    if isinstance(default, ScalarNode):
        yield default
    for caller in callers:
        uses = mapping_get(caller, "uses")
        if not isinstance(uses, ScalarNode):
            continue
        if not is_shared_repository(uses.value.partition("@")[0]):
            continue
        passed = mapping_get(mapping_get(caller, "with"), TOOLING_REF_INPUT)
        if isinstance(passed, ScalarNode):
            yield passed


def uses_nodes_in_workflow(document: Node) -> Iterator[ScalarNode]:
    """Collect every `uses:` value in a workflow document.

    Args:
        document: The workflow's root node.

    Yields:
        The scalar node of each job-level and step-level `uses:`.
    """
    for _, job in mapping_items(mapping_get(document, "jobs")):
        job_uses = mapping_get(job, "uses")
        if isinstance(job_uses, ScalarNode):
            yield job_uses
        for step in sequence_items(mapping_get(job, "steps")):
            step_uses = mapping_get(step, "uses")
            if isinstance(step_uses, ScalarNode):
                yield step_uses


def uses_nodes_in_action(document: Node) -> Iterator[ScalarNode]:
    """Collect every `uses:` value in a composite action document.

    Args:
        document: The action's root node.

    Yields:
        The scalar node of each step-level `uses:` under `runs.steps`.
    """
    for step in sequence_items(mapping_get(mapping_get(document, "runs"), "steps")):
        step_uses = mapping_get(step, "uses")
        if isinstance(step_uses, ScalarNode):
            yield step_uses


def triggers(document: Node) -> frozenset[str]:
    """Name the events a workflow runs on.

    Args:
        document: The workflow's root node.

    Returns:
        The event names under `on:`, whether written as a scalar, a list or a mapping.
    """
    on = mapping_get(document, "on")
    if isinstance(on, ScalarNode):
        return frozenset({on.value})
    if isinstance(on, SequenceNode):
        return frozenset(
            item.value for item in on.value if isinstance(item, ScalarNode)
        )
    return frozenset(key.value for key, _ in mapping_items(on))


def is_reusable_only(document: Node) -> bool:
    """Tell whether a workflow can only be called by another workflow.

    A reusable workflow never runs with more than its caller grants, so the caller's
    top-level `permissions` already bounds it.

    Args:
        document: The workflow's root node.

    Returns:
        True when `workflow_call` is the workflow's only trigger.
    """
    return triggers(document) == frozenset({"workflow_call"})


def structure_findings(path: str, document: Node) -> Iterator[Finding]:
    """Check a workflow for top-level permissions and per-job timeouts.

    Args:
        path: The workflow's path, for the findings.
        document: The workflow's root node.

    Yields:
        A finding when the workflow has no top-level `permissions`, unless every job
        declares its own or the workflow is reusable only, and one for each job with
        `steps:` that lacks `timeout-minutes`.
    """
    jobs = list(mapping_items(mapping_get(document, "jobs")))
    every_job_scoped = bool(jobs) and all(
        mapping_get(job, "permissions") is not None for _, job in jobs
    )
    if (
        mapping_get(document, "permissions") is None
        and not every_job_scoped
        and not is_reusable_only(document)
    ):
        yield Finding(
            path,
            1,
            "the workflow must declare top-level `permissions` (least privilege, e.g. `contents: read`)",
        )
    for job_key, job in jobs:
        if (
            mapping_get(job, "steps") is not None
            and mapping_get(job, "timeout-minutes") is None
        ):
            yield Finding(
                path,
                line_of(job_key),
                f"job `{job_key.value}` runs steps but declares no `timeout-minutes`",
            )


def is_workflow(path: PurePosixPath) -> bool:
    """Tell whether a repository path is a GitHub Actions workflow file.

    Args:
        path: A path relative to the repository root.

    Returns:
        True for a YAML file directly under `.github/workflows`.
    """
    return path.parent == WORKFLOWS_DIRECTORY and path.suffix in YAML_SUFFIXES


def is_action(path: PurePosixPath) -> bool:
    """Tell whether a repository path is an action metadata file.

    Args:
        path: A path relative to the repository root.

    Returns:
        True for a file named `action.yml` or `action.yaml`.
    """
    return path.name in ACTION_FILE_NAMES


def load_tables(path: Path, table: str) -> list[object]:
    """Read one array of tables from an allowlist file.

    Args:
        path: The TOML file.
        table: The array's name.

    Returns:
        The entries, not yet validated.

    Raises:
        AllowlistError: When the file does not parse or the name is not an array.
    """
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        message = f"cannot read the allowlist {path}: {error}"
        raise AllowlistError(message) from error
    entries: object = data.get(table, [])
    if not isinstance(entries, list):
        message = f"{path}: `{table}` must be an array of tables"
        raise AllowlistError(message)
    return list(entries)


def text_fields(where: str, entry: object, keys: Sequence[str]) -> dict[str, str]:
    """Read the required text fields of one allowlist table.

    Args:
        where: The entry's place, for the error message.
        entry: The parsed table.
        keys: The fields it must have.

    Returns:
        The stripped text of each field.

    Raises:
        AllowlistError: When a field is missing, empty or of the wrong type.
    """
    if not isinstance(entry, dict):
        message = f"{where} must be a table"
        raise AllowlistError(message)
    fields: dict[str, str] = {}
    for key in keys:
        value: object = entry.get(key)
        if not isinstance(value, str) or not value.strip():
            message = f"{where} needs a non-empty `{key}`"
            raise AllowlistError(message)
        fields[key] = value.strip()
    return fields


def load_uploads(path: Path) -> tuple[UploadAllowance, ...]:
    """Read the direct upload allowlist.

    Args:
        path: A TOML file of `[[upload]]` tables, each with `repository`, `file`,
            `step` and `reason`.

    Returns:
        The allowances, in file order.

    Raises:
        AllowlistError: When the file does not parse or an entry is incomplete.
    """
    keys = ("repository", "file", "step", "reason")
    allowances: list[UploadAllowance] = []
    for index, entry in enumerate(load_tables(path, "upload"), start=1):
        fields = text_fields(f"{path}: upload {index}", entry, keys)
        allowances.append(
            UploadAllowance(
                repository=fields["repository"].lower(),
                file=fields["file"],
                step=fields["step"],
                reason=fields["reason"],
            )
        )
    return tuple(allowances)


def load_allowlist(path: Path) -> tuple[GrantAllowance, ...]:
    """Read the check-grant allowlist.

    Args:
        path: A TOML file of `[[grant]]` tables, each with `repository`, `workflow`,
            `job`, `permissions` and `reason`.

    Returns:
        The allowances, in file order.

    Raises:
        AllowlistError: When the file does not parse or an entry is incomplete.
    """
    return tuple(
        parse_allowance(path, index, entry)
        for index, entry in enumerate(load_tables(path, "grant"), start=1)
    )


def parse_allowance(path: Path, index: int, entry: object) -> GrantAllowance:
    """Validate one `[[grant]]` table of the allowlist.

    Args:
        path: The allowlist file, for the error message.
        index: The entry's 1-based position.
        entry: The parsed table.

    Returns:
        The allowance.

    Raises:
        AllowlistError: When a field is missing, empty or of the wrong type.
    """
    where = f"{path}: grant {index}"
    fields = text_fields(where, entry, ("repository", "workflow", "job", "reason"))
    scopes: object = entry.get("permissions") if isinstance(entry, dict) else None
    if (
        not isinstance(scopes, list)
        or not scopes
        or not all(isinstance(scope, str) and scope in CHECK_GRANTS for scope in scopes)
    ):
        message = (
            f"{where} needs `permissions`, a non-empty list of `checks` and `statuses`"
        )
        raise AllowlistError(message)
    return GrantAllowance(
        repository=fields["repository"].lower(),
        workflow=fields["workflow"],
        job=fields["job"],
        permissions=frozenset(str(scope) for scope in scopes),
        reason=fields["reason"],
    )


def granted_scopes(permissions: Node | None) -> frozenset[str]:
    """Name the check scopes a `permissions` value grants at `write`.

    Args:
        permissions: A `permissions` node: `write-all`, `read-all`, or a mapping.

    Returns:
        The subset of `checks` and `statuses` granted `write`.
    """
    if isinstance(permissions, ScalarNode):
        return CHECK_GRANTS if permissions.value.strip() == "write-all" else frozenset()
    return frozenset(
        key.value
        for key, value in mapping_items(permissions)
        if key.value in CHECK_GRANTS
        and isinstance(value, ScalarNode)
        and value.value.strip() == "write"
    )


def shared_workflow_path(uses: Node | None) -> str | None:
    """Name the WebbPulse/.github workflow file a job-level `uses:` calls.

    Args:
        uses: The job's `uses:` node.

    Returns:
        The workflow path inside WebbPulse/.github, such as
        `.github/workflows/e2e.yml`, or None when the job calls anything else.
    """
    if not isinstance(uses, ScalarNode):
        return None
    target = uses.value.strip().partition("@")[0]
    if not is_shared_repository(target):
        return None
    return target.split("/", 2)[2] if target.count("/") >= 2 else None


def allowed_scopes(
    context: Context, workflow: str, job: str, uses: Node | None
) -> frozenset[str]:
    """Name the check scopes the allowlist lets a job hold at `write`.

    A job that calls a WebbPulse/.github reusable workflow may pass it the scopes
    the allowlist grants that workflow's own jobs, since only that reviewed,
    pinned code runs with them.

    Args:
        context: The lint context with the allowlist and repository.
        workflow: The job's workflow file.
        job: The job's key.
        uses: The job's `uses:` node, if it calls a reusable workflow.

    Returns:
        The scopes allowed.
    """
    callee = shared_workflow_path(uses)
    scopes: set[str] = set()
    for allowance in context.allowances:
        own = (
            allowance.repository == context.repository
            and allowance.workflow == workflow
            and allowance.job == job
        )
        passed = (
            callee is not None
            and allowance.repository == SHARED_REPOSITORY
            and allowance.workflow == callee
        )
        if own or passed:
            scopes |= allowance.permissions
    return frozenset(scopes)


def grant_findings(path: str, document: Node, context: Context) -> Iterator[Finding]:
    """Check every job's effective `checks` and `statuses` grants against the allowlist.

    Args:
        path: The workflow's path, relative to the repository root.
        document: The workflow's root node.
        context: The lint context.

    Yields:
        A finding on each job whose effective permissions, its own or else the
        workflow's, grant a check scope at `write` that the allowlist does not.
    """
    workflow_permissions = mapping_get(document, "permissions")
    for job_key, job in mapping_items(mapping_get(document, "jobs")):
        own = mapping_get(job, "permissions")
        source = (
            "its `permissions`" if own is not None else "the workflow's `permissions`"
        )
        held = granted_scopes(own if own is not None else workflow_permissions)
        uses = mapping_get(job, "uses")
        excess = held - allowed_scopes(context, path, job_key.value, uses)
        if not excess:
            continue
        scopes = ", ".join(f"`{scope}: write`" for scope in sorted(excess))
        verb = "passes" if uses is not None else "holds"
        problem = Problem(
            f"job `{job_key.value}` {verb} {scopes} through {source} but is not on the "
            "check-grant allowlist; any job with that grant can post a required check "
            "as GitHub Actions (SEC-75)",
            gate="check-grants",
        )
        yield place(path, job_key, problem, context)


def could_be(name: str, required: str) -> bool:
    """Tell whether a job or workflow name equals, or may render as, a required check.

    Args:
        name: The name as written, possibly with `${{ }}` expressions.
        required: A required check name.

    Returns:
        True when the literal name equals the required name, ignoring case, or when
        the name has expressions and its literal text fits around the required name.
    """
    if "${{" not in name:
        return name.strip().casefold() == required.casefold()
    parts = (re.escape(part) for part in EXPRESSION.split(name.strip()))
    pattern = ".*".join(parts)
    return re.fullmatch(pattern, required, flags=re.IGNORECASE) is not None


def is_canonical(path: str, job: str | None, required: str, context: Context) -> bool:
    """Tell whether a required check name sits in its canonical place.

    Args:
        path: The workflow file.
        job: The job's key, or None for the workflow's own `name`.
        required: The required check name the name matches.
        context: The lint context with the repository.

    Returns:
        True for the `all-checks-passed` job of `ci.yml`, and for anything in
        WebbPulse/.github's `e2e.yml` named `e2e (staging)`.
    """
    if required == ALL_CHECKS_PASSED:
        return path == CI_WORKFLOW and job == ALL_CHECKS_PASSED
    return context.repository == SHARED_REPOSITORY and path == SHARED_E2E_WORKFLOW


def name_findings(path: str, document: Node, context: Context) -> Iterator[Finding]:
    """Check job and workflow names for required check names outside their places.

    Args:
        path: The workflow's path, relative to the repository root.
        document: The workflow's root node.
        context: The lint context.

    Yields:
        A finding for the workflow `name` or a job's name (its `name`, or its key
        when it has none) that equals a required check name, or may render as one
        through an expression. A reusable-only workflow is skipped: its jobs report
        as `<caller job> / <job>`, so their names cannot match a required check.
    """
    if is_reusable_only(document):
        return
    candidates: list[tuple[Node, str, str | None]] = []
    workflow_name = mapping_get(document, "name")
    if isinstance(workflow_name, ScalarNode):
        candidates.append((workflow_name, workflow_name.value, None))
    for job_key, job in mapping_items(mapping_get(document, "jobs")):
        job_name = mapping_get(job, "name")
        if isinstance(job_name, ScalarNode):
            candidates.append((job_name, job_name.value, job_key.value))
        else:
            candidates.append((job_key, job_key.value, job_key.value))
    for node, name, job in candidates:
        for required in REQUIRED_CHECK_NAMES:
            if not could_be(name, required) or is_canonical(
                path, job, required, context
            ):
                continue
            owner = "the workflow" if job is None else f"job `{job}`"
            problem = Problem(
                f"{owner} is named `{name}`, which can report the required check "
                f"`{required}`; only {canonical_place(required)} may use that name "
                "(SEC-75)",
                gate="check-grants",
            )
            yield place(path, node, problem, context)


def canonical_place(required: str) -> str:
    """Describe where a required check name may appear.

    Args:
        required: A required check name.

    Returns:
        The canonical place, in words.
    """
    if required == ALL_CHECKS_PASSED:
        return "the `all-checks-passed` job of `.github/workflows/ci.yml`"
    return "WebbPulse/.github's `.github/workflows/e2e.yml`"


def scalar_text(node: Node | None) -> str:
    """Return a scalar node's text.

    Args:
        node: The node; anything but a scalar yields nothing.

    Returns:
        The text, or an empty string.
    """
    return node.value if isinstance(node, ScalarNode) else ""


def steps_with_scopes(document: Node) -> Iterator[tuple[Node, tuple[Node, ...]]]:
    """Collect every step of a workflow or composite action.

    Args:
        document: The file's root node.

    Yields:
        Each step with the nodes whose `env` it sees: the workflow, the job and itself.
    """
    for step in sequence_items(mapping_get(mapping_get(document, "runs"), "steps")):
        yield step, (step,)
    for _, job in mapping_items(mapping_get(document, "jobs")):
        for step in sequence_items(mapping_get(job, "steps")):
            yield step, (document, job, step)


def prints_secret(command: str, secrets: frozenset[str]) -> bool:
    """Tell whether a shell line prints a secret to the log.

    Args:
        command: One command line, with its continuations joined.
        secrets: The variables whose value comes from a secret.

    Returns:
        True for an `echo` or `printf` of a secret expression or variable, unless it
        masks the value or sends it to a pipe or a file.
    """
    match = PRINT_COMMAND.search(command)
    if match is None or "::add-mask::" in command:
        return False
    rest = match["rest"]
    if REDIRECT.search(QUOTED.sub("", rest)):
        return False
    shown = {found["braced"] or found["bare"] for found in VARIABLE.finditer(rest)}
    return bool(SECRET_EXPRESSION.search(rest)) or not shown.isdisjoint(secrets)


def log_problems(step: Node, scopes: tuple[Node, ...]) -> Iterator[tuple[Node, str]]:
    """Find what would put a credential in a step's log or test report.

    Args:
        step: The step.
        scopes: The nodes whose `env` the step sees.

    Yields:
        The node to report on and what is wrong, at most once per kind.
    """
    run = mapping_get(step, "run")
    script = re.sub(r"\\\n\s*", " ", scalar_text(run))
    lines = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    if run is not None:
        shell = scalar_text(mapping_get(step, "shell"))
        if any(COMMAND_TRACE.search(line) for line in (shell, *lines)):
            yield (
                run,
                "the script traces its commands (`set -x`), which prints every expanded secret",
            )
        secrets = frozenset(
            name.value
            for scope in scopes
            for name, value in mapping_items(mapping_get(scope, "env"))
            if SECRET_EXPRESSION.search(scalar_text(value))
        )
        if any(prints_secret(line, secrets) for line in lines):
            yield (
                run,
                "the script prints a variable that holds a secret; mask it with `::add-mask::` and do not print it",
            )
    if run is not None and any(
        ENVIRONMENT_FILE.search(line) and CREDENTIAL_ASSIGNMENT.search(line)
        for line in lines
    ):
        yield (
            run,
            "the script writes a password, token or secret to `$GITHUB_ENV`, which hands it to every later step of the job; pass it through the step's `env` or a step output instead (PLAT-1023)",
        )
    message = "pytest shows local variables or long tracebacks, which puts credentials in the log and the junit report; use `--tb=short`"
    if run is not None and any(
        "pytest" in line
        and (VERBOSE_PYTEST.search(line) or SHOW_LOCALS_FLAG.search(line))
        for line in lines
    ):
        yield run, message
    for key, value in mapping_items(mapping_get(step, "with")):
        text = scalar_text(value)
        if "pytest" in key.value and (
            VERBOSE_PYTEST.search(text) or SHOW_LOCALS_FLAG.search(text)
        ):
            yield value, message


def artifact_findings(path: str, document: Node, context: Context) -> Iterator[Finding]:
    """Check that artifacts are scanned and that scripts keep credentials out of logs.

    Args:
        path: The workflow or action file, relative to the repository root.
        document: The file's root node.
        context: The lint context with the upload allowlist.

    Yields:
        A finding for each direct `actions/upload-artifact` off the allowlist, and for
        each script or pytest argument that would log a credential.
    """
    for _, job in mapping_items(mapping_get(document, "jobs")):
        for key, value in mapping_items(mapping_get(job, "with")):
            text = scalar_text(value)
            if "pytest" in key.value and (
                VERBOSE_PYTEST.search(text) or SHOW_LOCALS_FLAG.search(text)
            ):
                message = f"`{key.value}` makes pytest show local variables or long tracebacks, which puts credentials in the log and the junit report; use `--tb=short`"
                yield place(path, value, Problem(message, "artifact-uploads"), context)
    for step, scopes in steps_with_scopes(document):
        uses = mapping_get(step, "uses")
        name = scalar_text(mapping_get(step, "name")).strip()
        allowed = any(
            (entry.repository, entry.file, entry.step)
            == (context.repository, path, name)
            for entry in context.uploads
        )
        if (
            uses is not None
            and scalar_text(uses).partition("@")[0].strip().lower() == UPLOAD_ACTION
            and not allowed
        ):
            message = (
                f"`{UPLOAD_ACTION}` uploads files nothing has scanned for credentials; use "
                "WebbPulse/.github/actions/scanned-upload, or add the step to "
                "upload-allowlist.toml with the reason (PLAT-1014)"
            )
            yield place(path, uses, Problem(message, "artifact-uploads"), context)
        for node, message in log_problems(step, scopes):
            yield place(path, node, Problem(message, "artifact-uploads"), context)


def place(path: str, node: Node, problem: Problem, context: Context) -> Finding:
    """Turn a problem into a finding on the node's line.

    Args:
        path: The file, relative to the repository root.
        node: The node the problem is about.
        problem: What is wrong.
        context: The lint context, naming the enforced gates.

    Returns:
        An error, or a warning when the problem belongs to a gate that is still
        report-only.
    """
    report_only = problem.gate is not None and problem.gate not in context.enforced
    level: Level = "warning" if report_only else "error"
    return Finding(path, line_of(node), problem.message, level)


def lint_file(root: Path, path: PurePosixPath, context: Context) -> list[Finding]:
    """Lint one workflow or action file.

    Args:
        root: The repository root.
        path: The file, relative to the root.
        context: What the file is linted against.

    Returns:
        Every finding in the file, in document order.
    """
    text = (root / path).read_text(encoding="utf-8")
    try:
        document = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        line = mark.line + 1 if isinstance(mark, yaml.Mark) else 1
        return [Finding(str(path), line, f"the file is not valid YAML: {error}")]
    if document is None:
        return []
    findings: list[Finding] = []
    lines = text.splitlines()
    workflow = is_workflow(path)
    uses = (
        uses_nodes_in_workflow(document) if workflow else uses_nodes_in_action(document)
    )
    for node in uses:
        rest = lines[node.end_mark.line][node.end_mark.column :]
        problem = pin_problem(
            node.value, context.trusted_owners, trailing_version(rest), context.history
        )
        if problem is not None:
            findings.append(place(str(path), node, problem, context))
    for node in tooling_ref_nodes(document, workflow):
        problem = tooling_ref_problem(node, context.history)
        if problem is not None:
            findings.append(place(str(path), node, problem, context))
    findings.extend(artifact_findings(str(path), document, context))
    if workflow:
        findings.extend(structure_findings(str(path), document))
        findings.extend(grant_findings(str(path), document, context))
        findings.extend(name_findings(str(path), document, context))
    return sorted(findings, key=lambda finding: finding.line)


def discover(root: Path) -> list[PurePosixPath]:
    """List the tracked workflow and action files of a git repository.

    Args:
        root: The repository root.

    Returns:
        The repository-relative paths, sorted.

    Raises:
        subprocess.CalledProcessError: When `git ls-files` fails.
    """
    listing = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    paths = (PurePosixPath(entry) for entry in listing.split("\0") if entry)
    return sorted(path for path in paths if is_workflow(path) or is_action(path))


def parse_owners(raw: str) -> frozenset[str]:
    """Parse a comma or whitespace separated list of repository owners.

    Args:
        raw: The owners as given on the command line.

    Returns:
        The lowercased owner names.
    """
    return frozenset(owner.lower() for owner in re.split(r"[\s,]+", raw) if owner)


def parse_flag(raw: str) -> bool:
    """Parse a boolean flag the way a composite action passes it.

    Args:
        raw: The flag's text, such as `true` or `false`.

    Returns:
        True for `true`, `1` or `yes`, in any case; False otherwise.
    """
    return raw.strip().lower() in {"true", "1", "yes"}


def main(argv: Sequence[str] | None = None) -> int:
    """Lint every tracked workflow and action file under a repository root.

    Args:
        argv: Command line arguments; defaults to `sys.argv[1:]`.

    Returns:
        0 when no error was found, 1 otherwise. Warnings alone return 0.
    """
    parser = argparse.ArgumentParser(
        description="Lint workflow and action files against the WebbPulse CI standard."
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--trusted-owners", default="WebbPulse")
    parser.add_argument(
        "--shared-history",
        type=Path,
        default=None,
        help="A git directory holding WebbPulse/.github main and its v* tags.",
    )
    parser.add_argument("--shared-main-ref", default=MAIN_REF)
    parser.add_argument(
        "--enforce-shared-sha",
        default="false",
        help="Whether a floating @v3 or unverified tooling-ref fails instead of warning.",
    )
    parser.add_argument(
        "--repository",
        default="",
        help="The repository being linted, as owner/name, for the check-grant rules.",
    )
    parser.add_argument("--grant-allowlist", type=Path, default=DEFAULT_GRANT_ALLOWLIST)
    parser.add_argument(
        "--enforce-check-grants",
        default="false",
        help="Whether check-grant and required-name findings fail instead of warning.",
    )
    parser.add_argument(
        "--upload-allowlist", type=Path, default=DEFAULT_UPLOAD_ALLOWLIST
    )
    parser.add_argument(
        "--enforce-artifact-uploads",
        default="false",
        help="Whether direct uploads and scripts that log credentials fail instead of warning.",
    )
    arguments = parser.parse_args(argv)
    root: Path = arguments.repo_root
    shared_history: Path | None = arguments.shared_history
    history = (
        SharedHistory(shared_history, arguments.shared_main_ref)
        if shared_history is not None
        else None
    )
    enforced: set[Gate] = set()
    if parse_flag(arguments.enforce_shared_sha):
        enforced.add("shared-sha")
    if parse_flag(arguments.enforce_check_grants):
        enforced.add("check-grants")
    if parse_flag(arguments.enforce_artifact_uploads):
        enforced.add("artifact-uploads")
    try:
        allowances = load_allowlist(arguments.grant_allowlist)
        uploads = load_uploads(arguments.upload_allowlist)
    except AllowlistError as error:
        print(
            f"::error::{error}" if os.environ.get("GITHUB_ACTIONS") == "true" else error
        )
        return 1
    context = Context(
        trusted_owners=parse_owners(arguments.trusted_owners),
        history=history,
        repository=str(arguments.repository).strip().lower(),
        allowances=allowances,
        uploads=uploads,
        enforced=frozenset(enforced),
    )
    annotate = os.environ.get("GITHUB_ACTIONS") == "true"
    paths = discover(root)
    findings = [finding for path in paths for finding in lint_file(root, path, context)]
    for finding in findings:
        print(finding.annotation() if annotate else finding.render())
    errors = sum(1 for finding in findings if finding.level == "error")
    warnings = len(findings) - errors
    print(
        f"Checked {len(paths)} workflow and action files: {errors} errors, {warnings} warnings."
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
