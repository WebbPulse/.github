"""PLAT-980: tools/main-review passes only staging-contained heads and approved hotfixes."""

from __future__ import annotations

import io
import sys
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "main-review"))

import main_review  # noqa: E402
from main_review import ApiError  # noqa: E402

if TYPE_CHECKING:
    from main_review import JsonValue

WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "main-review.yml"
README = WORKFLOWS / "README.md"
REPOSITORY = "WebbPulse/Example"
HEAD = "a" * 40
OLD_HEAD = "b" * 40
FORK_POINT = "c" * 40
PULL = 7
HEAD_ON_STAGING = f"repos/{REPOSITORY}/compare/{HEAD}...staging?per_page=1"
FORK_POINT_ON_MAIN = f"repos/{REPOSITORY}/compare/{FORK_POINT}...main?per_page=1"


def reviews_path(page: int = 1) -> str:
    """Name the API path of one page of the pull request's reviews.

    Args:
        page: The page number.

    Returns:
        The path the tool reads.
    """
    return f"repos/{REPOSITORY}/pulls/{PULL}/reviews?per_page=100&page={page}"


def comparison(status: str, merge_base: str = FORK_POINT) -> JsonValue:
    """Build a compare API answer.

    Args:
        status: The branch's position relative to the commit.
        merge_base: The merge base sha.

    Returns:
        The answer.
    """
    return {"status": status, "merge_base_commit": {"sha": merge_base}}


def review(
    state: str = "APPROVED",
    *,
    sha: str = HEAD,
    identity: int = 1,
    login: str = main_review.REVIEWER_LOGIN,
    user_id: int = main_review.REVIEWER_ID,
) -> JsonValue:
    """Build one review.

    Args:
        state: The review state.
        sha: The commit it was submitted on.
        identity: The review id.
        login: The reviewer's login.
        user_id: The reviewer's user id.

    Returns:
        The review.
    """
    return {
        "id": identity,
        "state": state,
        "commit_id": sha,
        "user": {"login": login, "id": user_id},
    }


class FakeGitHub:
    """Answers API paths from fixed data and fails on any other path."""

    def __init__(self, answers: dict[str, JsonValue]) -> None:
        """Keep the scripted answers.

        Args:
            answers: The body for each path.
        """
        self.answers = answers
        self.calls: list[str] = []

    def get(self, path: str) -> JsonValue:
        """Answer one path.

        Args:
            path: The API path.

        Returns:
            The scripted body.

        Raises:
            ApiError: When the path has no scripted answer.
        """
        self.calls.append(path)
        if path not in self.answers:
            message = f"GET {path} returned HTTP 502"
            raise ApiError(message)
        return self.answers[path]


def hotfix(*reviews: JsonValue, fork_point_status: str = "ahead") -> FakeGitHub:
    """Script a head that is not on staging.

    Args:
        *reviews: The pull request's reviews.
        fork_point_status: How main compares with the head's merge base with staging.

    Returns:
        The fake.
    """
    return FakeGitHub(
        {
            HEAD_ON_STAGING: comparison("diverged"),
            FORK_POINT_ON_MAIN: comparison(fork_point_status),
            reviews_path(): list(reviews),
        }
    )


def run(github: FakeGitHub, *extra: str, enforce: bool = True) -> int:
    """Run the tool against a fake.

    Args:
        github: The fake.
        *extra: Further arguments, which override the defaults.
        enforce: Pass --enforce.

    Returns:
        The exit code.
    """
    argv = [
        f"--repository={REPOSITORY}",
        f"--pull-number={PULL}",
        f"--head-sha={HEAD}",
        f"--head-repository={REPOSITORY}",
        "--base-ref=main",
        *(["--enforce"] if enforce else []),
        *extra,
    ]
    return main_review.main(argv, github)


@pytest.mark.parametrize("status", ["ahead", "identical"])
def test_a_head_contained_in_staging_passes_without_reading_reviews(
    status: str,
) -> None:
    """A staging or release snapshot head passes on containment alone."""
    github = FakeGitHub({HEAD_ON_STAGING: comparison(status, HEAD)})
    assert run(github) == 0
    assert github.calls == [HEAD_ON_STAGING]


def test_a_hotfix_approved_at_its_head_passes() -> None:
    """A branch cut from main with a Reviewer App approval at its head passes."""
    assert run(hotfix(review())) == 0


@pytest.mark.parametrize("status", ["behind", "diverged"])
def test_a_branch_cut_from_staging_fails_even_when_approved(
    status: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A head with staging-only commits is not a hotfix."""
    assert run(hotfix(review(), fork_point_status=status)) == 1
    assert "not a hotfix" in capsys.readouterr().out


@pytest.mark.parametrize("status", ["behind", "diverged"])
def test_a_head_staging_does_not_contain_needs_an_approval(
    status: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unreviewed head that staging lacks fails."""
    github = hotfix()
    github.answers[HEAD_ON_STAGING] = comparison(status)
    assert run(github) == 1
    assert "no review yet" in capsys.readouterr().out


@pytest.mark.parametrize(
    "candidate",
    [
        pytest.param(review(sha=OLD_HEAD), id="approval-at-a-stale-head"),
        pytest.param(review("COMMENTED"), id="comment"),
        pytest.param(review("DISMISSED"), id="dismissed"),
        pytest.param(review("CHANGES_REQUESTED"), id="changes-requested"),
        pytest.param(review(login="webbpulse-agent[bot]", user_id=1), id="another-app"),
        pytest.param(review(user_id=1), id="same-login-other-id"),
        pytest.param(review(login="someone"), id="same-id-other-login"),
    ],
)
def test_a_hotfix_without_an_approval_that_counts_fails(candidate: JsonValue) -> None:
    """Only the Reviewer App's approval of the exact head counts."""
    assert run(hotfix(candidate)) == 1


def test_the_newest_decision_at_the_head_wins() -> None:
    """A later change request overrides an approval, and a later comment does not."""
    approved = review(identity=1)
    assert run(hotfix(review("CHANGES_REQUESTED", identity=2), approved)) == 1
    assert run(hotfix(approved, review("COMMENTED", identity=2))) == 0


def test_a_newer_decision_on_another_commit_overrides_an_approval() -> None:
    """The newest decision must itself be the approval of the head."""
    later = review("CHANGES_REQUESTED", sha=OLD_HEAD, identity=2)
    assert run(hotfix(review(identity=1), later)) == 1


def test_an_approval_on_a_later_page_counts() -> None:
    """Reviews are read past the first full page."""
    github = hotfix(*[review("COMMENTED", identity=n + 1) for n in range(100)])
    github.answers[reviews_path(2)] = [review(identity=101)]
    assert run(github) == 0


@pytest.mark.parametrize("head_repository", ["", "someone/Example"])
def test_a_fork_is_never_a_hotfix(head_repository: str) -> None:
    """A fork or deleted head repository fails, even with an approval."""
    assert run(hotfix(review()), f"--head-repository={head_repository}") == 1


def test_a_pull_request_into_another_branch_never_passes() -> None:
    """A pass cannot be earned against another base and carried to main."""
    github = FakeGitHub({HEAD_ON_STAGING: comparison("ahead", HEAD)})
    assert run(github, "--base-ref=staging") == 1


@pytest.mark.parametrize(
    "missing", [HEAD_ON_STAGING, FORK_POINT_ON_MAIN, reviews_path()]
)
def test_an_unreadable_answer_is_never_a_pass(
    missing: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed read is unknown, and fails when enforced."""
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    github = hotfix(review())
    del github.answers[missing]
    assert run(github) == 1
    assert output.read_text(encoding="utf-8") == "verdict=unknown\n"


@pytest.mark.parametrize("body", [None, [], {}, {"status": "ahead"}])
def test_a_malformed_comparison_is_never_a_pass(body: JsonValue) -> None:
    """A comparison without a status and merge base is not trusted."""
    assert run(FakeGitHub({HEAD_ON_STAGING: body})) == 1


def test_report_only_warns_and_records_the_real_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without --enforce a failing verdict passes the job but is still reported."""
    output, summary = tmp_path / "output", tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert run(hotfix(), enforce=False) == 0
    assert "::warning title=Main review (report-only)::" in capsys.readouterr().out
    assert output.read_text(encoding="utf-8") == "verdict=fail\n"
    assert "Main review: fail" in summary.read_text(encoding="utf-8")


def test_a_missing_token_fails_only_when_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No token means no verdict."""
    monkeypatch.delenv("GH_TOKEN", raising=False)
    argv = [
        f"--repository={REPOSITORY}",
        "--pull-number=7",
        f"--head-sha={HEAD}",
        "--base-ref=main",
    ]
    assert main_review.main(argv) == 0
    assert main_review.main([*argv, "--enforce"]) == 1


def test_a_short_head_sha_is_refused() -> None:
    """The head must be a full commit sha."""
    with pytest.raises(SystemExit):
        run(FakeGitHub({}), "--head-sha=abc1234")


@pytest.mark.parametrize(("code", "attempts"), [(502, 3), (429, 3), (404, 1), (403, 1)])
def test_only_transient_errors_are_retried(
    code: int, attempts: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 5xx or 429 is tried three times, and any other error once."""
    calls: list[str] = []
    waits: list[float] = []

    def refuse(request: urllib.request.Request, timeout: float) -> object:
        """Refuse a request.

        Args:
            request: The request.
            timeout: The request timeout.

        Raises:
            urllib.error.HTTPError: Always.
        """
        assert timeout > 0
        calls.append(request.full_url)
        raise urllib.error.HTTPError(
            request.full_url, code, "refused", Message(), io.BytesIO()
        )

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(ApiError, match=str(code)):
        main_review.RestClient("token", sleep=waits.append).get("repos/x")
    assert len(calls) == attempts
    assert len(waits) == attempts - 1


def workflow() -> dict[object, object]:
    """Load the shared workflow.

    Returns:
        The parsed workflow.
    """
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def job() -> dict[str, object]:
    """Load the workflow's only job.

    Returns:
        The parsed job.
    """
    jobs = cast("dict[str, dict[str, object]]", workflow()["jobs"])
    assert list(jobs) == ["review"]
    return jobs["review"]


def steps() -> list[dict[str, object]]:
    """Load the job's steps.

    Returns:
        The parsed steps.
    """
    return cast("list[dict[str, object]]", job()["steps"])


def test_the_workflow_holds_only_read_scopes_and_no_secret() -> None:
    """The job can read contents and pull requests and nothing else."""
    assert workflow()["permissions"] == {}
    assert job()["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "secrets" not in WORKFLOW.read_text(encoding="utf-8")


def test_the_workflow_is_report_only_by_default() -> None:
    """Enforcement is the caller's opt-in."""
    triggers = cast(
        "dict[str, dict[str, dict[str, dict[str, object]]]]", workflow()[True]
    )
    assert triggers["workflow_call"]["inputs"]["enforce"]["default"] is False


def test_the_workflow_refuses_an_event_the_pull_request_controls() -> None:
    """The first step fails on anything but pull_request_target, and no job condition skips it."""
    assert "if" not in job()
    first = steps()[0]
    assert '"$EVENT_NAME" != "pull_request_target"' in str(first["run"])
    assert "exit 1" in str(first["run"])


def test_the_workflow_never_checks_out_the_pull_request() -> None:
    """The only checkout is this repository's tool, at the called commit."""
    checkouts = [step for step in steps() if "uses" in step]
    assert len(checkouts) == 1
    options = cast("dict[str, object]", checkouts[0]["with"])
    assert options["repository"] == "WebbPulse/.github"
    assert options["ref"] == "${{ steps.tooling-ref.outputs.ref }}"
    assert options["persist-credentials"] is False


def test_no_expression_reaches_a_script() -> None:
    """Pull request values reach the shell through the environment only."""
    assert not [step for step in steps() if "${{" in str(step.get("run", ""))]


def test_pull_request_values_reach_only_the_judge_step() -> None:
    """No checkout option and no other step reads the pull request, and no script runs git."""
    for step in steps():
        reads = "github.event.pull_request" in str(step) or "github.head_ref" in str(
            step
        )
        assert reads == (step.get("id") == "judge")
        assert "git " not in str(step.get("run", ""))
        assert "gh " not in str(step.get("run", ""))


def test_the_readme_documents_the_check_and_its_caller() -> None:
    """The README shows the caller and how to enforce."""
    text = README.read_text(encoding="utf-8")
    section = text.split("## `main-review.yml`", 1)[1].split("\n## ", 1)[0]
    assert "pull_request_target" in section
    assert "enforce: true" in section


def test_the_readme_names_the_policy_the_trigger_needs() -> None:
    """The README says a public caller needs an Actions policy scoped to the caller's path."""
    text = README.read_text(encoding="utf-8")
    section = text.split("## `main-review.yml`", 1)[1].split("\n## ", 1)[0]
    assert "startup_failure" in section
    assert "Actions policy" in section
    assert "`.github/workflows/main-review.yml`" in section
