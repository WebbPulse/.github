"""Report changes to the reusable workflows that would break a caller within one major.

Callers of WebbPulse/.github pin a commit or a tag of the current major, and bumps between
those pins are meant to need no other edit. That holds only while every commit keeps the
`on.workflow_call` contract of the commit before it, so this tool compares two commits and
reports what a caller of the older one could no longer do on the newer one:

- a reusable workflow that is gone, or is no longer callable
- an input, secret or output that was removed or renamed
- an input or secret that callers must now pass, whether it is new or used to be optional
- an input whose type changed

A required input is reported even when it declares a default, because GitHub refuses a call
that leaves a required input out and never uses its default.

A new boolean input that defaults to off on an existing workflow is reported as a notice and
never fails the run. Callers get such a feature only by editing their workflows, so a fleet
feature should default to on.

A pull request titled `..., release X.0.0` starts a new major and may break the contract.

The exit status is 0 when the contract holds or findings are only reported, 1 when
`--enforce` is given and the contract is broken, and 2 when a commit could not be read.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

import yaml

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

WORKFLOWS = ".github/workflows"
SUFFIXES = frozenset({".yml", ".yaml"})
MAJOR_RELEASE = re.compile(r", release \d+\.0\.0( \(#\d+\))?$")

type Level = Literal["breaking", "opt-in"]


class ContractError(RuntimeError):
    """A commit or one of its workflows could not be read."""


@dataclass(frozen=True)
class Parameter:
    """One input or secret of a reusable workflow.

    Attributes:
        type: The declared type; secrets are always strings.
        required: Whether a caller must pass it.
        default_on: Whether a boolean input defaults to true.
    """

    type: str
    required: bool
    default_on: bool


@dataclass(frozen=True)
class Contract:
    """What a caller of one reusable workflow relies on.

    Attributes:
        inputs: The inputs by name.
        secrets: The secrets by name.
        outputs: The output names.
    """

    inputs: Mapping[str, Parameter] = field(default_factory=dict)
    secrets: Mapping[str, Parameter] = field(default_factory=dict)
    outputs: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Finding:
    """One contract change worth reporting.

    Attributes:
        level: `breaking` for a change that breaks callers, `opt-in` for a feature that is
            off unless a caller edits its workflow.
        workflow: The workflow file name.
        message: What changed.
    """

    level: Level
    workflow: str
    message: str


def _mapping(value: object, where: str) -> dict[str, object]:
    """Read a YAML mapping, taking an empty value as an empty mapping.

    Args:
        value: The parsed value.
        where: What the value is, for the error.

    Returns:
        The mapping with its keys as strings.

    Raises:
        ContractError: When the value is something else.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        message = f"{where} is not a mapping"
        raise ContractError(message)
    return {str(key): item for key, item in value.items()}


def _parameters(value: object, where: str) -> dict[str, Parameter]:
    """Read the inputs or secrets of a workflow_call trigger.

    Args:
        value: The parsed inputs or secrets block.
        where: What the block is, for the error.

    Returns:
        The parameters by name.

    Raises:
        ContractError: When the block or an entry is malformed.
    """
    parameters: dict[str, Parameter] = {}
    for name, raw in _mapping(value, where).items():
        entry = _mapping(raw, f"{where}.{name}")
        parameters[name] = Parameter(
            type=str(entry.get("type", "string")),
            required=entry.get("required") is True,
            default_on=entry.get("default") is True,
        )
    return parameters


def parse_contract(text: str, name: str) -> Contract | None:
    """Read the workflow_call contract of one workflow.

    Args:
        text: The workflow file's contents.
        name: The workflow file name, for errors.

    Returns:
        The contract, or None when other workflows cannot call this one.

    Raises:
        ContractError: When the file is not a readable workflow.
    """
    try:
        document: object = yaml.safe_load(text)
    except yaml.YAMLError as error:
        message = f"{name} is not valid YAML: {error}"
        raise ContractError(message) from error
    if not isinstance(document, dict):
        message = f"{name} is not a mapping"
        raise ContractError(message)
    triggers: object = document.get("on", document.get(True))
    if isinstance(triggers, str):
        triggers = [triggers]
    if isinstance(triggers, list):
        return Contract() if "workflow_call" in triggers else None
    if not isinstance(triggers, dict) or "workflow_call" not in triggers:
        return None
    call = _mapping(triggers["workflow_call"], f"{name} workflow_call")
    return Contract(
        inputs=_parameters(call.get("inputs"), f"{name} inputs"),
        secrets=_parameters(call.get("secrets"), f"{name} secrets"),
        outputs=frozenset(_mapping(call.get("outputs"), f"{name} outputs")),
    )


def _git(repository: Path, *args: str) -> str:
    """Run one read-only git command.

    Args:
        repository: The repository to run it in.
        *args: The git arguments.

    Returns:
        What it printed.

    Raises:
        ContractError: When git fails.
    """
    result = subprocess.run(  # noqa: S603
        ["git", "-C", str(repository), *args],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode != 0:
        message = f"git {args[0]} failed: {result.stderr.strip()}"
        raise ContractError(message)
    return result.stdout


def read_contracts(repository: Path, ref: str) -> dict[str, Contract]:
    """Read the contract of every reusable workflow at one commit.

    Args:
        repository: The repository.
        ref: The commit to read.

    Returns:
        The contracts by workflow file name.

    Raises:
        ContractError: When the commit or a workflow cannot be read.
    """
    commit = _git(
        repository, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"
    ).strip()
    contracts: dict[str, Contract] = {}
    for path in _git(
        repository, "ls-tree", "-z", "--name-only", commit, f"{WORKFLOWS}/"
    ).split("\0"):
        if PurePosixPath(path).suffix not in SUFFIXES:
            continue
        name = PurePosixPath(path).name
        contract = parse_contract(_git(repository, "show", f"{commit}:{path}"), name)
        if contract is not None:
            contracts[name] = contract
    return contracts


def _compare_parameters(
    kind: Literal["input", "secret"],
    before: Mapping[str, Parameter],
    after: Mapping[str, Parameter],
) -> list[str]:
    """List how the inputs or secrets of one workflow stopped accepting an existing call.

    Args:
        kind: Which of the two is compared.
        before: The parameters callers rely on.
        after: The parameters now.

    Returns:
        One message per breaking change.
    """
    messages = [
        f"{kind} `{name}` was removed or renamed; keep it and make it an alias or a no-op"
        for name in before
        if name not in after
    ]
    for name, parameter in after.items():
        previous = before.get(name)
        if parameter.required and previous is None:
            messages.append(
                f"new {kind} `{name}` is required; make it optional with a default"
            )
        elif parameter.required and previous is not None and not previous.required:
            messages.append(f"{kind} `{name}` became required; keep it optional")
        if previous is not None and previous.type != parameter.type:
            messages.append(
                f"{kind} `{name}` changed type from {previous.type} to {parameter.type}"
            )
    return messages


def compare(
    before: Mapping[str, Contract], after: Mapping[str, Contract]
) -> list[Finding]:
    """Compare the reusable workflows of two commits.

    Args:
        before: The contracts callers rely on.
        after: The contracts now.

    Returns:
        The findings, by workflow name.
    """
    findings: list[Finding] = []
    for name, old in sorted(before.items()):
        new = after.get(name)
        if new is None:
            findings.append(
                Finding(
                    "breaking", name, "the reusable workflow was removed or renamed"
                )
            )
            continue
        messages = [
            *_compare_parameters("input", old.inputs, new.inputs),
            *_compare_parameters("secret", old.secrets, new.secrets),
            *(
                f"output `{output}` was removed or renamed"
                for output in sorted(old.outputs - new.outputs)
            ),
        ]
        findings.extend(Finding("breaking", name, message) for message in messages)
        findings.extend(
            Finding(
                "opt-in",
                name,
                f"new input `{added}` is off by default; a fleet feature should default to on",
            )
            for added, parameter in new.inputs.items()
            if added not in old.inputs
            and parameter.type == "boolean"
            and not parameter.required
            and not parameter.default_on
        )
    return findings


def _escape(value: str) -> str:
    """Escape text for the message of a workflow command.

    Args:
        value: The text.

    Returns:
        The escaped text.
    """
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(value: str) -> str:
    """Escape text for a property of a workflow command.

    Args:
        value: The text.

    Returns:
        The escaped text.
    """
    return _escape(value).replace(":", "%3A").replace(",", "%2C")


def report(findings: Sequence[Finding], *, enforce: bool) -> list[str]:
    """Render findings as GitHub annotations.

    Args:
        findings: The findings.
        enforce: Whether a breaking finding fails the run.

    Returns:
        One workflow command per finding.
    """
    breaking = "error" if enforce else "warning"
    return [
        f"::{breaking if finding.level == 'breaking' else 'notice'} "
        f"file={_escape_property(f'{WORKFLOWS}/{finding.workflow}')},title=workflow-contract"
        f"::{_escape(f'{finding.workflow}: {finding.message}')}"
        for finding in findings
    ]


def _summarize(line: str, findings: Sequence[Finding]) -> None:
    """Append the outcome to the step summary when the job has one.

    Args:
        line: The one-line outcome.
        findings: The findings to list below it.
    """
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    rows = [
        f"- **{item.level}** `{item.workflow}`: {item.message}" for item in findings
    ]
    with Path(path).open("a", encoding="utf-8") as summary:
        summary.write(
            "\n".join(["## Reusable workflow contract", "", line, "", *rows, ""])
        )


def main(argv: Sequence[str] | None = None) -> int:
    """Compare two commits and report the outcome.

    Args:
        argv: The arguments, or None for the process's own.

    Returns:
        The exit status described in the module docstring.
    """
    parser = argparse.ArgumentParser(description="Compare reusable workflow contracts.")
    parser.add_argument("--repository", type=Path, default=Path())
    parser.add_argument("--base", required=True, help="commit callers may be pinned to")
    parser.add_argument("--head", default="HEAD", help="commit they would be bumped to")
    parser.add_argument("--title", default="", help="pull request title")
    parser.add_argument(
        "--enforce", action="store_true", help="exit 1 on a breaking change"
    )
    args = parser.parse_args(argv)
    repository: Path = args.repository
    enforce: bool = args.enforce
    try:
        findings = compare(
            read_contracts(repository, args.base), read_contracts(repository, args.head)
        )
    except ContractError as error:
        print(f"::error title=workflow-contract::{_escape(str(error))}")
        return 2
    breaking = sum(finding.level == "breaking" for finding in findings)
    major = MAJOR_RELEASE.search(args.title) is not None
    fails = enforce and not major
    if not breaking:
        line = "Every existing call keeps working."
    elif major:
        line = f"{breaking} breaking change(s), allowed because the title starts a new major."
    else:
        line = f"{breaking} breaking change(s) within the major version."
    print("\n".join([*report(findings, enforce=fails), line]))
    _summarize(line, findings)
    return 1 if breaking and fails else 0


if __name__ == "__main__":
    sys.exit(main())
