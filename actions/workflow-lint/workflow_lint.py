"""Enforce the WebbPulse CI standard on workflow and composite action files.

Three rules, on top of what actionlint already checks:

* Every `uses:` reference pins a full 40 character commit SHA, a `docker://` image
  pins a `sha256` digest, and only local `./` paths and repositories owned by a
  trusted owner may use a tag or branch.
* Every `uses:` of a `WebbPulse/.github` action or reusable workflow calls it at
  `@v3`, so a caller pinned to an old SHA or tag cannot silently miss the shared
  checks added since.
* Every workflow declares top-level `permissions` (or scopes every job itself, or
  is reusable only and so bounded by its caller), and every job that runs `steps:`
  declares `timeout-minutes`.

Findings print as `path:line: message`, and as GitHub error annotations when the
script runs inside GitHub Actions. The exit status is 1 when anything was found.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

FULL_SHA = re.compile(r"[0-9a-f]{40}")
IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
WORKFLOWS_DIRECTORY = PurePosixPath(".github/workflows")
ACTION_FILE_NAMES = frozenset({"action.yml", "action.yaml"})
YAML_SUFFIXES = frozenset({".yml", ".yaml"})
SHARED_REPOSITORY: Final[str] = "webbpulse/.github"
SHARED_REF: Final[str] = "v3"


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

    def render(self) -> str:
        """Format the finding as a plain `path:line: message` line.

        Returns:
            The finding as one line of text.
        """
        return f"{self.path}:{self.line}: {self.message}"

    def annotation(self) -> str:
        """Format the finding as a GitHub Actions error annotation.

        Returns:
            The workflow command that annotates the line in the pull request.
        """
        return f"::error file={self.path},line={self.line}::{self.message}"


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


def pin_problem(reference: str, trusted_owners: frozenset[str]) -> str | None:
    """Decide whether a `uses:` reference is pinned well enough.

    Args:
        reference: The value of a `uses:` key.
        trusted_owners: Lowercased repository owners allowed to use any ref.

    Returns:
        Why the reference is rejected, or None when it is acceptable.
    """
    if reference.startswith("./"):
        return None
    if reference.startswith("docker://"):
        _, _, digest = reference.partition("@")
        if IMAGE_DIGEST.fullmatch(digest):
            return None
        return f"`{reference}` must pin the image by digest (`@sha256:<64 hex>`)"
    target, separator, ref = reference.partition("@")
    if not separator or not ref:
        return f"`{reference}` has no ref; pin it to a full commit SHA"
    if is_shared_repository(target) and ref != SHARED_REF:
        return (
            f"`{reference}` must call WebbPulse/.github at `@{SHARED_REF}`; "
            "a SHA or other tag misses every shared check added since it was cut"
        )
    owner = target.split("/", 1)[0].lower()
    if owner in trusted_owners:
        return None
    if FULL_SHA.fullmatch(ref):
        return None
    return f"`{reference}` must be pinned to a full 40 character commit SHA, with the version in a trailing comment"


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


def lint_file(
    root: Path, path: PurePosixPath, trusted_owners: frozenset[str]
) -> list[Finding]:
    """Lint one workflow or action file.

    Args:
        root: The repository root.
        path: The file, relative to the root.
        trusted_owners: Lowercased repository owners allowed to use any ref.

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
    workflow = is_workflow(path)
    uses = (
        uses_nodes_in_workflow(document) if workflow else uses_nodes_in_action(document)
    )
    for node in uses:
        problem = pin_problem(node.value, trusted_owners)
        if problem is not None:
            findings.append(Finding(str(path), line_of(node), problem))
    if workflow:
        findings.extend(structure_findings(str(path), document))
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


def main(argv: Sequence[str] | None = None) -> int:
    """Lint every tracked workflow and action file under a repository root.

    Args:
        argv: Command line arguments; defaults to `sys.argv[1:]`.

    Returns:
        0 when nothing was found, 1 otherwise.
    """
    parser = argparse.ArgumentParser(
        description="Lint workflow and action files against the WebbPulse CI standard."
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--trusted-owners", default="WebbPulse")
    arguments = parser.parse_args(argv)
    root: Path = arguments.repo_root
    trusted_owners = parse_owners(arguments.trusted_owners)
    annotate = os.environ.get("GITHUB_ACTIONS") == "true"
    paths = discover(root)
    findings = [
        finding for path in paths for finding in lint_file(root, path, trusted_owners)
    ]
    for finding in findings:
        print(finding.annotation() if annotate else finding.render())
    print(f"Checked {len(paths)} workflow and action files: {len(findings)} findings.")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
