"""PLAT-726: tools/release-freeze freezes staging only while a ready release PR awaits e2e."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "release-freeze"))

import release_freeze  # noqa: E402
from release_freeze import ApiError  # noqa: E402

if TYPE_CHECKING:
    from release_freeze import CheckRun, Pull

WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "release-freeze.yml"
README = WORKFLOWS / "README.md"
REPOSITORY = "WebbPulse/Example"
RELEASE_SHA = "a" * 40
OTHER_SHA = "b" * 40


class FakeApi:
    """Answers the two reads from fixed data and records every call."""

    def __init__(
        self,
        pulls: list[Pull],
        runs: dict[str, list[CheckRun]] | None = None,
        *,
        fail: bool = False,
    ) -> None:
        """Keep the scripted answers.

        Args:
            pulls: The open pull requests into production.
            runs: The `e2e (staging)` check runs per commit.
            fail: Raise ApiError on the pull request listing.
        """
        self.pulls = pulls
        self.runs = runs or {}
        self.fail = fail
        self.calls: list[str] = []

    def open_pulls(self, repository: str, base: str) -> list[Pull]:
        """Answer the scripted pull requests.

        Args:
            repository: The repository as owner/name.
            base: The base branch.

        Returns:
            The scripted pull requests.

        Raises:
            ApiError: When the fake was told to fail.
        """
        assert repository == REPOSITORY
        self.calls.append(f"pulls:{base}")
        if self.fail:
            message = "GET pulls returned HTTP 502"
            raise ApiError(message)
        return self.pulls

    def check_runs(self, repository: str, sha: str) -> list[CheckRun]:
        """Answer the scripted check runs for one commit.

        Args:
            repository: The repository as owner/name.
            sha: The commit.

        Returns:
            The scripted check runs.
        """
        assert repository == REPOSITORY
        self.calls.append(f"checks:{sha}")
        return self.runs.get(sha, [])


def pull(
    number: int = 7,
    *,
    ref: str = "release/2026-12-18-aaaaaaa",
    sha: str = RELEASE_SHA,
    draft: bool = False,
    repository: str = REPOSITORY,
) -> Pull:
    """Build an open pull request into production.

    Args:
        number: Its number.
        ref: Its head branch.
        sha: Its head commit.
        draft: Whether it is a draft.
        repository: The repository its head lives in.

    Returns:
        The pull request.
    """
    return {
        "number": number,
        "title": "Release 2026-12-18: example",
        "html_url": f"https://github.com/{REPOSITORY}/pull/{number}",
        "draft": draft,
        "head": {"ref": ref, "sha": sha, "repo": {"full_name": repository}},
    }


def e2e(
    run_id: int,
    status: str,
    conclusion: str | None = None,
    *,
    app: str = "github-actions",
) -> CheckRun:
    """Build an `e2e (staging)` check run.

    Args:
        run_id: Its id.
        status: Its status.
        conclusion: Its conclusion.
        app: The slug of the app that published it.

    Returns:
        The check run.
    """
    return {
        "id": run_id,
        "name": "e2e (staging)",
        "status": status,
        "conclusion": conclusion,
        "app": {"slug": app},
    }


def judge(api: FakeApi, *extra: str) -> int:
    """Run the command line against a fake API.

    Args:
        api: The fake API.
        *extra: Extra command line arguments.

    Returns:
        The exit status.
    """
    return release_freeze.main(["--repository", REPOSITORY, *extra], api)


@pytest.fixture(autouse=True)
def _no_runner_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the tool from writing to a real runner's summary or output files.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
    """
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)


def test_no_release_pull_request_means_no_freeze() -> None:
    """With no release pull request open there is no freeze, and one listing call is made."""
    api = FakeApi([])
    verdict = release_freeze.run(release_freeze.parse_options(["--repository", REPOSITORY]), api)
    assert not verdict.frozen
    assert api.calls == ["pulls:main"]


def test_an_open_release_with_pending_e2e_freezes_staging_and_names_it() -> None:
    """A ready release whose staging e2e is running freezes staging and is named."""
    api = FakeApi([pull(12)], {RELEASE_SHA: [e2e(1, "in_progress")]})
    verdict = release_freeze.run(release_freeze.parse_options(["--repository", REPOSITORY]), api)
    assert verdict.frozen
    assert "#12" in verdict.title
    assert api.calls == ["pulls:main", f"checks:{RELEASE_SHA}"]


def test_an_open_release_with_no_e2e_yet_freezes_staging() -> None:
    """A ready release with no staging e2e yet freezes staging."""
    verdict = release_freeze.run(
        release_freeze.parse_options(["--repository", REPOSITORY]), FakeApi([pull()])
    )
    assert verdict.frozen
    assert "missing" in verdict.summary


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled"])
def test_a_finished_e2e_lifts_the_freeze(conclusion: str) -> None:
    """A finished staging e2e lifts the freeze whatever its conclusion."""
    api = FakeApi([pull()], {RELEASE_SHA: [e2e(1, "completed", conclusion)]})
    verdict = release_freeze.run(release_freeze.parse_options(["--repository", REPOSITORY]), api)
    assert not verdict.frozen


def test_the_newest_e2e_run_decides() -> None:
    """A re-run e2e that is still queued freezes staging again."""
    runs = [e2e(1, "completed", "success"), e2e(2, "queued")]
    api = FakeApi([pull()], {RELEASE_SHA: runs})
    verdict = release_freeze.run(release_freeze.parse_options(["--repository", REPOSITORY]), api)
    assert verdict.frozen


def test_an_e2e_check_from_another_app_does_not_count() -> None:
    """Only GitHub Actions' e2e (staging) lifts the freeze."""
    api = FakeApi([pull()], {RELEASE_SHA: [e2e(5, "completed", "success", app="impostor")]})
    verdict = release_freeze.run(release_freeze.parse_options(["--repository", REPOSITORY]), api)
    assert verdict.frozen


def test_a_staging_headed_release_freezes_like_a_release_branch() -> None:
    """A staging to main pull request is a release too."""
    api = FakeApi([pull(ref="staging")])
    verdict = release_freeze.run(release_freeze.parse_options(["--repository", REPOSITORY]), api)
    assert verdict.frozen


@pytest.mark.parametrize(
    "candidate",
    [
        pull(draft=True),
        pull(ref="tw/hotfix-login"),
        pull(repository="someone/fork"),
    ],
    ids=["draft", "hotfix", "fork"],
)
def test_a_pull_request_that_is_not_a_ready_release_does_not_freeze(candidate: Pull) -> None:
    """Drafts, hotfixes and fork heads are not ready releases, so no checks are read."""
    api = FakeApi([candidate])
    verdict = release_freeze.run(release_freeze.parse_options(["--repository", REPOSITORY]), api)
    assert not verdict.frozen
    assert api.calls == ["pulls:main"]


def test_a_closed_or_merged_release_is_absent_from_the_open_listing_so_no_freeze() -> None:
    """Once the release merges or closes it leaves the open listing, so even enforced passes."""
    api = FakeApi([pull(ref="tw/unrelated", sha=OTHER_SHA)])
    assert judge(api, "--enforce") == 0


def test_one_waiting_release_among_several_keeps_the_freeze() -> None:
    """Any release still awaiting e2e keeps the freeze, naming only that one."""
    api = FakeApi(
        [pull(3, sha=RELEASE_SHA), pull(4, ref="staging", sha=OTHER_SHA)],
        {RELEASE_SHA: [e2e(1, "completed", "success")]},
    )
    verdict = release_freeze.run(release_freeze.parse_options(["--repository", REPOSITORY]), api)
    assert verdict.frozen
    assert "#4" in verdict.title
    assert "#3" not in verdict.title


def test_report_only_by_default_warns_and_passes(capsys: pytest.CaptureFixture[str]) -> None:
    """Without --enforce a freeze is a warning and the check passes."""
    assert judge(FakeApi([pull()])) == 0
    assert "::warning title=Release freeze (report-only)::" in capsys.readouterr().out


def test_enforced_freeze_fails(capsys: pytest.CaptureFixture[str]) -> None:
    """With --enforce a freeze fails the check."""
    assert judge(FakeApi([pull()]), "--enforce") == 1
    assert "::error title=Release freeze::" in capsys.readouterr().out


def test_enforced_with_no_freeze_passes() -> None:
    """With --enforce and no freeze the check passes."""
    api = FakeApi([pull()], {RELEASE_SHA: [e2e(1, "completed", "success")]})
    assert judge(api, "--enforce") == 0


def test_an_api_error_fails_only_when_enforced(capsys: pytest.CaptureFixture[str]) -> None:
    """An unreadable freeze warns report-only and fails closed when enforced."""
    assert judge(FakeApi([], fail=True)) == 0
    assert "::warning::" in capsys.readouterr().out
    assert judge(FakeApi([], fail=True), "--enforce") == 1
    assert "::error::" in capsys.readouterr().out


def test_custom_branch_names_are_honoured() -> None:
    """The staging and production branch names come from the caller."""
    api = FakeApi([pull(ref="develop")])
    options = release_freeze.parse_options(
        ["--repository", REPOSITORY, "--staging-branch", "develop", "--production-branch", "prod"]
    )
    assert release_freeze.run(options, api).frozen
    assert api.calls[0] == "pulls:prod"


def test_the_verdict_is_written_to_the_summary_and_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verdict reaches the step summary and the frozen output."""
    summary = tmp_path / "summary.md"
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    judge(FakeApi([pull(9)]))
    assert "#9" in summary.read_text(encoding="utf-8")
    assert output.read_text(encoding="utf-8") == "frozen=true\n"


def test_a_missing_token_fails_only_when_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing token warns report-only and fails when enforced."""
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert release_freeze.main(["--repository", REPOSITORY]) == 0
    assert release_freeze.main(["--repository", REPOSITORY, "--enforce"]) == 1


def workflow() -> dict[object, object]:
    """Load the shared workflow.

    Returns:
        The parsed workflow.
    """
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def test_the_workflow_is_report_only_by_default() -> None:
    """The shared workflow passes --enforce only when the caller opts in."""
    inputs = workflow()[True]["workflow_call"]["inputs"]
    assert inputs["enforce"]["default"] is False
    run = workflow()["jobs"]["freeze"]["steps"][-1]["run"]
    assert "--enforce" in run
    assert '"$ENFORCE" = "true"' in run


def test_the_workflow_reads_with_least_privilege() -> None:
    """The workflow grants read scopes only, with a timeout and concurrency."""
    document = workflow()
    assert document["permissions"] == {"contents": "read"}
    job = document["jobs"]["freeze"]
    assert job["permissions"] == {"contents": "read", "pull-requests": "read", "checks": "read"}
    assert job["timeout-minutes"] <= 15
    assert document["concurrency"]["cancel-in-progress"] is True


def test_the_workflow_judges_only_pull_requests_into_staging() -> None:
    """The job runs only on pull requests into the staging branch."""
    condition = workflow()["jobs"]["freeze"]["if"]
    assert "github.event_name == 'pull_request'" in condition
    assert "github.event.pull_request.base.ref == inputs.staging-branch" in condition


def test_the_readme_documents_the_check_and_how_to_enforce_it() -> None:
    """The README documents the workflow and the opt-in to enforce."""
    text = README.read_text(encoding="utf-8")
    assert "## `release-freeze.yml`" in text
    assert "enforce: true" in text
