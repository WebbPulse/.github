"""PLAT-912: a change within one major keeps every existing reusable workflow call working."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "workflow-contract"))

from workflow_contract import (  # noqa: E402
    ContractError,
    Finding,
    compare,
    main,
    parse_contract,
)

BASE = """
on:
  workflow_call:
    inputs:
      import-target:
        type: string
        default: app
      shards:
        type: number
        default: 1
    secrets:
      deploy-key:
        required: false
    outputs:
      digest:
        value: x
"""


def findings_for(after: str) -> list[Finding]:
    """Compare BASE with a changed version of the same workflow.

    Args:
        after: The changed workflow.

    Returns:
        The findings.
    """
    old = parse_contract(BASE, "ci.yml")
    new = parse_contract(after, "ci.yml")
    assert old is not None
    return compare({"ci.yml": old}, {} if new is None else {"ci.yml": new})


def git(repository: Path, *args: str) -> None:
    """Run git in a fixture repository.

    Args:
        repository: The repository.
        *args: The git arguments.
    """
    identity = ("-c", "user.name=CI", "-c", "user.email=ci@webbpulse.invalid", "-c", "commit.gpgsign=false")
    subprocess.run(["git", "-C", str(repository), *identity, *args], check=True, capture_output=True)


def commit(repository: Path, text: str) -> None:
    """Commit one version of ci.yml.

    Args:
        repository: The repository.
        text: The workflow file's contents.
    """
    path = repository / ".github" / "workflows" / "ci.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    git(repository, "add", ".")
    git(repository, "commit", "--quiet", "-m", "change")


@pytest.fixture
def renamed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Build a repository whose newest commit renames an input.

    Args:
        tmp_path: The repository directory.
        monkeypatch: Used to detach the test from the job's own step summary.

    Returns:
        The repository.
    """
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    git(tmp_path, "init", "--quiet")
    commit(tmp_path, BASE)
    commit(tmp_path, BASE.replace("import-target:", "import-targets:"))
    return tmp_path


def test_an_unchanged_contract_has_no_findings() -> None:
    """The same workflow compares clean."""
    assert findings_for(BASE) == []


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("import-target:", "import-targets:", "input `import-target` was removed"),
        ("deploy-key:", "release-key:", "secret `deploy-key` was removed"),
        ("digest:", "image:", "output `digest` was removed"),
        ("type: number", "type: string", "input `shards` changed type from number to string"),
        ("default: app", "required: true", "input `import-target` became required"),
        ("required: false", "required: true", "secret `deploy-key` became required"),
        (
            "    secrets:",
            "      region:\n        type: string\n        required: true\n    secrets:",
            "new input `region` is required",
        ),
        (
            "    secrets:",
            "      region:\n        type: string\n        required: true\n        default: us\n    secrets:",
            "new input `region` is required",
        ),
        (
            "    outputs:",
            "      token:\n        required: true\n    outputs:",
            "new secret `token` is required",
        ),
        ("workflow_call:", "workflow_dispatch:", "the reusable workflow was removed"),
    ],
)
def test_each_breaking_change_is_reported_once(old: str, new: str, expected: str) -> None:
    """Every way to break an existing call yields exactly one breaking finding."""
    assert old in BASE
    (finding,) = findings_for(BASE.replace(old, new, 1))
    assert finding.level == "breaking"
    assert finding.message.startswith(expected)


def test_an_optional_input_is_not_a_finding() -> None:
    """A new input with a default leaves existing calls alone."""
    added = "      region:\n        type: string\n        default: us\n    secrets:"
    assert findings_for(BASE.replace("    secrets:", added)) == []


@pytest.mark.parametrize(("default", "levels"), [("false", ["opt-in"]), ("true", [])])
def test_a_new_switch_that_is_off_is_an_opt_in_notice(default: str, levels: list[str]) -> None:
    """A new boolean input is a notice only when callers must turn it on."""
    added = f"      scan:\n        type: boolean\n        default: {default}\n    secrets:"
    assert [item.level for item in findings_for(BASE.replace("    secrets:", added))] == levels


def test_a_new_workflow_may_require_inputs() -> None:
    """A workflow nobody calls yet has no contract to break."""
    new = parse_contract(BASE.replace("default: app", "required: true"), "new.yml")
    assert new is not None
    assert compare({}, {"new.yml": new}) == []


@pytest.mark.parametrize("trigger", ["on: workflow_call", "on: [push, workflow_call]", "on:\n  workflow_call:"])
def test_a_bare_trigger_is_an_empty_contract(trigger: str) -> None:
    """Every spelling of a trigger without inputs is still callable."""
    contract = parse_contract(trigger, "ci.yml")
    assert contract is not None
    assert not contract.inputs


def test_a_malformed_workflow_is_an_error() -> None:
    """A file that cannot be read never passes as an empty contract."""
    with pytest.raises(ContractError):
        parse_contract("on: {workflow_call: {inputs: [a]}}", "ci.yml")


@pytest.mark.parametrize(
    ("args", "status", "command"),
    [
        ([], 0, "::warning "),
        (["--enforce"], 1, "::error "),
        (["--enforce", "--title", "PLAT-1: Change, release 3.9.0"], 1, "::error "),
        (["--enforce", "--title", "PLAT-1: Change, release 3.9.0 for v4.0.0"], 1, "::error "),
        (["--enforce", "--title", "PLAT-1: Change, release 4.0.0"], 0, "::warning "),
    ],
)
def test_only_an_enforced_run_within_a_major_fails(
    renamed: Path,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    status: int,
    command: str,
) -> None:
    """A rename is always annotated, and fails only when enforced outside a new major."""
    assert main(["--repository", str(renamed), "--base", "HEAD^1", *args]) == status
    assert capsys.readouterr().out.startswith(command)


def test_an_unreadable_base_is_an_error(renamed: Path) -> None:
    """A missing commit is never reported as a kept contract."""
    assert main(["--repository", str(renamed), "--base", "missing"]) == 2


def test_the_step_summary_lists_the_findings(
    renamed: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job summary names what broke."""
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    main(["--repository", str(renamed), "--base", "HEAD^1"])
    assert "- **breaking** `ci.yml`: input `import-target` was removed" in summary.read_text(encoding="utf-8")


def test_the_workflow_compares_with_the_base_and_only_reports() -> None:
    """The check reads the merge commit's first parent, keeps the title out of the script and never enforces."""
    path = ROOT / ".github" / "workflows" / "workflow-contract.yml"
    job = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["workflow-contract"]
    checkout, *_, check = job["steps"]
    assert checkout["with"]["fetch-depth"] == 2
    assert '--base "HEAD^1"' in check["run"]
    assert "${{" not in check["run"]
    assert "--enforce" not in check["run"]
