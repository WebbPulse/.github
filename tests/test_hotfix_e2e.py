"""Behaviour of tools/hotfix-e2e/hotfix_e2e.py and the e2e.yml job that runs it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "hotfix-e2e"))

import hotfix_e2e  # noqa: E402
from hotfix_e2e import Options  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Mapping

    from hotfix_e2e import CheckRun, E2eState

WORKFLOW = ROOT / ".github" / "workflows" / "e2e.yml"
REPOSITORY = "WebbPulse/Example"


class FakeApi:
    """Records published check runs and answers check run listings from a script."""

    def __init__(self, *listings: list[CheckRun]) -> None:
        """Keep the listings to answer, one per read, repeating the last.

        Args:
            *listings: The check runs each successive read returns.
        """
        self.listings = list(listings)
        self.reads: list[str] = []
        self.published: list[Mapping[str, object]] = []

    def check_runs(self, repository: str, sha: str) -> list[CheckRun]:
        """Answer the next scripted listing.

        Args:
            repository: The repository as owner/name.
            sha: The commit read.

        Returns:
            The next scripted listing.
        """
        assert repository == REPOSITORY
        self.reads.append(sha)
        if len(self.listings) > 1:
            return self.listings.pop(0)
        return self.listings[0] if self.listings else []

    def create_check_run(self, repository: str, body: Mapping[str, object]) -> None:
        """Record a published check run.

        Args:
            repository: The repository as owner/name.
            body: The check run request body.
        """
        assert repository == REPOSITORY
        self.published.append(body)


def e2e_run(
    run_id: int,
    status: str,
    conclusion: str | None,
    *,
    app: str = "github-actions",
    external_id: str = "",
) -> CheckRun:
    """Build an `e2e (staging)` check run.

    Args:
        run_id: The check run id.
        status: Its status.
        conclusion: Its conclusion.
        app: The slug of the app that published it.
        external_id: The external id its publisher set; the staging pipeline sets one.

    Returns:
        The check run.
    """
    return {
        "id": run_id,
        "name": "e2e (staging)",
        "status": status,
        "conclusion": conclusion,
        "app": {"slug": app},
        "external_id": external_id,
    }


GREEN = [e2e_run(1, "completed", "success")]


def git(repo: Path, *args: str) -> str:
    """Run git in a test repository.

    Args:
        repo: The repository.
        *args: The git arguments.

    Returns:
        The standard output, stripped.
    """
    result = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def commit(repo: Path, files: Mapping[str, str | None], message: str) -> str:
    """Write, delete and commit files on the current branch.

    Args:
        repo: The repository.
        files: Each path mapped to its new content, or None to delete it.
        message: The commit message.

    Returns:
        The new commit id.
    """
    for path, content in files.items():
        target = repo / path
        if content is None:
            git(repo, "rm", "-q", path)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        git(repo, "add", path)
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def make_repo(
    tmp_path: Path, hotfix: Mapping[str, str | None], staging: Mapping[str, str | None]
) -> tuple[Path, str]:
    """Build a repository with main, a staging branch and a hotfix branch off main.

    Both branches start from the same main commit holding app.py, old.py and run.sh.
    Remote-tracking refs for main and staging stand in for the fetched origin.

    Args:
        tmp_path: A scratch directory.
        hotfix: The files the hotfix commit writes or deletes.
        staging: The files staging's own commit writes or deletes.

    Returns:
        The repository and the hotfix head commit.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    commit(repo, {"app.py": "v1\n", "old.py": "old\n", "run.sh": "echo\n"}, "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "-b", "staging")
    git(
        repo,
        "update-ref",
        "refs/remotes/origin/staging",
        commit(repo, staging, "staging"),
    )
    git(repo, "checkout", "-q", "-b", "hotfix", "main")
    return repo, commit(repo, hotfix, "hotfix")


def options(
    repo: Path, head_sha: str, *, head_ref: str = "hotfix", attempts: int = 1
) -> Options:
    """Build the tool's options for a test repository.

    Args:
        repo: The repository.
        head_sha: The pull request head.
        head_ref: The pull request head branch.
        attempts: Reads of a pending staging e2e.

    Returns:
        The options.
    """
    return Options(
        repo_dir=repo,
        repository=REPOSITORY,
        head_sha=head_sha,
        head_ref=head_ref,
        base_ref="main",
        staging_branch="staging",
        attempts=attempts,
        poll_seconds=120,
        details_url="https://github.com/WebbPulse/Example/actions/runs/1",
    )


def published_conclusion(api: FakeApi) -> object:
    """Return the conclusion of the single check run published.

    Args:
        api: The fake API.

    Returns:
        The published conclusion.
    """
    assert len(api.published) == 1
    return api.published[0]["conclusion"]


def test_identical_change_with_green_staging_e2e_passes(tmp_path: Path) -> None:
    """A change staging already holds, on a staging head whose e2e passed, earns success."""
    repo, head = make_repo(
        tmp_path, {"app.py": "v2\n"}, {"app.py": "v2\n", "other.py": "x\n"}
    )
    api = FakeApi(GREEN)
    verdict = hotfix_e2e.run(options(repo, head), api)
    assert verdict.conclusion == "success"
    assert published_conclusion(api) == "success"
    body = api.published[0]
    assert body["name"] == "e2e (staging)"
    assert body["head_sha"] == head
    assert api.reads == [git(repo, "rev-parse", "refs/remotes/origin/staging")]


def test_differing_content_fails_naming_the_path(tmp_path: Path) -> None:
    """A changed file whose staging content differs fails without reading staging e2e."""
    repo, head = make_repo(tmp_path, {"app.py": "v2\n"}, {"app.py": "v3\n"})
    api = FakeApi(GREEN)
    verdict = hotfix_e2e.run(options(repo, head), api)
    assert verdict.conclusion == "failure"
    assert published_conclusion(api) == "failure"
    assert "`app.py`: content differs on staging" in verdict.summary
    assert "Land this change on staging first" in verdict.summary
    assert api.reads == []


def test_change_missing_from_staging_fails(tmp_path: Path) -> None:
    """A file the hotfix adds that staging lacks fails."""
    repo, head = make_repo(tmp_path, {"new.py": "n\n"}, {})
    verdict = hotfix_e2e.run(options(repo, head), FakeApi(GREEN))
    assert verdict.conclusion == "failure"
    assert "`new.py`: missing on staging" in verdict.summary


def test_mode_change_counts_as_a_difference(tmp_path: Path) -> None:
    """Identical bytes with a different file mode are not the same change."""
    repo, _ = make_repo(tmp_path, {}, {})
    git(repo, "update-index", "--chmod=+x", "run.sh")
    git(repo, "commit", "-q", "-m", "exec")
    head = git(repo, "rev-parse", "HEAD")
    verdict = hotfix_e2e.run(options(repo, head), FakeApi(GREEN))
    assert verdict.conclusion == "failure"
    assert "`run.sh`: mode 100644 on staging, 100755 here" in verdict.summary


@pytest.mark.parametrize(
    ("staging", "expected"),
    [({"old.py": None}, "success"), ({}, "failure")],
    ids=["deleted-on-staging", "still-on-staging"],
)
def test_deleted_file_must_be_gone_from_staging(
    tmp_path: Path, staging: dict[str, str | None], expected: str
) -> None:
    """A deletion passes only when staging deleted the file too."""
    repo, head = make_repo(tmp_path, {"old.py": None}, staging)
    verdict = hotfix_e2e.run(options(repo, head), FakeApi(GREEN))
    assert verdict.conclusion == expected
    if expected == "failure":
        assert (
            "`old.py`: deleted by this pull request but still present on staging"
            in verdict.summary
        )


@pytest.mark.parametrize(
    ("staging", "expected"),
    [
        ({"old.py": None, "renamed.py": "old\n"}, "success"),
        ({"renamed.py": "old\n"}, "failure"),
        ({"old.py": None, "renamed.py": "changed\n"}, "failure"),
    ],
    ids=[
        "renamed-on-staging",
        "old-path-left-on-staging",
        "renamed-with-other-content",
    ],
)
def test_renamed_file_needs_both_paths_to_match(
    tmp_path: Path, staging: dict[str, str | None], expected: str
) -> None:
    """A rename passes only when staging has the new path's content and lacks the old path."""
    repo, head = make_repo(tmp_path, {"old.py": None, "renamed.py": "old\n"}, staging)
    verdict = hotfix_e2e.run(options(repo, head), FakeApi(GREEN))
    assert verdict.conclusion == expected


@pytest.mark.parametrize(
    ("listing", "state"),
    [
        ([e2e_run(1, "completed", "failure")], "failure"),
        ([e2e_run(1, "completed", "cancelled")], "failure"),
        ([], "missing"),
        ([e2e_run(1, "completed", "success", app="someone-else")], "missing"),
        ([e2e_run(1, "in_progress", None)], "pending"),
        (
            [e2e_run(1, "completed", "success"), e2e_run(2, "completed", "failure")],
            "failure",
        ),
        (
            [e2e_run(2, "completed", "success"), e2e_run(1, "completed", "failure")],
            "success",
        ),
    ],
    ids=[
        "red",
        "cancelled",
        "missing",
        "other-app",
        "pending",
        "newest-red",
        "newest-green",
    ],
)
def test_staging_e2e_state_reads_the_newest_actions_run(
    listing: list[CheckRun], state: E2eState
) -> None:
    """Only GitHub Actions' newest `e2e (staging)` run on the staging head counts."""
    assert hotfix_e2e.e2e_state(listing) == state


@pytest.mark.parametrize(
    ("listing", "words"),
    [
        ([e2e_run(1, "completed", "failure")], "failed on the staging head"),
        ([], "has no `e2e (staging)` check run"),
        ([e2e_run(1, "queued", None)], "did not finish in time"),
    ],
    ids=["red", "missing", "pending"],
)
def test_identical_change_fails_unless_staging_e2e_is_green(
    tmp_path: Path, listing: list[CheckRun], words: str
) -> None:
    """Identical files are not enough: the staging head must carry a green e2e."""
    repo, head = make_repo(tmp_path, {"app.py": "v2\n"}, {"app.py": "v2\n"})
    api = FakeApi(listing)
    verdict = hotfix_e2e.run(options(repo, head, attempts=3), api, sleep=lambda _: None)
    assert verdict.conclusion == "failure"
    assert published_conclusion(api) == "failure"
    assert words in verdict.summary


def test_pending_staging_e2e_is_waited_for(tmp_path: Path) -> None:
    """A staging e2e still running is read again, and its green result counts."""
    repo, head = make_repo(tmp_path, {"app.py": "v2\n"}, {"app.py": "v2\n"})
    api = FakeApi([e2e_run(1, "in_progress", None)], GREEN)
    waits: list[float] = []
    verdict = hotfix_e2e.run(options(repo, head, attempts=3), api, sleep=waits.append)
    assert verdict.conclusion == "success"
    assert waits == [120]
    assert len(api.reads) == 2


def test_release_pull_request_from_staging_is_skipped(tmp_path: Path) -> None:
    """A head branch of staging publishes nothing and reads nothing."""
    repo, head = make_repo(tmp_path, {"app.py": "v2\n"}, {})
    api = FakeApi(GREEN)
    verdict = hotfix_e2e.run(options(repo, head, head_ref="staging"), api)
    assert verdict.conclusion == "skipped"
    assert api.published == []
    assert api.reads == []


def make_release_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Build a repository whose release head is an older staging commit.

    Staging moves on after the release commit and changes the same file again, so the
    release head no longer matches the staging head.

    Args:
        tmp_path: A scratch directory.

    Returns:
        The repository, the release head and the newer staging head.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    commit(repo, {"app.py": "v1\n"}, "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "-b", "staging")
    release = commit(repo, {"app.py": "v2\n"}, "release candidate")
    newer = commit(repo, {"app.py": "v3\n", "new.py": "x\n"}, "later staging work")
    git(repo, "update-ref", "refs/remotes/origin/staging", newer)
    git(repo, "branch", "release/2026-12-27", release)
    return repo, release, newer


PIPELINE_GREEN = e2e_run(1, "completed", "success", external_id="e2e-slot:held")
TOOL_RED = e2e_run(2, "completed", "failure")


@pytest.mark.parametrize(
    "listing",
    [
        [PIPELINE_GREEN],
        [PIPELINE_GREEN, TOOL_RED, e2e_run(3, "completed", "failure")],
        [e2e_run(1, "completed", "success", external_id="e2e-run")],
    ],
    ids=["slot-held", "after-tool-failures", "no-slot"],
)
def test_release_head_on_staging_passes_on_its_own_pipeline_e2e(
    tmp_path: Path, listing: list[CheckRun]
) -> None:
    """A head already on staging earns success from the pipeline's green e2e on it.

    The failures this tool published on the head before are not the pipeline's, so they
    do not hide its green run.
    """
    repo, release, newer = make_release_repo(tmp_path)
    api = FakeApi(listing)
    verdict = hotfix_e2e.run(options(repo, release, head_ref="release/2026-12-27"), api)
    assert verdict.conclusion == "success"
    assert published_conclusion(api) == "success"
    assert api.published[0]["head_sha"] == release
    assert api.reads == [release]
    assert release in verdict.summary
    assert newer in verdict.summary


def test_release_head_is_not_certified_by_this_tools_own_success(
    tmp_path: Path,
) -> None:
    """A success without a pipeline external id does not count, so the head is compared."""
    repo, release, newer = make_release_repo(tmp_path)
    api = FakeApi([e2e_run(5, "completed", "success")], GREEN)
    verdict = hotfix_e2e.run(options(repo, release, head_ref="release/2026-12-27"), api)
    assert verdict.conclusion == "failure"
    assert "`app.py`: content differs on staging" in verdict.summary
    assert api.reads == [release]
    assert newer in verdict.summary


def test_release_head_with_red_pipeline_e2e_falls_back_to_the_staging_head(
    tmp_path: Path,
) -> None:
    """A red pipeline e2e on the head falls back to comparing with the staging head."""
    repo, release, _ = make_release_repo(tmp_path)
    git(repo, "update-ref", "refs/remotes/origin/staging", release)
    red = e2e_run(1, "completed", "failure", external_id="e2e-slot:held")
    api = FakeApi([red])
    verdict = hotfix_e2e.run(options(repo, release, head_ref="release/2026-12-27"), api)
    assert verdict.conclusion == "failure"
    assert "failed on the staging head" in verdict.summary
    assert api.reads == [release, release]


def test_pipeline_only_state_ignores_runs_without_a_pipeline_external_id() -> None:
    """Only the staging pipeline's marked runs count when pipeline_only is set."""
    listing = [PIPELINE_GREEN, TOOL_RED]
    assert hotfix_e2e.e2e_state(listing) == "failure"
    assert hotfix_e2e.e2e_state(listing, pipeline_only=True) == "success"
    assert hotfix_e2e.e2e_state([TOOL_RED], pipeline_only=True) == "missing"


def test_mismatch_list_is_capped() -> None:
    """A huge diff lists the first paths and counts the rest."""
    mismatches = [
        hotfix_e2e.Mismatch(path=f"f{index}", reason="missing on staging")
        for index in range(60)
    ]
    verdict = hotfix_e2e.decide(
        head_ref="hotfix",
        staging_branch="staging",
        staging_sha="a" * 40,
        mismatches=mismatches,
        state=None,
    )
    assert "- and 10 more" in verdict.summary
    assert "(60 paths)" in verdict.title


def load_jobs() -> dict[str, dict[str, object]]:
    """Parse e2e.yml's jobs.

    Returns:
        The jobs by id.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    jobs = document["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def test_hotfix_job_is_least_privilege_and_bounded() -> None:
    """The hotfix job reads contents, writes checks, and nothing else."""
    job = load_jobs()["hotfix"]
    assert job["permissions"] == {"contents": "read", "checks": "write"}
    assert isinstance(job["timeout-minutes"], int)


def test_hotfix_job_runs_only_for_same_repository_pull_requests_into_main_not_from_staging() -> (
    None
):
    """Release pull requests, forks and other events never run the hotfix job."""
    condition = str(load_jobs()["hotfix"]["if"])
    assert "github.event_name == 'pull_request'" in condition
    assert "github.event.pull_request.base.ref == inputs.production-branch" in condition
    assert "github.event.pull_request.head.ref != inputs.staging-branch" in condition
    assert (
        "github.event.pull_request.head.repo.full_name == github.repository"
        in condition
    )


def test_pull_requests_never_run_the_deployed_suite() -> None:
    """The gate, and so the suite that needs it, skips every pull request event."""
    assert load_jobs()["gate"]["if"] == "github.event_name != 'pull_request'"


def test_workflow_never_runs_on_pull_request_target() -> None:
    """The workflow carries no pull_request_target trigger or reference."""
    assert "pull_request_target" not in WORKFLOW.read_text(encoding="utf-8")


def test_hotfix_job_publishes_on_the_pull_request_head() -> None:
    """The check run goes on the head commit the ruleset reads, never the merge commit."""
    steps = load_jobs()["hotfix"]["steps"]
    assert isinstance(steps, list)
    script = next(step for step in steps if "hotfix_e2e.py" in str(step.get("run", "")))
    environment = script["env"]
    assert environment["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    checkout = next(
        step for step in steps if step.get("with", {}).get("path") == ".hotfix-e2e-repo"
    )
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False
