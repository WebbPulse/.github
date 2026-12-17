"""The workflow-lint rules, exercised against fixture repositories in tmp_path."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import workflow_lint

SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
DIGEST = "sha256:" + "a" * 64

CLEAN_WORKFLOW = f"""\
name: CI
on:
  pull_request:
permissions:
  contents: read
jobs:
  build:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@{SHA} # v7.0.1
      - uses: ./local-action
      - uses: WebbPulse/.github/actions/affected-domains@v3
  call:
    uses: WebbPulse/.github/.github/workflows/python-ci.yml@v3
"""


def make_repo(root: Path, files: dict[str, str]) -> Path:
    """Create a git repository holding the given files, all tracked.

    Args:
        root: Where to create the repository.
        files: File contents keyed by repository-relative path.

    Returns:
        The repository root.
    """
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)  # noqa: S607
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)  # noqa: S607
    return root


def run(
    root: Path, capsys: pytest.CaptureFixture[str], *extra: str
) -> tuple[int, list[str]]:
    """Run the linter's entrypoint against a repository.

    Args:
        root: The repository root.
        capsys: pytest's output capture.
        *extra: Further command line arguments.

    Returns:
        The exit status and the printed finding lines, summary excluded.
    """
    status = workflow_lint.main(["--repo-root", str(root), *extra])
    lines = capsys.readouterr().out.splitlines()
    return status, [line for line in lines if not line.startswith("Checked ")]


@pytest.fixture(autouse=True)
def plain_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Print findings as plain lines, even when the suite itself runs in Actions.

    Args:
        monkeypatch: pytest's environment patcher.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def test_clean_workflow_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A SHA pin, a local path and a trusted-owner tag all pass."""
    root = make_repo(tmp_path, {".github/workflows/ci.yml": CLEAN_WORKFLOW})
    assert run(root, capsys) == (0, [])


@pytest.mark.parametrize(
    "reference",
    [
        "actions/checkout@v7",
        "actions/checkout@main",
        f"actions/checkout@{SHA[:7]}",
        "actions/checkout",
        "actions/cache/restore@v6",
        "octo-org/shared/.github/workflows/ci.yml@v1",
        "docker://alpine:3.20",
    ],
)
def test_unpinned_reference_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], reference: str
) -> None:
    """A tag, branch, short SHA, missing ref or undigested image is reported on its line."""
    workflow = CLEAN_WORKFLOW.replace(f"actions/checkout@{SHA} # v7.0.1", reference)
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = run(root, capsys)
    assert status == 1
    assert len(lines) == 1
    assert lines[0].startswith(".github/workflows/ci.yml:11: ")
    assert reference in lines[0]


def test_digest_pinned_image_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A docker image pinned by digest passes."""
    workflow = CLEAN_WORKFLOW.replace(
        f"actions/checkout@{SHA}", f"docker://alpine@{DIGEST}"
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    assert run(root, capsys) == (0, [])


def test_unpinned_reusable_workflow_call_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A job-level `uses:` of another owner's reusable workflow must be SHA pinned too."""
    workflow = CLEAN_WORKFLOW.replace(
        "WebbPulse/.github/.github/workflows/python-ci.yml@v3",
        "octo/ci/.github/workflows/x.yml@v2",
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = run(root, capsys)
    assert status == 1
    assert lines == [
        ".github/workflows/ci.yml:15: `octo/ci/.github/workflows/x.yml@v2` must be pinned to a full 40 character commit SHA, with the version in a trailing comment"
    ]


def test_trusted_owners_are_configurable_and_case_insensitive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An owner passed in --trusted-owners may use tags, and WebbPulse then may not."""
    workflow = CLEAN_WORKFLOW.replace(f"actions/checkout@{SHA}", "Octo-Org/tool@v1")
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = run(root, capsys, "--trusted-owners", "octo-org, other")
    assert status == 1
    assert [line.split(": ", 1)[0] for line in lines] == [
        ".github/workflows/ci.yml:13",
        ".github/workflows/ci.yml:15",
    ]


@pytest.mark.parametrize(
    ("original", "replacement", "line"),
    [
        (
            "WebbPulse/.github/.github/workflows/python-ci.yml@v3",
            f"WebbPulse/.github/.github/workflows/python-ci.yml@{SHA} # v3.71.0",
            15,
        ),
        (
            "WebbPulse/.github/.github/workflows/python-ci.yml@v3",
            "WebbPulse/.github/.github/workflows/python-ci.yml@v3.107.0",
            15,
        ),
        (
            "WebbPulse/.github/actions/affected-domains@v3",
            "webbpulse/.GitHub/actions/affected-domains@main",
            13,
        ),
        (
            "WebbPulse/.github/actions/affected-domains@v3",
            "WebbPulse/.github/actions/affected-domains@v2",
            13,
        ),
    ],
)
def test_shared_repository_reference_not_at_v3_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    original: str,
    replacement: str,
    line: int,
) -> None:
    """A WebbPulse/.github action or workflow pinned to a SHA, another tag or a branch is reported."""
    workflow = CLEAN_WORKFLOW.replace(original, replacement)
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = run(root, capsys)
    reference = replacement.split(" #", 1)[0]
    assert status == 1
    assert lines == [
        f".github/workflows/ci.yml:{line}: `{reference}` must call WebbPulse/.github at `@v3`; a SHA or other tag misses every shared check added since it was cut"
    ]


def test_shared_repository_pin_is_checked_in_composite_actions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A composite action step that pins a WebbPulse/.github action off v3 is reported."""
    action = f"""\
name: Example
runs:
  using: composite
  steps:
    - uses: WebbPulse/.github/actions/workflow-lint@{SHA} # v3.89.0
"""
    root = make_repo(tmp_path, {"actions/example/action.yml": action})
    status, lines = run(root, capsys)
    assert status == 1
    assert lines == [
        f"actions/example/action.yml:5: `WebbPulse/.github/actions/workflow-lint@{SHA}` must call WebbPulse/.github at `@v3`; a SHA or other tag misses every shared check added since it was cut"
    ]


def test_shared_repository_rule_ignores_lookalike_repositories(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another WebbPulse repository, or a repository merely named like `.github`, keeps its own pin rules."""
    workflow = CLEAN_WORKFLOW.replace(
        "WebbPulse/.github/actions/affected-domains@v3",
        f"WebbPulse/.github-extras/actions/x@{SHA} # v1.0.0",
    ).replace(
        f"actions/checkout@{SHA} # v7.0.1",
        f"octo/.github/actions/x@{SHA} # v1.0.0",
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    assert run(root, capsys) == (0, [])


def test_job_with_steps_needs_timeout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A steps job without `timeout-minutes` is reported; a reusable-workflow call job is not."""
    workflow = CLEAN_WORKFLOW.replace("    timeout-minutes: 10\n", "")
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = run(root, capsys)
    assert status == 1
    assert lines == [
        ".github/workflows/ci.yml:7: job `build` runs steps but declares no `timeout-minutes`"
    ]


def test_expression_timeout_is_accepted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A timeout taken from an input expression counts as declared."""
    workflow = CLEAN_WORKFLOW.replace(
        "timeout-minutes: 10", "timeout-minutes: ${{ inputs.timeout }}"
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    assert run(root, capsys) == (0, [])


def test_missing_top_level_permissions_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A workflow with neither top-level nor per-job permissions is reported."""
    workflow = CLEAN_WORKFLOW.replace("permissions:\n  contents: read\n", "")
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = run(root, capsys)
    assert status == 1
    assert len(lines) == 1
    assert lines[0].startswith(
        ".github/workflows/ci.yml:1: the workflow must declare top-level `permissions`"
    )


def test_per_job_permissions_satisfy_the_rule(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When every job declares its own permissions, the top-level block may be omitted."""
    workflow = (
        CLEAN_WORKFLOW.replace("permissions:\n  contents: read\n", "")
        .replace(
            "    runs-on: ubuntu-latest\n",
            "    runs-on: ubuntu-latest\n    permissions: {}\n",
        )
        .replace("  call:\n", "  call:\n    permissions:\n      contents: read\n")
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    assert run(root, capsys) == (0, [])


@pytest.mark.parametrize(
    "trigger",
    [
        "on: workflow_call\n",
        "on: [workflow_call]\n",
        "on:\n  workflow_call:\n    inputs: {}\n",
    ],
)
def test_reusable_only_workflow_is_bounded_by_its_caller(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], trigger: str
) -> None:
    """A workflow whose only trigger is workflow_call needs no top-level permissions."""
    workflow = CLEAN_WORKFLOW.replace("on:\n  pull_request:\n", trigger).replace(
        "permissions:\n  contents: read\n", ""
    )
    root = make_repo(tmp_path, {".github/workflows/reusable.yml": workflow})
    assert run(root, capsys) == (0, [])


def test_reusable_workflow_with_another_trigger_needs_permissions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """workflow_call alongside any other trigger does not earn the exemption."""
    workflow = CLEAN_WORKFLOW.replace(
        "on:\n  pull_request:\n", "on: [workflow_call, workflow_dispatch]\n"
    ).replace("permissions:\n  contents: read\n", "")
    root = make_repo(tmp_path, {".github/workflows/reusable.yml": workflow})
    assert run(root, capsys)[0] == 1


def test_composite_action_pins_are_checked_without_structure_rules(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A composite action's step pins are checked anywhere in the tree; it needs no permissions or timeouts."""
    action = f"""\
name: Example
runs:
  using: composite
  steps:
    - uses: actions/setup-python@{SHA} # v7.0.0
    - uses: actions/cache@v4
"""
    root = make_repo(
        tmp_path, {"actions/example/action.yml": action, "action.yaml": action}
    )
    status, lines = run(root, capsys)
    assert status == 1
    assert lines == [
        "action.yaml:6: `actions/cache@v4` must be pinned to a full 40 character commit SHA, with the version in a trailing comment",
        "actions/example/action.yml:6: `actions/cache@v4` must be pinned to a full 40 character commit SHA, with the version in a trailing comment",
    ]


def test_untracked_and_nested_files_are_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only tracked files count, and only YAML directly under .github/workflows is a workflow."""
    root = make_repo(
        tmp_path,
        {
            ".github/workflows/ci.yml": CLEAN_WORKFLOW,
            ".github/workflows/templates/bad.yml": "jobs:\n  x:\n    steps: []\n",
            "docs/workflow.yml": "jobs:\n  x:\n    steps: []\n",
        },
    )
    (root / ".github/workflows/untracked.yml").write_text(
        "jobs:\n  x:\n    steps: []\n", encoding="utf-8"
    )
    status, lines = run(root, capsys)
    assert (status, lines) == (0, [])


def test_invalid_yaml_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file that does not parse is a finding on the line the parser stopped at."""
    root = make_repo(
        tmp_path, {".github/workflows/broken.yml": "jobs:\n  x: [unclosed\n"}
    )
    status, lines = run(root, capsys)
    assert status == 1
    assert lines[0].startswith(".github/workflows/broken.yml:")
    assert "not valid YAML" in lines[0]


def test_annotations_inside_github_actions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inside GitHub Actions each finding becomes an error annotation on its line."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    workflow = CLEAN_WORKFLOW.replace(
        f"actions/checkout@{SHA} # v7.0.1", "actions/checkout@v7"
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = run(root, capsys)
    assert status == 1
    assert lines[0].startswith(
        "::error file=.github/workflows/ci.yml,line=11::`actions/checkout@v7`"
    )


def test_this_repository_passes() -> None:
    """The org repository's own workflows and actions meet the standard they enforce."""
    root = Path(__file__).resolve().parents[2]
    assert workflow_lint.main(["--repo-root", str(root)]) == 0
