"""The workflow-lint rules, exercised against fixture repositories in tmp_path."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import workflow_lint

SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
DIGEST = "sha256:" + "a" * 64
ABSENT_SHA = "f" * 40
GIT_IDENTITY = (
    "-c",
    "user.name=CI",
    "-c",
    "user.email=ci@webbpulse.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
)

CLEAN_TEMPLATE = """\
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
      - uses: actions/checkout@{sha} # v7.0.1
      - uses: ./local-action
      - uses: WebbPulse/.github/actions/affected-domains@{released} # v3.71.0
  call:
    uses: WebbPulse/.github/.github/workflows/python-ci.yml@{released} # v3.71.0
"""


@dataclass(frozen=True)
class SharedCommits:
    """A stand-in WebbPulse/.github history and the commits a test can pin.

    Attributes:
        git_dir: The repository holding `main` and the release tags.
        released: A commit on main tagged `v3.71.0`.
        unreleased: A later commit on main that no tag names.
        side: A commit only on another branch, tagged `v3.72.0`, as a fork commit
            would look once fetched.
    """

    git_dir: Path
    released: str
    unreleased: str
    side: str


Lint = Callable[..., tuple[int, list[str]]]


def git(root: Path, *arguments: str) -> str:
    """Run git with a fixed identity in a repository.

    Args:
        root: The repository.
        *arguments: The git subcommand and its arguments.

    Returns:
        The command's standard output, stripped.
    """
    return subprocess.run(  # noqa: S603
        ["git", *GIT_IDENTITY, *arguments],  # noqa: S607
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(root: Path, name: str) -> str:
    """Add a file and commit it.

    Args:
        root: The repository.
        name: The file to create, which is also the commit message.

    Returns:
        The new commit's SHA.
    """
    (root / name).write_text(name, encoding="utf-8")
    git(root, "add", name)
    git(root, "commit", "-q", "-m", name)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture(scope="session")
def shared(tmp_path_factory: pytest.TempPathFactory) -> SharedCommits:
    """Build a shared history with a released, an unreleased and a side-branch commit.

    Args:
        tmp_path_factory: pytest's session temporary directories.

    Returns:
        The history and its commits.
    """
    root = tmp_path_factory.mktemp("shared")
    git(root, "init", "-q", "-b", "main")
    released = commit(root, "released")
    git(root, "tag", "-a", "-m", "v3.71.0", "v3.71.0")
    unreleased = commit(root, "unreleased")
    git(root, "checkout", "-q", "-b", "fork", released)
    side = commit(root, "side")
    git(root, "tag", "v3.72.0")
    git(root, "checkout", "-q", "main")
    return SharedCommits(root, released, unreleased, side)


@pytest.fixture
def clean_workflow(shared: SharedCommits) -> str:
    """Return a workflow that meets every rule, pinning the released shared commit.

    Args:
        shared: The shared history.

    Returns:
        The workflow text.
    """
    return CLEAN_TEMPLATE.format(sha=SHA, released=shared.released)


@pytest.fixture
def lint(shared: SharedCommits, capsys: pytest.CaptureFixture[str]) -> Lint:
    """Give tests a runner for the linter's entrypoint against the shared history.

    Args:
        shared: The shared history passed as --shared-history.
        capsys: pytest's output capture.

    Returns:
        A callable taking the repository root and further arguments, returning the
        exit status and the printed finding lines, summary excluded.
    """

    def run(root: Path, *extra: str, history: bool = True) -> tuple[int, list[str]]:
        """Run the linter and collect its findings.

        Args:
            root: The repository root.
            *extra: Further command line arguments.
            history: Whether to pass the shared history.

        Returns:
            The exit status and the printed finding lines, summary excluded.
        """
        arguments = ["--repo-root", str(root), *extra]
        if history:
            arguments += ["--shared-history", str(shared.git_dir)]
        status = workflow_lint.main(arguments)
        lines = capsys.readouterr().out.splitlines()
        return status, [line for line in lines if not line.startswith("Checked ")]

    return run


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


@pytest.fixture(autouse=True)
def plain_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Print findings as plain lines, even when the suite itself runs in Actions.

    Args:
        monkeypatch: pytest's environment patcher.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def test_clean_workflow_passes(tmp_path: Path, lint: Lint, clean_workflow: str) -> None:
    """A SHA pin, a local path and a trusted-owner tag all pass."""
    root = make_repo(tmp_path, {".github/workflows/ci.yml": clean_workflow})
    assert lint(root) == (0, [])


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
    tmp_path: Path, lint: Lint, clean_workflow: str, reference: str
) -> None:
    """A tag, branch, short SHA, missing ref or undigested image is reported on its line."""
    workflow = clean_workflow.replace(f"actions/checkout@{SHA} # v7.0.1", reference)
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root)
    assert status == 1
    assert len(lines) == 1
    assert lines[0].startswith(".github/workflows/ci.yml:11: ")
    assert reference in lines[0]


def test_digest_pinned_image_passes(
    tmp_path: Path, lint: Lint, clean_workflow: str
) -> None:
    """A docker image pinned by digest passes."""
    workflow = clean_workflow.replace(
        f"actions/checkout@{SHA}", f"docker://alpine@{DIGEST}"
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    assert lint(root) == (0, [])


def test_unpinned_reusable_workflow_call_fails(
    tmp_path: Path, lint: Lint, clean_workflow: str, shared: SharedCommits
) -> None:
    """A job-level `uses:` of another owner's reusable workflow must be SHA pinned too."""
    workflow = clean_workflow.replace(
        f"WebbPulse/.github/.github/workflows/python-ci.yml@{shared.released} # v3.71.0",
        "octo/ci/.github/workflows/x.yml@v2",
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root)
    assert status == 1
    assert lines == [
        ".github/workflows/ci.yml:15: `octo/ci/.github/workflows/x.yml@v2` must be pinned to a full 40 character commit SHA, with the version in a trailing comment"
    ]


def test_trusted_owners_are_configurable_and_case_insensitive(
    tmp_path: Path, lint: Lint, clean_workflow: str, shared: SharedCommits
) -> None:
    """An owner passed in --trusted-owners may use tags, and WebbPulse then may not."""
    workflow = clean_workflow.replace(
        f"actions/checkout@{SHA}", "Octo-Org/tool@v1"
    ).replace(
        f"WebbPulse/.github/actions/affected-domains@{shared.released}",
        "WebbPulse/tools/actions/x@v1",
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root, "--trusted-owners", "octo-org, other")
    assert status == 1
    assert [line.split(": ", 1)[0] for line in lines] == [
        ".github/workflows/ci.yml:13",
    ]


def floating(workflow: str, shared: SharedCommits) -> str:
    """Move a clean workflow's shared references back to the floating `@v3`.

    Args:
        workflow: The clean workflow.
        shared: The shared history whose released commit the workflow pins.

    Returns:
        The workflow with both shared references at `@v3`.
    """
    return workflow.replace(f"@{shared.released} # v3.71.0", "@v3")


def test_floating_v3_warns_while_the_requirement_is_report_only(
    tmp_path: Path, lint: Lint, clean_workflow: str, shared: SharedCommits
) -> None:
    """`@v3` is still accepted, as a warning on each line, and the run passes."""
    workflow = floating(clean_workflow, shared)
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root)
    assert status == 0
    assert lines == [
        f".github/workflows/ci.yml:13: warning: `WebbPulse/.github/actions/affected-domains@v3` floats on `@v3`; pin it to {workflow_lint.PIN_FORMAT}",
        f".github/workflows/ci.yml:15: warning: `WebbPulse/.github/.github/workflows/python-ci.yml@v3` floats on `@v3`; pin it to {workflow_lint.PIN_FORMAT}",
    ]


def test_floating_v3_fails_once_the_requirement_is_enforced(
    tmp_path: Path, lint: Lint, clean_workflow: str, shared: SharedCommits
) -> None:
    """With --enforce-shared-sha, `@v3` is an error and the run fails."""
    workflow = floating(clean_workflow, shared)
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root, "--enforce-shared-sha", "true")
    assert status == 1
    assert [line.split(": ", 2)[:2] for line in lines] == [
        [
            ".github/workflows/ci.yml:13",
            "`WebbPulse/.github/actions/affected-domains@v3` floats on `@v3`; pin it to a full 40 character commit SHA on WebbPulse/.github main, with its release tag in a trailing comment (`@<sha> # vX.Y.Z`)",
        ],
        [
            ".github/workflows/ci.yml:15",
            "`WebbPulse/.github/.github/workflows/python-ci.yml@v3` floats on `@v3`; pin it to a full 40 character commit SHA on WebbPulse/.github main, with its release tag in a trailing comment (`@<sha> # vX.Y.Z`)",
        ],
    ]


@pytest.mark.parametrize(
    ("pin", "expected"),
    [
        (
            "{unreleased} # v3.71.0",
            "is commented `# v3.71.0`, but that release tag does not name this commit",
        ),
        (
            "{side} # v3.72.0",
            "is not a commit on WebbPulse/.github main; a SHA from another branch or a fork resolves on GitHub but was never released",
        ),
        (
            f"{ABSENT_SHA} # v3.71.0",
            "is not a commit on WebbPulse/.github main; a SHA from another branch or a fork resolves on GitHub but was never released",
        ),
        (
            "{released}",
            "needs its release tag in a trailing `# vX.Y.Z` comment",
        ),
        (
            "{released} # pinned",
            "needs its release tag in a trailing `# vX.Y.Z` comment",
        ),
        (
            "{short} # v3.71.0",
            f"must pin WebbPulse/.github to {workflow_lint.PIN_FORMAT}",
        ),
        ("v3.71.0", f"must pin WebbPulse/.github to {workflow_lint.PIN_FORMAT}"),
        ("main", f"must pin WebbPulse/.github to {workflow_lint.PIN_FORMAT}"),
        ("v2", f"must pin WebbPulse/.github to {workflow_lint.PIN_FORMAT}"),
    ],
)
def test_shared_pin_that_is_not_a_released_main_commit_fails(
    *,
    tmp_path: Path,
    lint: Lint,
    clean_workflow: str,
    shared: SharedCommits,
    pin: str,
    expected: str,
) -> None:
    """Unreleased, side-branch, absent, short, uncommented and non-v3 refs fail even report-only."""
    rendered = pin.format(
        unreleased=shared.unreleased,
        side=shared.side,
        released=shared.released,
        short=shared.released[:7],
    )
    workflow = clean_workflow.replace(
        f"python-ci.yml@{shared.released} # v3.71.0", f"python-ci.yml@{rendered}"
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root)
    reference = (
        "WebbPulse/.github/.github/workflows/python-ci.yml@"
        + rendered.split(" #", 1)[0]
    )
    assert status == 1
    assert lines == [f".github/workflows/ci.yml:15: `{reference}` {expected}"]


def test_shared_repository_match_is_case_insensitive(
    tmp_path: Path, lint: Lint, clean_workflow: str, shared: SharedCommits
) -> None:
    """Any spelling of WebbPulse/.github gets the shared pin rule."""
    workflow = clean_workflow.replace(
        "WebbPulse/.github/actions/affected-domains", "webbpulse/.GitHub/actions/x"
    ).replace(f"x@{shared.released} # v3.71.0", "x@main")
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root)
    assert status == 1
    assert lines == [
        f".github/workflows/ci.yml:13: `webbpulse/.GitHub/actions/x@main` must pin WebbPulse/.github to {workflow_lint.PIN_FORMAT}"
    ]


def test_shared_pin_cannot_be_verified_without_the_history(
    tmp_path: Path, lint: Lint, clean_workflow: str, shared: SharedCommits
) -> None:
    """Without --shared-history a SHA pin fails closed instead of passing unverified."""
    root = make_repo(tmp_path, {".github/workflows/ci.yml": clean_workflow})
    status, lines = lint(root, history=False)
    assert status == 1
    assert lines == [
        f".github/workflows/ci.yml:{line}: `WebbPulse/.github/{target}@{shared.released}` cannot be verified: pass --shared-history with a fetch of WebbPulse/.github main to prove the commit is on main"
        for line, target in (
            (13, "actions/affected-domains"),
            (15, ".github/workflows/python-ci.yml"),
        )
    ]


def test_shared_repository_pin_is_checked_in_composite_actions(
    tmp_path: Path, lint: Lint, shared: SharedCommits
) -> None:
    """A composite action step pinning a WebbPulse/.github action off main is reported."""
    action = f"""\
name: Example
runs:
  using: composite
  steps:
    - uses: WebbPulse/.github/actions/workflow-lint@{shared.released} # v3.71.0
    - uses: WebbPulse/.github/actions/workflow-lint@{shared.side} # v3.72.0
"""
    root = make_repo(tmp_path, {"actions/example/action.yml": action})
    status, lines = lint(root)
    assert status == 1
    assert lines == [
        f"actions/example/action.yml:6: `WebbPulse/.github/actions/workflow-lint@{shared.side}` is not a commit on WebbPulse/.github main; a SHA from another branch or a fork resolves on GitHub but was never released"
    ]


def test_shared_repository_rule_ignores_lookalike_repositories(
    tmp_path: Path, lint: Lint, clean_workflow: str, shared: SharedCommits
) -> None:
    """Another WebbPulse repository, or a repository merely named like `.github`, keeps its own pin rules."""
    workflow = clean_workflow.replace(
        f"WebbPulse/.github/actions/affected-domains@{shared.released} # v3.71.0",
        f"WebbPulse/.github-extras/actions/x@{SHA} # v1.0.0",
    ).replace(
        f"actions/checkout@{SHA} # v7.0.1",
        f"octo/.github/actions/x@{SHA} # v1.0.0",
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    assert lint(root) == (0, [])


TOOLING_CALLER = """\
name: CI
on: pull_request
permissions:
  contents: read
jobs:
  call:
    uses: {uses}
    with:
      tooling-ref: {tooling_ref}
"""


@pytest.mark.parametrize(
    ("tooling_ref", "warning"),
    [
        ('""', None),
        ("${{{{ github.sha }}}}", None),
        ("{released}", None),
        ("{unreleased}", None),
        (
            "{side}",
            "`tooling-ref: {side}` is not a commit on WebbPulse/.github main; a SHA from another branch or a fork resolves on GitHub but was never released",
        ),
        (
            "v3",
            "`tooling-ref: v3` must be a full 40 character commit SHA on WebbPulse/.github main",
        ),
        (
            "{short}",
            "`tooling-ref: {short}` must be a full 40 character commit SHA on WebbPulse/.github main",
        ),
    ],
)
def test_passed_tooling_ref_must_be_a_main_commit(
    tmp_path: Path,
    lint: Lint,
    shared: SharedCommits,
    tooling_ref: str,
    warning: str | None,
) -> None:
    """A literal tooling-ref passed to a shared workflow must be a full SHA on main; expressions pass."""
    values = {
        "released": shared.released,
        "unreleased": shared.unreleased,
        "side": shared.side,
        "short": shared.released[:7],
    }
    text = TOOLING_CALLER.format(
        uses=f"WebbPulse/.github/.github/workflows/standards.yml@{shared.released} # v3.71.0",
        tooling_ref=tooling_ref.format(**values),
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": text})
    expected = (
        []
        if warning is None
        else [f".github/workflows/ci.yml:9: warning: {warning.format(**values)}"]
    )
    assert lint(root) == (0, expected)


def test_tooling_ref_fails_once_the_requirement_is_enforced(
    tmp_path: Path, lint: Lint
) -> None:
    """With --enforce-shared-sha a floating tooling-ref is an error."""
    text = TOOLING_CALLER.format(
        uses="WebbPulse/.github/.github/workflows/standards.yml@v3",
        tooling_ref="main",
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": text})
    status, lines = lint(root, "--enforce-shared-sha", "true")
    assert status == 1
    assert lines[1] == (
        ".github/workflows/ci.yml:9: `tooling-ref: main` must be a full 40 character commit SHA on WebbPulse/.github main"
    )


def test_tooling_ref_passed_to_another_repository_is_ignored(
    tmp_path: Path, lint: Lint
) -> None:
    """Only WebbPulse/.github workflows read tooling-ref, so other callers are left alone."""
    text = TOOLING_CALLER.format(
        uses=f"octo/ci/.github/workflows/x.yml@{SHA} # v1.0.0", tooling_ref="main"
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": text})
    assert lint(root) == (0, [])


def test_tooling_ref_defaults_must_be_main_commits(
    tmp_path: Path, lint: Lint, shared: SharedCommits
) -> None:
    """A tooling-ref default in a reusable workflow or an action is held to the same rule."""
    workflow = f"""\
name: Reusable
on:
  workflow_call:
    inputs:
      tooling-ref:
        type: string
        default: {shared.side}
jobs: {{}}
"""
    action = """\
name: Example
inputs:
  tooling-ref:
    default: v3
runs:
  using: composite
  steps: []
"""
    clean_default = workflow.replace(shared.side, '""')
    root = make_repo(
        tmp_path,
        {
            ".github/workflows/reusable.yml": workflow,
            ".github/workflows/clean.yml": clean_default,
            "actions/example/action.yml": action,
        },
    )
    assert lint(root) == (
        0,
        [
            f".github/workflows/reusable.yml:7: warning: `tooling-ref: {shared.side}` is not a commit on WebbPulse/.github main; a SHA from another branch or a fork resolves on GitHub but was never released",
            "actions/example/action.yml:4: warning: `tooling-ref: v3` must be a full 40 character commit SHA on WebbPulse/.github main",
        ],
    )


def test_job_with_steps_needs_timeout(
    tmp_path: Path, lint: Lint, clean_workflow: str
) -> None:
    """A steps job without `timeout-minutes` is reported; a reusable-workflow call job is not."""
    workflow = clean_workflow.replace("    timeout-minutes: 10\n", "")
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root)
    assert status == 1
    assert lines == [
        ".github/workflows/ci.yml:7: job `build` runs steps but declares no `timeout-minutes`"
    ]


def test_expression_timeout_is_accepted(
    tmp_path: Path, lint: Lint, clean_workflow: str
) -> None:
    """A timeout taken from an input expression counts as declared."""
    workflow = clean_workflow.replace(
        "timeout-minutes: 10", "timeout-minutes: ${{ inputs.timeout }}"
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    assert lint(root) == (0, [])


def test_missing_top_level_permissions_fails(
    tmp_path: Path, lint: Lint, clean_workflow: str
) -> None:
    """A workflow with neither top-level nor per-job permissions is reported."""
    workflow = clean_workflow.replace("permissions:\n  contents: read\n", "")
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root)
    assert status == 1
    assert len(lines) == 1
    assert lines[0].startswith(
        ".github/workflows/ci.yml:1: the workflow must declare top-level `permissions`"
    )


def test_per_job_permissions_satisfy_the_rule(
    tmp_path: Path, lint: Lint, clean_workflow: str
) -> None:
    """When every job declares its own permissions, the top-level block may be omitted."""
    workflow = (
        clean_workflow.replace("permissions:\n  contents: read\n", "")
        .replace(
            "    runs-on: ubuntu-latest\n",
            "    runs-on: ubuntu-latest\n    permissions: {}\n",
        )
        .replace("  call:\n", "  call:\n    permissions:\n      contents: read\n")
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    assert lint(root) == (0, [])


@pytest.mark.parametrize(
    "trigger",
    [
        "on: workflow_call\n",
        "on: [workflow_call]\n",
        "on:\n  workflow_call:\n    inputs: {}\n",
    ],
)
def test_reusable_only_workflow_is_bounded_by_its_caller(
    tmp_path: Path, lint: Lint, clean_workflow: str, trigger: str
) -> None:
    """A workflow whose only trigger is workflow_call needs no top-level permissions."""
    workflow = clean_workflow.replace("on:\n  pull_request:\n", trigger).replace(
        "permissions:\n  contents: read\n", ""
    )
    root = make_repo(tmp_path, {".github/workflows/reusable.yml": workflow})
    assert lint(root) == (0, [])


def test_reusable_workflow_with_another_trigger_needs_permissions(
    tmp_path: Path, lint: Lint, clean_workflow: str
) -> None:
    """workflow_call alongside any other trigger does not earn the exemption."""
    workflow = clean_workflow.replace(
        "on:\n  pull_request:\n", "on: [workflow_call, workflow_dispatch]\n"
    ).replace("permissions:\n  contents: read\n", "")
    root = make_repo(tmp_path, {".github/workflows/reusable.yml": workflow})
    assert lint(root)[0] == 1


def test_composite_action_pins_are_checked_without_structure_rules(
    tmp_path: Path, lint: Lint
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
    status, lines = lint(root)
    assert status == 1
    assert lines == [
        "action.yaml:6: `actions/cache@v4` must be pinned to a full 40 character commit SHA, with the version in a trailing comment",
        "actions/example/action.yml:6: `actions/cache@v4` must be pinned to a full 40 character commit SHA, with the version in a trailing comment",
    ]


def test_untracked_and_nested_files_are_ignored(
    tmp_path: Path, lint: Lint, clean_workflow: str
) -> None:
    """Only tracked files count, and only YAML directly under .github/workflows is a workflow."""
    root = make_repo(
        tmp_path,
        {
            ".github/workflows/ci.yml": clean_workflow,
            ".github/workflows/templates/bad.yml": "jobs:\n  x:\n    steps: []\n",
            "docs/workflow.yml": "jobs:\n  x:\n    steps: []\n",
        },
    )
    (root / ".github/workflows/untracked.yml").write_text(
        "jobs:\n  x:\n    steps: []\n", encoding="utf-8"
    )
    status, lines = lint(root)
    assert (status, lines) == (0, [])


def test_invalid_yaml_is_reported(tmp_path: Path, lint: Lint) -> None:
    """A file that does not parse is a finding on the line the parser stopped at."""
    root = make_repo(
        tmp_path, {".github/workflows/broken.yml": "jobs:\n  x: [unclosed\n"}
    )
    status, lines = lint(root)
    assert status == 1
    assert lines[0].startswith(".github/workflows/broken.yml:")
    assert "not valid YAML" in lines[0]


def test_annotations_inside_github_actions(
    tmp_path: Path, lint: Lint, clean_workflow: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inside GitHub Actions each finding becomes an error annotation on its line."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    workflow = clean_workflow.replace(
        f"actions/checkout@{SHA} # v7.0.1", "actions/checkout@v7"
    )
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root)
    assert status == 1
    assert lines[0].startswith(
        "::error file=.github/workflows/ci.yml,line=11::`actions/checkout@v7`"
    )


def test_warnings_annotate_as_warnings_inside_github_actions(
    tmp_path: Path,
    lint: Lint,
    clean_workflow: str,
    shared: SharedCommits,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A report-only finding becomes a warning annotation, not an error."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    workflow = floating(clean_workflow, shared)
    root = make_repo(tmp_path, {".github/workflows/ci.yml": workflow})
    status, lines = lint(root)
    assert status == 0
    assert lines[0].startswith(
        "::warning file=.github/workflows/ci.yml,line=13::`WebbPulse/.github/actions/affected-domains@v3` floats"
    )


GRANT_ALLOWLIST = """\
[[grant]]
repository = "WebbPulse/Example"
workflow = ".github/workflows/report.yml"
job = "post"
permissions = ["checks"]
reason = "Posts a check run no ruleset requires."

[[grant]]
repository = "WebbPulse/.github"
workflow = ".github/workflows/e2e.yml"
job = "gate"
permissions = ["checks"]
reason = "Creates the e2e check run."
"""

GRANT_WORKFLOW = """\
name: Report
on: push
permissions:
{workflow_permissions}
jobs:
  post:
    runs-on: ubuntu-latest
    timeout-minutes: 5
{job_permissions}    steps:
      - run: echo post
"""

GRANT_MESSAGE = (
    "but is not on the check-grant allowlist; any job with that grant can post a "
    "required check as GitHub Actions (SEC-75)"
)


@pytest.fixture
def allowlist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Write a check-grant allowlist for the grant tests.

    Args:
        tmp_path_factory: pytest's temporary directories.

    Returns:
        The allowlist file.
    """
    path = tmp_path_factory.mktemp("allowlist") / "allowlist.toml"
    path.write_text(GRANT_ALLOWLIST, encoding="utf-8")
    return path


def grant_workflow(workflow_permissions: str, job_permissions: str = "") -> str:
    """Return a one-job workflow with the given permissions.

    Args:
        workflow_permissions: The indented body of the top-level `permissions`.
        job_permissions: The job's own `permissions` block, indented, or empty.

    Returns:
        The workflow text.
    """
    return GRANT_WORKFLOW.format(
        workflow_permissions=workflow_permissions, job_permissions=job_permissions
    )


@pytest.mark.parametrize(
    ("workflow_permissions", "job_permissions", "expected"),
    [
        (
            "  contents: read",
            "    permissions:\n      checks: write\n",
            "`checks: write` through its `permissions`",
        ),
        (
            "  contents: read\n  statuses: write",
            "",
            "`statuses: write` through the workflow's `permissions`",
        ),
        (
            "  contents: read",
            "    permissions: write-all\n",
            "`checks: write`, `statuses: write` through its `permissions`",
        ),
    ],
)
def test_check_grants_off_the_allowlist_warn(
    *,
    tmp_path: Path,
    lint: Lint,
    allowlist: Path,
    workflow_permissions: str,
    job_permissions: str,
    expected: str,
) -> None:
    """A job grant, an inherited grant and write-all all count, and warn report-only."""
    text = grant_workflow(workflow_permissions, job_permissions)
    root = make_repo(tmp_path, {".github/workflows/other.yml": text})
    line = 6 + workflow_permissions.count("\n")
    assert lint(root, "--grant-allowlist", str(allowlist)) == (
        0,
        [
            f".github/workflows/other.yml:{line}: warning: job `post` holds {expected} {GRANT_MESSAGE}"
        ],
    )


def test_write_all_at_the_workflow_level_is_inherited(
    tmp_path: Path, lint: Lint, allowlist: Path
) -> None:
    """A top-level write-all reaches every job that does not narrow it."""
    text = GRANT_WORKFLOW.replace(
        "permissions:\n{workflow_permissions}\n", "permissions: write-all\n"
    ).format(job_permissions="")
    root = make_repo(tmp_path, {".github/workflows/other.yml": text})
    assert lint(root, "--grant-allowlist", str(allowlist)) == (
        0,
        [
            (
                ".github/workflows/other.yml:5: warning: job `post` holds `checks: write`, "
                f"`statuses: write` through the workflow's `permissions` {GRANT_MESSAGE}"
            )
        ],
    )


def test_a_job_narrowing_an_inherited_grant_passes(
    tmp_path: Path, lint: Lint, allowlist: Path
) -> None:
    """A job's own permissions replace the workflow's, so narrowing them clears the grant."""
    text = grant_workflow("  checks: write", "    permissions:\n      contents: read\n")
    root = make_repo(tmp_path, {".github/workflows/other.yml": text})
    assert lint(root, "--grant-allowlist", str(allowlist)) == (0, [])


def test_check_grants_fail_once_enforced(
    tmp_path: Path, lint: Lint, allowlist: Path
) -> None:
    """With --enforce-check-grants a grant off the allowlist is an error."""
    text = grant_workflow("  checks: write")
    root = make_repo(tmp_path, {".github/workflows/other.yml": text})
    status, lines = lint(
        root, "--grant-allowlist", str(allowlist), "--enforce-check-grants", "true"
    )
    assert status == 1
    assert lines == [
        f".github/workflows/other.yml:6: job `post` holds `checks: write` through the workflow's `permissions` {GRANT_MESSAGE}"
    ]


@pytest.mark.parametrize(
    ("repository", "permissions", "expected"),
    [
        ("WebbPulse/Example", "  checks: write", []),
        ("webbpulse/example", "  checks: write", []),
        (
            "WebbPulse/Other",
            "  checks: write",
            [
                f".github/workflows/report.yml:6: warning: job `post` holds `checks: write` through the workflow's `permissions` {GRANT_MESSAGE}"
            ],
        ),
        (
            "WebbPulse/Example",
            "  checks: write\n  statuses: write",
            [
                f".github/workflows/report.yml:7: warning: job `post` holds `statuses: write` through the workflow's `permissions` {GRANT_MESSAGE}"
            ],
        ),
    ],
)
def test_allowlist_matches_repository_workflow_job_and_scope(
    *,
    tmp_path: Path,
    lint: Lint,
    allowlist: Path,
    repository: str,
    permissions: str,
    expected: list[str],
) -> None:
    """An entry covers only its own repository, workflow, job and scopes."""
    root = make_repo(
        tmp_path, {".github/workflows/report.yml": grant_workflow(permissions)}
    )
    assert lint(
        root, "--grant-allowlist", str(allowlist), "--repository", repository
    ) == (0, expected)


CALLER = """\
name: E2E
on: push
permissions:
  contents: read
jobs:
  e2e:
    uses: {uses}
    permissions:
      checks: write
"""


@pytest.mark.parametrize(
    ("uses", "expected"),
    [
        ("WebbPulse/.github/.github/workflows/e2e.yml@v3", []),
        (
            "WebbPulse/.github/.github/workflows/python-ci.yml@v3",
            [
                f".github/workflows/e2e.yml:6: warning: job `e2e` passes `checks: write` through its `permissions` {GRANT_MESSAGE}"
            ],
        ),
        (
            "./.github/workflows/e2e-reusable.yml",
            [
                f".github/workflows/e2e.yml:6: warning: job `e2e` passes `checks: write` through its `permissions` {GRANT_MESSAGE}"
            ],
        ),
    ],
)
def test_grant_passed_to_a_reusable_workflow(
    *,
    tmp_path: Path,
    lint: Lint,
    allowlist: Path,
    uses: str,
    expected: list[str],
) -> None:
    """Passing a grant is allowed only into a shared workflow whose own jobs are allowlisted."""
    text = CALLER.format(uses=uses)
    root = make_repo(tmp_path, {".github/workflows/e2e.yml": text})
    status, lines = lint(root, "--grant-allowlist", str(allowlist))
    assert status == 0
    assert [line for line in lines if "floats on" not in line] == expected


@pytest.mark.parametrize(
    "allowlist_text",
    [
        "[[grant]\n",
        'grant = "x"\n',
        '[[grant]]\nrepository = "a/b"\nworkflow = "w"\njob = "j"\npermissions = ["checks"]\n',
        '[[grant]]\nrepository = "a/b"\nworkflow = "w"\njob = "j"\npermissions = ["contents"]\nreason = "r"\n',
        '[[grant]]\nrepository = "a/b"\nworkflow = "w"\njob = "j"\npermissions = []\nreason = "r"\n',
    ],
)
def test_malformed_allowlist_fails_the_run(
    tmp_path: Path, lint: Lint, allowlist_text: str
) -> None:
    """A broken allowlist fails instead of silently allowing or denying nothing."""
    path = tmp_path / "allowlist.toml"
    path.write_text(allowlist_text, encoding="utf-8")
    root = make_repo(tmp_path / "repo", {"README": "x"})
    status, lines = lint(root, "--grant-allowlist", str(path))
    assert status == 1
    assert len(lines) == 1
    assert str(path) in lines[0]


def test_the_shipped_allowlist_covers_the_shared_e2e_jobs() -> None:
    """The real allowlist parses and lets every e2e.yml job that posts the check hold it."""
    allowances = workflow_lint.load_allowlist(workflow_lint.DEFAULT_GRANT_ALLOWLIST)
    e2e_jobs = {
        allowance.job
        for allowance in allowances
        if allowance.repository == "webbpulse/.github"
        and allowance.workflow == ".github/workflows/e2e.yml"
    }
    assert e2e_jobs == {"gate", "e2e", "zap-baseline", "finalize", "hotfix"}
    assert all(allowance.reason for allowance in allowances)


NAMED = """\
name: {workflow_name}
on: {trigger}
permissions:
  contents: read
jobs:
  {job_key}:
{job_name}    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - run: echo ok
"""


@pytest.mark.parametrize(
    (
        "path",
        "repository",
        "workflow_name",
        "trigger",
        "job_key",
        "job_name",
        "expected",
    ),
    [
        (".github/workflows/ci.yml", "", "CI", "push", "all-checks-passed", "", None),
        (
            ".github/workflows/ci.yml",
            "",
            "CI",
            "push",
            "all-checks-passed",
            "    name: all-checks-passed\n",
            None,
        ),
        (
            ".github/workflows/deploy.yml",
            "",
            "Deploy",
            "push",
            "all-checks-passed",
            "",
            (
                6,
                "job `all-checks-passed` is named `all-checks-passed`, which can report the required check `all-checks-passed`; only the `all-checks-passed` job of `.github/workflows/ci.yml` may use that name (SEC-75)",
            ),
        ),
        (
            ".github/workflows/ci.yml",
            "",
            "CI",
            "push",
            "fake",
            "    name: All-Checks-Passed\n",
            (
                7,
                "job `fake` is named `All-Checks-Passed`, which can report the required check `all-checks-passed`; only the `all-checks-passed` job of `.github/workflows/ci.yml` may use that name (SEC-75)",
            ),
        ),
        (
            ".github/workflows/e2e.yml",
            "WebbPulse/Site",
            "E2E",
            "push",
            "e2e",
            "    name: e2e (staging)\n",
            (
                7,
                "job `e2e` is named `e2e (staging)`, which can report the required check `e2e (staging)`; only WebbPulse/.github's `.github/workflows/e2e.yml` may use that name (SEC-75)",
            ),
        ),
        (
            ".github/workflows/smoke.yml",
            "",
            "Smoke",
            "push",
            "smoke",
            "    name: e2e (${{ github.ref_name }})\n",
            (
                7,
                "job `smoke` is named `e2e (${{ github.ref_name }})`, which can report the required check `e2e (staging)`; only WebbPulse/.github's `.github/workflows/e2e.yml` may use that name (SEC-75)",
            ),
        ),
        (
            ".github/workflows/smoke.yml",
            "",
            "all-checks-passed",
            "push",
            "smoke",
            "",
            (
                1,
                "the workflow is named `all-checks-passed`, which can report the required check `all-checks-passed`; only the `all-checks-passed` job of `.github/workflows/ci.yml` may use that name (SEC-75)",
            ),
        ),
        (
            ".github/workflows/e2e.yml",
            "WebbPulse/.github",
            "E2E",
            "push",
            "e2e",
            "    name: e2e (staging)\n",
            None,
        ),
        (
            ".github/workflows/python-ci.yml",
            "",
            "Python CI",
            "workflow_call",
            "all-checks-passed",
            "",
            None,
        ),
        (
            ".github/workflows/smoke.yml",
            "",
            "Smoke",
            "push",
            "smoke",
            "    name: e2e (local)\n",
            None,
        ),
    ],
)
def test_required_check_names_only_in_their_canonical_places(
    *,
    tmp_path: Path,
    lint: Lint,
    path: str,
    repository: str,
    workflow_name: str,
    trigger: str,
    job_key: str,
    job_name: str,
    expected: tuple[int, str] | None,
) -> None:
    """A job or workflow named like a required check warns unless it is the canonical one."""
    text = NAMED.format(
        workflow_name=workflow_name, trigger=trigger, job_key=job_key, job_name=job_name
    )
    root = make_repo(tmp_path, {path: text})
    assert lint(root, "--repository", repository) == (
        0,
        [] if expected is None else [f"{path}:{expected[0]}: warning: {expected[1]}"],
    )


def test_this_repository_passes() -> None:
    """The org repository's own workflows and actions meet the standard they enforce."""
    root = Path(__file__).resolve().parents[2]
    assert workflow_lint.main(["--repo-root", str(root)]) == 0


ARTIFACT_WORKFLOW = """\
name: Tests
on:
  pull_request:
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    env:
      TOKEN: ${{{{ secrets.EXAMPLE }}}}
      PLAIN: value
    steps:
      - name: Example
        {step}
"""
UPLOAD_STEP = f"uses: actions/upload-artifact@{SHA} # v7.0.2"


def artifact_repo(root: Path, step: str) -> Path:
    """Create a repository with one workflow whose one step is given.

    Args:
        root: Where to create it.
        step: The step's keys after its name, indented by eight spaces.

    Returns:
        The repository root.
    """
    text = ARTIFACT_WORKFLOW.format(step=step)
    return make_repo(root, {".github/workflows/test.yml": text})


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        (UPLOAD_STEP, "nothing has scanned"),
        ("run: set -x", "traces its commands"),
        ("run: |\n          set -euxo pipefail\n          make", "traces its commands"),
        ("run: set -o xtrace", "traces its commands"),
        ("run: bash -x script.sh", "traces its commands"),
        ("shell: bash -x {0}\n        run: make", "traces its commands"),
        ('run: echo "$TOKEN"', "prints a variable"),
        ('run: true && printf "%s" "${TOKEN:0:4}"', "prints a variable"),
        ('run: echo "a > b $TOKEN"', "prints a variable"),
        ('run: echo "$TOKEN" >&2', "prints a variable"),
        ("run: echo ${{ github.token }}", "prints a variable"),
        (
            'run: echo "$OWN"\n        env:\n          OWN: ${{ github.token }}',
            "prints a variable",
        ),
        ("run: pytest --showlocals", "shows local variables"),
        ("run: pytest \\\n          -l tests", "shows local variables"),
        ("run: python -m pytest --tb=long", "shows local variables"),
        (
            "uses: ./local\n        with:\n          pytest-args: --tb auto",
            "shows local variables",
        ),
        (
            'run: echo "UV_INDEX_${INDEX}_PASSWORD=$VALUE" >> "$GITHUB_ENV"',
            "to `$GITHUB_ENV`",
        ),
        ('run: echo "CODEARTIFACT_AUTH_TOKEN=$VALUE" >> $GITHUB_ENV', "to `$GITHUB_ENV`"),
    ],
)
def test_steps_that_can_leak_credentials_warn_until_enforced(
    tmp_path: Path, lint: Lint, step: str, expected: str
) -> None:
    """Each leak is one warning, and one error once the gate is enforced."""
    root = artifact_repo(tmp_path, step)
    status, lines = lint(root)
    assert (status, len(lines)) == (0, 1), lines
    assert "warning: " in lines[0]
    assert expected in lines[0]
    status, lines = lint(root, "--enforce-artifact-uploads", "true")
    assert (status, len(lines)) == (1, 1)
    assert "warning: " not in lines[0]


@pytest.mark.parametrize(
    "step",
    [
        "uses: ./actions/scanned-upload",
        "run: set -euo pipefail",
        'run: echo "::add-mask::$TOKEN"',
        'run: echo "$TOKEN" | docker login --password-stdin',
        'run: echo "token=$TOKEN" >> "$GITHUB_OUTPUT"',
        'run: echo "$PLAIN $TOKEN_COUNT ${TOKEN:+set}"',
        "run: pytest --tb=short -q tests",
        "run: ls -l && pytest --tb short",
        'run: echo "UV_INDEX_${INDEX}_USERNAME=aws" >> "$GITHUB_ENV"',
        'run: echo "password-env=UV_INDEX_${INDEX}_PASSWORD" >> "$GITHUB_OUTPUT"',
        """run: echo "Export it with echo \\"E2E_USER_PASSWORD=<value>\\" >> \\"\\$GITHUB_ENV\\"\"""",
    ],
)
def test_safe_steps_pass(tmp_path: Path, lint: Lint, step: str) -> None:
    """Masking, pipes, files, other variables, short tracebacks and non-secret env writes are accepted."""
    if step.startswith("run: ls"):
        step = "run: |\n          ls -l\n          pytest --tb short"
    assert lint(artifact_repo(tmp_path, step)) == (0, [])


def test_a_direct_upload_needs_an_exact_allowlist_entry(
    tmp_path: Path, lint: Lint
) -> None:
    """The repository, the file and the step name must all match."""
    allowlist = tmp_path / "uploads.toml"
    allowlist.write_text(
        '[[upload]]\nrepository = "WebbPulse/example"\nfile = ".github/workflows/test.yml"\n'
        'step = "Example"\nreason = "Counts only."\n',
        encoding="utf-8",
    )
    root = artifact_repo(tmp_path / "repo", UPLOAD_STEP)
    options = ("--upload-allowlist", str(allowlist), "--repository")
    assert lint(root, *options, "webbpulse/Example") == (0, [])
    assert len(lint(root, *options, "WebbPulse/other")[1]) == 1


def test_an_upload_entry_without_a_reason_fails_the_run(
    tmp_path: Path, lint: Lint
) -> None:
    """An exception nobody explained is not an exception."""
    allowlist = tmp_path / "uploads.toml"
    allowlist.write_text(
        '[[upload]]\nrepository = "a/b"\nfile = "c"\nstep = "d"\n', encoding="utf-8"
    )
    root = artifact_repo(tmp_path / "repo", UPLOAD_STEP)
    status, lines = lint(root, "--upload-allowlist", str(allowlist))
    assert status == 1
    assert "needs a non-empty `reason`" in lines[0]


def test_every_shipped_upload_exception_names_a_real_step() -> None:
    """An entry whose step was renamed or removed must go."""
    root = Path(__file__).resolve().parents[2]
    for entry in workflow_lint.load_uploads(workflow_lint.DEFAULT_UPLOAD_ALLOWLIST):
        assert f"name: {entry.step}" in (root / entry.file).read_text(encoding="utf-8")
