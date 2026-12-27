"""PLAT-747: tools/workflow-review requires the Reviewer App's approval of a workflow change's head."""

from __future__ import annotations

import io
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "workflow-review"))

import workflow_review  # noqa: E402
from workflow_review import ApiError, RestClient  # noqa: E402

if TYPE_CHECKING:
    from workflow_review import Pull, PullFile, Review

WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "workflow-review.yml"
README = WORKFLOWS / "README.md"
REPOSITORY = "WebbPulse/Example"
HEAD = "a" * 40
OLD = "b" * 40
REVIEWER = 370642450
STRANGER = 99
NUMBER = 12


class FakeApi:
    """Answers the reads from fixed data and records every call."""

    def __init__(
        self,
        files: list[PullFile],
        reviews: list[Review] | None = None,
        *,
        pull: Pull | None = None,
        app_id: int = workflow_review.REVIEWER_APP_ID,
        fail: bool = False,
    ) -> None:
        """Keep the scripted answers.

        Args:
            files: The files the pull request changes.
            reviews: Its reviews.
            pull: The pull request, or None for an open one into staging at HEAD.
            app_id: The id the Reviewer App's slug resolves to.
            fail: Raise ApiError on the reviews listing.
        """
        self.files_ = files
        self.reviews_ = reviews or []
        self.pull_: Pull = pull or {
            "number": NUMBER,
            "state": "open",
            "base": {"ref": "staging"},
            "head": {"ref": "tw/change", "sha": HEAD},
        }
        self.app_id_ = app_id
        self.fail = fail
        self.calls: list[str] = []

    def pull(self, repository: str, number: int) -> Pull:
        """Answer the scripted pull request.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.

        Returns:
            The scripted pull request.
        """
        assert (repository, number) == (REPOSITORY, NUMBER)
        self.calls.append("pull")
        return self.pull_

    def files(self, repository: str, number: int) -> list[PullFile]:
        """Answer the scripted files.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.

        Returns:
            The scripted files.
        """
        assert (repository, number) == (REPOSITORY, NUMBER)
        self.calls.append("files")
        return self.files_

    def reviews(self, repository: str, number: int) -> list[Review]:
        """Answer the scripted reviews.

        Args:
            repository: The repository as owner/name.
            number: The pull request number.

        Returns:
            The scripted reviews.

        Raises:
            ApiError: When the fake was told to fail.
        """
        assert (repository, number) == (REPOSITORY, NUMBER)
        self.calls.append("reviews")
        if self.fail:
            message = "GET reviews returned HTTP 502"
            raise ApiError(message)
        return self.reviews_

    def app_id(self, slug: str) -> int:
        """Answer the scripted App id.

        Args:
            slug: The App's slug.

        Returns:
            The scripted id.
        """
        self.calls.append(f"app:{slug}")
        return self.app_id_

    def bot_user_id(self, slug: str) -> int:
        """Answer the Reviewer App's bot user id.

        Args:
            slug: The App's slug.

        Returns:
            The bot user id.
        """
        self.calls.append(f"bot:{slug}")
        return REVIEWER


def review(review_id: int, state: str, *, sha: str = HEAD, user: int = REVIEWER) -> Review:
    """Build a review.

    Args:
        review_id: Its id.
        state: Its state.
        sha: The commit it was submitted against.
        user: The reviewer's account id.

    Returns:
        The review.
    """
    return {"id": review_id, "state": state, "commit_id": sha, "user": {"id": user, "login": "x"}}


WORKFLOW_CHANGE: list[PullFile] = [{"filename": "app/main.py"}, {"filename": ".github/workflows/ci.yml"}]


def judge(api: FakeApi, *extra: str) -> int:
    """Run the command line against a fake API.

    Args:
        api: The fake API.
        *extra: Extra command line arguments.

    Returns:
        The exit status.
    """
    return workflow_review.main(["--repository", REPOSITORY, "--pull", str(NUMBER), *extra], api)


def verdict(api: FakeApi) -> workflow_review.Verdict | None:
    """Judge a pull request with the default options.

    Args:
        api: The fake API.

    Returns:
        The verdict.
    """
    options = workflow_review.parse_options(["--repository", REPOSITORY, "--pull", str(NUMBER)])
    return workflow_review.run(options, api)


@pytest.fixture(autouse=True)
def _no_runner_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the tool from writing to a real runner's summary or output files.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
    """
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)


def test_a_change_with_no_workflow_needs_no_review_and_reads_none() -> None:
    """A pull request that touches no workflow passes without reading reviews or the App."""
    api = FakeApi([{"filename": "app/main.py"}])
    result = verdict(api)
    assert result is not None
    assert result.state == "not-needed"
    assert api.calls == ["pull", "files"]


def test_an_approval_of_the_head_by_the_reviewer_app_passes() -> None:
    """The Reviewer App's APPROVED review at the current head satisfies the check."""
    result = verdict(FakeApi(WORKFLOW_CHANGE, [review(5, "APPROVED")]))
    assert result is not None
    assert result.state == "approved"
    assert "`.github/workflows/ci.yml`" in result.summary


def test_a_workflow_change_with_no_review_is_missing() -> None:
    """A workflow change nobody approved is missing its review."""
    result = verdict(FakeApi(WORKFLOW_CHANGE))
    assert result is not None
    assert result.state == "missing"
    assert "webbpulse-reviewer[bot]" in result.title


def test_an_approval_of_an_earlier_head_does_not_count() -> None:
    """An approval submitted before the latest push is stale."""
    result = verdict(FakeApi(WORKFLOW_CHANGE, [review(5, "APPROVED", sha=OLD)]))
    assert result is not None
    assert result.state == "missing"


def test_an_approval_by_another_account_does_not_count() -> None:
    """Only the Reviewer App's bot user, matched by id, can approve."""
    result = verdict(FakeApi(WORKFLOW_CHANGE, [review(5, "APPROVED", user=STRANGER)]))
    assert result is not None
    assert result.state == "missing"


def test_a_dismissed_approval_does_not_count() -> None:
    """GitHub marks a dismissed review DISMISSED, and that is no approval."""
    result = verdict(FakeApi(WORKFLOW_CHANGE, [review(5, "DISMISSED")]))
    assert result is not None
    assert result.state == "missing"


def test_a_later_request_for_changes_supersedes_an_approval() -> None:
    """The newest decisive review of the head decides."""
    result = verdict(FakeApi(WORKFLOW_CHANGE, [review(5, "APPROVED"), review(6, "CHANGES_REQUESTED")]))
    assert result is not None
    assert result.state == "missing"
    assert "requests changes" in result.title


def test_a_comment_after_an_approval_keeps_it() -> None:
    """A COMMENTED review decides nothing, so the earlier approval stands."""
    result = verdict(FakeApi(WORKFLOW_CHANGE, [review(5, "APPROVED"), review(6, "COMMENTED")]))
    assert result is not None
    assert result.state == "approved"


def test_a_renamed_away_workflow_still_needs_review() -> None:
    """Moving a file out of the workflows directory changes a workflow."""
    files: list[PullFile] = [{"filename": "old/ci.yml", "previous_filename": ".github/workflows/ci.yml"}]
    result = verdict(FakeApi(files))
    assert result is not None
    assert result.state == "missing"


def test_a_file_list_at_the_api_limit_cannot_rule_out_a_workflow_change() -> None:
    """3000 files is the API's limit, so the check asks for a review."""
    files: list[PullFile] = [{"filename": f"src/{index}.py"} for index in range(workflow_review.FILE_LIMIT)]
    result = verdict(FakeApi(files))
    assert result is not None
    assert result.state == "missing"
    assert "cannot be ruled out" in result.summary


def test_a_reviewer_slug_that_resolves_to_another_app_is_an_error() -> None:
    """A renamed or reclaimed slug cannot satisfy the check."""
    with pytest.raises(ApiError, match="not the Reviewer App"):
        verdict(FakeApi(WORKFLOW_CHANGE, [review(5, "APPROVED")], app_id=1))


@pytest.mark.parametrize(
    "pull",
    [
        {"number": NUMBER, "state": "closed", "base": {"ref": "staging"}, "head": {"sha": HEAD}},
        {"number": NUMBER, "state": "open", "base": {"ref": "main"}, "head": {"sha": HEAD}},
    ],
)
def test_a_closed_or_retargeted_pull_request_is_not_judged(pull: Pull) -> None:
    """The check re-reads the pull request, so a stale event judges nothing."""
    api = FakeApi(WORKFLOW_CHANGE, pull=pull)
    assert verdict(api) is None
    assert judge(api, "--enforce") == 0


def test_report_only_by_default_warns_and_passes(capsys: pytest.CaptureFixture[str]) -> None:
    """A missing review is a warning that passes unless enforced."""
    assert judge(FakeApi(WORKFLOW_CHANGE)) == 0
    assert "::warning title=Workflow review (report-only)::" in capsys.readouterr().out


def test_an_enforced_missing_review_fails(capsys: pytest.CaptureFixture[str]) -> None:
    """Enforced, a missing review fails the check."""
    assert judge(FakeApi(WORKFLOW_CHANGE), "--enforce") == 1
    assert "::error title=Workflow review::" in capsys.readouterr().out


def test_an_enforced_approval_passes() -> None:
    """Enforced, the Reviewer App's approval of the head passes."""
    assert judge(FakeApi(WORKFLOW_CHANGE, [review(5, "APPROVED")]), "--enforce") == 0


def test_an_api_error_fails_only_when_enforced(capsys: pytest.CaptureFixture[str]) -> None:
    """An unreadable review warns report-only and fails when enforced."""
    assert judge(FakeApi(WORKFLOW_CHANGE, fail=True)) == 0
    assert "::warning::" in capsys.readouterr().out
    assert judge(FakeApi(WORKFLOW_CHANGE, fail=True), "--enforce") == 1


def test_a_missing_token_fails_only_when_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing token warns report-only and fails when enforced."""
    monkeypatch.delenv("GH_TOKEN", raising=False)
    base = ["--repository", REPOSITORY, "--pull", str(NUMBER)]
    assert workflow_review.main(base) == 0
    assert workflow_review.main([*base, "--enforce"]) == 1


def test_the_verdict_is_written_to_the_summary_and_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verdict reaches the step summary and the verdict output."""
    summary = tmp_path / "summary.md"
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    judge(FakeApi(WORKFLOW_CHANGE))
    assert f"#{NUMBER}" in summary.read_text(encoding="utf-8")
    assert output.read_text(encoding="utf-8") == "verdict=missing\n"


class FakeResponse(io.BytesIO):
    """A urlopen response that works as a context manager."""

    def __enter__(self) -> FakeResponse:
        """Enter the context.

        Returns:
            The response itself.
        """
        return self

    def __exit__(self, *_: object) -> None:
        """Leave the context."""


def test_the_rest_client_reads_every_page_and_the_bot_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client follows pages until a short one and quotes the bot login."""
    requested: list[str] = []
    first = [{"id": index, "state": "COMMENTED"} for index in range(workflow_review.PAGE_SIZE)]

    def urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        """Answer each path from fixed data.

        Args:
            request: The request.
            timeout: The timeout.

        Returns:
            The response.
        """
        assert timeout == 30
        url = request.full_url
        requested.append(url)
        if "reviews" in url:
            body: object = first if "page=1" in url else [{"id": 500, "state": "APPROVED"}]
        else:
            body = {"id": REVIEWER}
        return FakeResponse(json.dumps(body).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    client = RestClient("token")
    reviews = client.reviews(REPOSITORY, NUMBER)
    assert len(reviews) == workflow_review.PAGE_SIZE + 1
    assert client.bot_user_id("webbpulse-reviewer") == REVIEWER
    assert requested[-1].endswith("/users/webbpulse-reviewer%5Bbot%5D")


def test_the_rest_client_reports_an_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """An HTTP failure becomes an ApiError naming the status."""

    def urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        """Fail every request.

        Args:
            request: The request.
            timeout: The timeout.

        Raises:
            HTTPError: Always.
        """
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(ApiError, match="HTTP 403"):
        RestClient("token").app_id("webbpulse-reviewer")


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
    assert inputs["reviewer-app-id"]["default"] == workflow_review.REVIEWER_APP_ID
    run = workflow()["jobs"]["review"]["steps"][-1]["run"]
    assert '"$ENFORCE" = "true"' in run


def test_the_workflow_reads_with_least_privilege() -> None:
    """The workflow grants read scopes only, with a timeout and concurrency."""
    document = workflow()
    assert document["permissions"] == {"contents": "read"}
    job = document["jobs"]["review"]
    assert job["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert job["timeout-minutes"] <= 15
    assert document["concurrency"]["cancel-in-progress"] is True


def test_the_workflow_judges_pull_requests_and_reviews_into_staging() -> None:
    """The job runs on pull requests and reviews of pull requests into staging."""
    condition = workflow()["jobs"]["review"]["if"]
    assert "github.event_name == 'pull_request'" in condition
    assert "github.event_name == 'pull_request_review'" in condition
    assert "github.event.pull_request.base.ref == inputs.staging-branch" in condition


def test_the_readme_documents_the_check_and_how_to_enforce_it() -> None:
    """The README documents the workflow, its caller and the opt-in to enforce."""
    text = README.read_text(encoding="utf-8")
    assert "## `workflow-review.yml`" in text
    assert "pull_request_review:" in text
    assert "workflow-review.yml@v3\n    with:\n      enforce: true" in text
