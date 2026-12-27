"""Tests for the auto-release planner's guards against pulled and superseded commits."""

from __future__ import annotations

import importlib.util
import sys
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from types import ModuleType

TOOL = Path(__file__).resolve().parent.parent / "tools" / "auto-release"
REPO = "WebbPulse/Example"
OLD = "a" * 40
MIDDLE = "b" * 40
BETWEEN = "d" * 40
NEW = "c" * 40
NOW = datetime(2026, 12, 9, 20, 0, tzinfo=UTC)
CLOSED_PATH = f"repos/{REPO}/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=30"


def load_planner() -> ModuleType:
    """Import the planner script, whose directory name is not a package name.

    Returns:
        The auto_release module.
    """
    spec = importlib.util.spec_from_file_location("auto_release", TOOL / "auto_release.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["auto_release"] = module
    spec.loader.exec_module(module)
    return module


planner = load_planner()


class FakeGitHub:
    """Serves canned API bodies by exact path.

    A check-runs query or a commit's pull request list with no canned body serves an
    empty list, so tests only spell out the runs that exist.

    Attributes:
        bodies: Path mapped to the body served.
    """

    def __init__(self, bodies: dict[str, object]) -> None:
        """Keep the canned responses.

        Args:
            bodies: Path mapped to the body served.
        """
        self.bodies = bodies

    def get(self, path: str) -> object:
        """Serve one path.

        Args:
            path: The requested path.

        Returns:
            The canned body.

        Raises:
            ApiError: A 404 for a path with no canned body.
        """
        if path in self.bodies:
            return self.bodies[path]
        if "/check-runs?" in path:
            return {"check_runs": []}
        if path.endswith("/pulls"):
            return []
        message = f"GET {path} returned HTTP 404"
        raise planner.ApiError(message, status=404, rate_limited=False)


class NoApplies:
    """An apply lookup that reports every staging apply as fine."""

    def staging_apply_problem(self, repository: str, workspace: str, sha: str) -> str | None:
        """Report no problem.

        Args:
            repository: The repository.
            workspace: The staging workspace.
            sha: The commit.

        Returns:
            Always None.
        """
        del repository, workspace, sha


def checks_path(sha: str, name: str) -> str:
    """Build the check-runs query path for one check name on a commit.

    Args:
        sha: The commit.
        name: The check run name.

    Returns:
        The path.
    """
    encoded = urllib.parse.quote(name, safe="")
    return f"repos/{REPO}/commits/{sha}/check-runs?check_name={encoded}&filter=all&per_page=100"


def run_of(conclusion: str | None, completed: str | None = None) -> dict[str, object]:
    """Build one GitHub Actions check run.

    Args:
        conclusion: The conclusion, or None for a run in progress.
        completed: When it completed, or None.

    Returns:
        The check run mapping.
    """
    return {
        "id": 1,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "started_at": "2026-12-09T08:00:00Z",
        "completed_at": completed,
        "app": {"slug": "github-actions"},
    }


def checked(
    sha: str, e2e: str | None = "success", completed: str | None = None
) -> dict[str, object]:
    """Serve a green all-checks-passed run and one e2e run on a commit.

    Args:
        sha: The commit.
        e2e: The e2e conclusion, or None for a run in progress.
        completed: When the e2e run completed.

    Returns:
        Path mapped to body.
    """
    return {
        checks_path(sha, "all-checks-passed"): {"check_runs": [run_of("success")]},
        checks_path(sha, "e2e (staging)"): {"check_runs": [run_of(e2e, completed)]},
    }


def listed(sha: str, message: str) -> dict[str, object]:
    """Build one commit as the commits and compare APIs list it.

    Args:
        sha: The commit.
        message: Its whole message.

    Returns:
        The commit mapping.
    """
    return {"sha": sha, "commit": {"message": message}}


def closed_release(number: int, sha: str, day: str = "2026-12-09") -> dict[str, object]:
    """Build a release pull request into main that was closed without merging.

    Args:
        number: The pull request number.
        sha: The commit it pinned.
        day: The UTC date in its branch name.

    Returns:
        The pull request mapping.
    """
    return {
        "number": number,
        "merged_at": None,
        "head": {"ref": f"release/{day}-{sha[:7]}", "sha": sha, "repo": {"full_name": REPO}},
    }


def responses(
    unreleased: list[dict[str, object]], closed: list[dict[str, object]] | None = None
) -> dict[str, object]:
    """Build the compare, pull and commit listing bodies.

    Args:
        unreleased: The commits main lacks, oldest first.
        closed: The recently closed pull requests into main.

    Returns:
        Path mapped to body.
    """
    return {
        f"repos/{REPO}/compare/main...staging": {
            "ahead_by": len(unreleased),
            "commits": unreleased,
        },
        f"repos/{REPO}/pulls?state=open&base=main&per_page=100": [],
        CLOSED_PATH: closed or [],
        f"repos/{REPO}/commits?sha=staging&per_page=30": list(reversed(unreleased)),
    }


TARGET: dict[str, object] = {
    "repository": REPO,
    "team": "STUP",
    "tracking_issue": "STUP-960",
    "auto_merge": "off",
    "staging_workspace": None,
    "production_workspace": None,
    "plan_allowlist": (),
}


def decide(api: FakeGitHub, now: datetime = NOW, *, once_a_day: bool = True) -> Any:  # noqa: ANN401
    """Plan the example repository.

    Args:
        api: The fake API.
        now: The current time.
        once_a_day: Whether the nightly once-a-day rule applies.

    Returns:
        The decision.
    """
    return planner.plan_repository(
        api, TARGET, now, planner.Settings(30), NoApplies(), once_a_day=once_a_day
    )


def reasons_of(decision: Any, sha: str) -> str:  # noqa: ANN401
    """Join the reasons one left-behind commit was not promoted.

    Args:
        decision: The planner's decision.
        sha: The commit.

    Returns:
        The reasons, joined; empty when the commit was not left behind.
    """
    return "; ".join(
        reason
        for verdict in decision.left_behind
        if verdict.sha == sha
        for reason in verdict.reasons
    )


REVERT_MESSAGES = [
    pytest.param(f'Revert "STUP-2: Middle (#12)"\n\nThis reverts commit {MIDDLE}.', id="git"),
    pytest.param("STUP-5: Revert the middle change (#15)\n\nThis reverts #12 (bbbbbbbb).", id="pr"),
    pytest.param('Revert "STUP-2: Middle (#12)" (#15)', id="github-title"),
]


@pytest.mark.parametrize("message", REVERT_MESSAGES)
def test_a_candidate_carrying_a_reverted_commit_is_skipped(message: str) -> None:
    """Every commit from the reverted one up to its revert is left behind with the reason."""
    api = FakeGitHub(
        responses(
            [
                listed(OLD, "STUP-1: Old (#11)"),
                listed(MIDDLE, "STUP-2: Middle (#12)"),
                listed(BETWEEN, "STUP-3: Between (#13)"),
                listed(NEW, message),
            ]
        )
        | checked(OLD)
        | checked(MIDDLE)
        | checked(BETWEEN)
        | checked(NEW, "failure")
    )

    decision = decide(api)

    assert decision.outcome == "due"
    assert decision.sha == OLD
    assert "which newer `ccccccc` reverts" in reasons_of(decision, BETWEEN)
    assert "it carries `bbbbbbb`" in reasons_of(decision, MIDDLE)
    assert "reverts" not in reasons_of(decision, NEW)


def test_the_revert_commit_itself_stays_eligible() -> None:
    """A green revert is promoted, carrying both the change and its revert."""
    api = FakeGitHub(
        responses(
            [
                listed(MIDDLE, "STUP-2: Middle (#12)"),
                listed(NEW, f"STUP-4: Revert it (#14)\n\nThis reverts commit {MIDDLE}."),
            ]
        )
        | checked(MIDDLE)
        | checked(NEW)
    )

    decision = decide(api)

    assert decision.outcome == "due"
    assert decision.sha == NEW
    assert decision.left_behind == ()


def test_a_revert_of_a_commit_main_already_has_skips_nothing() -> None:
    """A reverted commit outside the unreleased range holds no candidate back."""
    api = FakeGitHub(
        responses(
            [
                listed(MIDDLE, "STUP-2: Middle (#12)"),
                listed(NEW, f"STUP-4: Revert old (#14)\n\nThis reverts commit {OLD}."),
            ]
        )
        | checked(MIDDLE)
        | checked(NEW, "failure")
    )

    decision = decide(api)

    assert decision.sha == MIDDLE


def test_a_release_closed_unmerged_today_is_not_cut_again_by_the_second_pass() -> None:
    """The second pass leaves the rejected commit behind and promotes an older good one."""
    api = FakeGitHub(
        responses(
            [listed(OLD, "STUP-1: Old (#11)"), listed(NEW, "STUP-3: New (#13)")],
            closed=[closed_release(70, NEW)],
        )
        | checked(OLD)
        | checked(NEW)
    )

    decision = decide(api)

    assert decision.outcome == "due"
    assert decision.sha == OLD
    assert "#70 was closed without merging" in reasons_of(decision, NEW)


@pytest.mark.parametrize("once_a_day", [True, False])
def test_a_release_closed_unmerged_on_an_earlier_night_stays_rejected(*, once_a_day: bool) -> None:
    """A later night, or a promote-on-green pass, never re-cuts a rejected commit."""
    api = FakeGitHub(
        responses(
            [listed(NEW, "STUP-3: New (#13)")], closed=[closed_release(70, NEW, "2026-12-08")]
        )
        | checked(NEW)
    )

    decision = decide(api, datetime(2026, 12, 10, 12, 0, tzinfo=UTC), once_a_day=once_a_day)

    assert decision.outcome == "no-green-commit"
    assert decision.sha is None
    assert "#70 was closed without merging" in reasons_of(decision, NEW)


def test_the_dry_run_summary_shows_the_skip_reason() -> None:
    """The job summary names why a reverted or rejected commit was skipped."""
    api = FakeGitHub(
        responses(
            [
                listed(OLD, "STUP-1: Old (#11)"),
                listed(MIDDLE, "STUP-2: Middle (#12)"),
                listed(NEW, f"STUP-4: Revert it (#14)\n\nThis reverts commit {MIDDLE}."),
            ],
            closed=[closed_release(71, NEW)],
        )
        | checked(OLD)
        | checked(MIDDLE)
        | checked(NEW)
    )

    text = planner.summary([decide(api)], "dry-run")

    assert "#71 was closed without merging" in text
    assert "which newer `ccccccc` reverts" in text
    assert "Would open (dry run)" in text
    assert "`aaaaaaa`" in text


def test_an_older_e2e_rerun_after_a_newer_terminal_result_is_superseded() -> None:
    """Re-running a superseded commit's e2e green does not make it the candidate."""
    api = FakeGitHub(
        responses(
            [
                listed(OLD, "STUP-1: Old (#11)"),
                listed(MIDDLE, "STUP-2: Middle (#12)"),
                listed(NEW, "STUP-3: New (#13)"),
            ]
        )
        | checked(OLD, completed="2026-12-09T09:00:00Z")
        | checked(MIDDLE, completed="2026-12-09T13:00:00Z")
        | checked(NEW, "failure", "2026-12-09T12:00:00Z")
    )

    decision = decide(api)

    assert decision.sha == OLD
    assert "newer `ccccccc`'s terminal result" in reasons_of(decision, MIDDLE)


def test_a_green_e2e_that_finished_before_the_newer_failure_still_counts() -> None:
    """The newest good commit past a red head is promoted when its run came first."""
    api = FakeGitHub(
        responses([listed(MIDDLE, "STUP-2: Middle (#12)"), listed(NEW, "STUP-3: New (#13)")])
        | checked(MIDDLE, completed="2026-12-09T11:00:00Z")
        | checked(NEW, "failure", "2026-12-09T12:00:00Z")
    )

    assert decide(api).sha == MIDDLE


@pytest.mark.parametrize(
    ("conclusion", "completed"),
    [
        pytest.param(None, None, id="running"),
        pytest.param("cancelled", "2026-12-09T12:00:00Z", id="cancelled"),
    ],
)
def test_a_newer_e2e_that_is_not_terminal_supersedes_nothing(
    conclusion: str | None, completed: str | None
) -> None:
    """Only a newer success or failure sets the horizon, not a running or cancelled run."""
    api = FakeGitHub(
        responses([listed(MIDDLE, "STUP-2: Middle (#12)"), listed(NEW, "STUP-3: New (#13)")])
        | checked(MIDDLE, completed="2026-12-09T13:00:00Z")
        | checked(NEW, conclusion, completed)
    )

    assert decide(api).sha == MIDDLE
