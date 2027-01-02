"""Behaviour of auto-release.yml and the planner and merger behind it, tools/auto-release."""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import subprocess
import sys
import urllib.parse
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "auto-release.yml"
README = ROOT / ".github" / "workflows" / "README.md"
TOOL = ROOT / "tools" / "auto-release"
REPO = "WebbPulse/Example"
OTHER = "WebbPulse/Other"
NEW = "c" * 40
MIDDLE = "b" * 40
OLD = "a" * 40
RELEASED = "9" * 40
PR_HEAD = "e" * 40
STAGING_HEAD = "f" * 40
MERGE_SHA = "1" * 40
MAIN_BEFORE = "2" * 40
STAGING_WORKSPACE = "Example-staging"
PRODUCTION_WORKSPACE = "Example"
NOW = datetime(2026, 12, 9, 20, 0, tzinfo=UTC)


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


def compare_page(body: object, page: int) -> object:
    """Serve one page of a canned compare, counting its commits as the total.

    Args:
        body: The canned compare body.
        page: The page asked for.

    Returns:
        The body for page one, and the body with no commits for later pages.
    """
    if not isinstance(body, dict):
        return body
    commits = body.get("commits", [])
    total = len(commits) if isinstance(commits, list) else 0
    served = {"total_commits": total} | body
    return served if page == 1 else served | {"commits": []}


class FakeGitHub:
    """Serves canned API bodies by exact path and records each request.

    A check-runs query, a commit's workflow runs or its pull request list with no canned
    body serves an empty list, so tests only spell out the runs that exist.

    Attributes:
        bodies: Path mapped to the body served.
        failures: Path mapped to the ApiError raised instead.
        calls: Each requested path in order.
        writes: Each write as (method, path, body), in order.
    """

    def __init__(
        self,
        bodies: dict[str, object],
        failures: dict[str, Exception] | None = None,
    ) -> None:
        """Keep the canned responses.

        Args:
            bodies: Path mapped to the body served.
            failures: Path mapped to the error raised instead.
        """
        self.bodies = bodies
        self.failures = failures or {}
        self.calls: list[str] = []
        self.writes: list[tuple[str, str, dict[str, object]]] = []

    def get(self, path: str) -> object:
        """Serve one path.

        Args:
            path: The requested path.

        Returns:
            The canned body.

        Raises:
            Exception: The canned failure for the path, or a 404 for an unknown one.
        """
        self.calls.append(path)
        if path in self.failures:
            raise self.failures[path]
        if path in self.bodies:
            return self.bodies[path]
        if "/check-runs?" in path:
            return {"check_runs": []}
        if "/actions/runs?head_sha=" in path:
            return {"workflow_runs": []}
        if re.search(r"/commits/[0-9a-f]{40}/pulls(\?per_page=100&page=\d+)?$", path):
            return []
        paged = re.fullmatch(r"(.+)[?&]per_page=100&page=(\d+)", path)
        if paged and "/compare/" in paged[1] and paged[1] in self.bodies:
            return compare_page(self.bodies[paged[1]], int(paged[2]))
        if paged and re.search(r"/commits/[0-9a-f]{40}$|/reviews$", paged[1]):
            return {"files": []} if "/commits/" in paged[1] else []
        message = f"GET {path} returned HTTP 404"
        raise planner.ApiError(message, status=404, rate_limited=False)

    def post(self, path: str, body: dict[str, object]) -> object:
        """Record a create.

        Args:
            path: The requested path.
            body: The JSON body.

        Returns:
            An empty object.
        """
        self.writes.append(("POST", path, body))
        return {}

    def patch(self, path: str, body: dict[str, object]) -> object:
        """Record an update.

        Args:
            path: The requested path.
            body: The JSON body.

        Returns:
            An empty object.
        """
        self.writes.append(("PATCH", path, body))
        return {}


class FakeMerger:
    """Records merges and marks the pull request merged in the fake API.

    Attributes:
        api: The fake API to update.
        merges: Each merge as (repository, number, head sha).
        parents: The parents the merge commit gets.
    """

    def __init__(self, api: FakeGitHub, parents: list[str] | None = None) -> None:
        """Keep the API to update.

        Args:
            api: The fake API.
            parents: The merge commit's parents; default main's old head and the release.
        """
        self.api = api
        self.merges: list[tuple[str, int, str]] = []
        self.parents = parents if parents is not None else [MAIN_BEFORE, NEW]

    def merge(self, repository: str, number: int, head_sha: str) -> None:
        """Record the merge and serve the pull request as merged.

        Args:
            repository: The repository.
            number: The pull request number.
            head_sha: The judged head.
        """
        self.merges.append((repository, number, head_sha))
        path = f"repos/{repository}/pulls/{number}"
        current = self.api.bodies[path]
        assert isinstance(current, dict)
        self.api.bodies[path] = current | {"merged": True, "merge_commit_sha": MERGE_SHA}
        self.api.bodies[f"repos/{repository}/commits/{MERGE_SHA}"] = {
            "sha": MERGE_SHA,
            "parents": [{"sha": sha} for sha in self.parents],
        }


def checks_path(sha: str, name: str, repo: str = REPO) -> str:
    """Build the check-runs query path for one check name on a commit.

    Args:
        sha: The commit.
        name: The check run name.
        repo: The repository.

    Returns:
        The path.
    """
    encoded = urllib.parse.quote(name, safe="")
    return f"repos/{repo}/commits/{sha}/check-runs?check_name={encoded}&filter=all&per_page=100"


def run_of(
    conclusion: str | None,
    *,
    started: str = "2026-12-09T10:00:00Z",
    run_id: int = 1,
    app: str = "github-actions",
    summary: str = "",
    text: str = "",
    title: str = "",
) -> dict[str, object]:
    """Build one check run.

    Args:
        conclusion: The conclusion, or None for a run in progress.
        started: When it started.
        run_id: The run id, the tie breaker.
        app: The publishing app's slug.
        summary: The output summary.
        text: The output text.
        title: The output title.

    Returns:
        The check run mapping.
    """
    return {
        "id": run_id,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "started_at": started,
        "app": {"slug": app},
        "output": {"title": title, "summary": summary, "text": text},
    }


def runs(sha: str, name: str, *found: dict[str, object], repo: str = REPO) -> dict[str, object]:
    """Serve check runs of one name on one commit.

    Args:
        sha: The commit.
        name: The check run name.
        *found: The runs.
        repo: The repository.

    Returns:
        Path mapped to body.
    """
    return {checks_path(sha, name, repo): {"check_runs": list(found)}}


def green(sha: str, repo: str = REPO) -> dict[str, object]:
    """Serve every run a known good staging commit carries.

    Args:
        sha: The commit.
        repo: The repository.

    Returns:
        Path mapped to body.
    """
    return (
        runs(sha, "all-checks-passed", run_of("success"), repo=repo)
        | runs(sha, "e2e (staging)", run_of("success"), repo=repo)
        | runs(sha, "webbpulse-terraform", run_of("success", app="webbpulse-terraform"), repo=repo)
    )


def listed(sha: str, subject: str) -> dict[str, object]:
    """Build one commit as the commits and compare APIs list it.

    Args:
        sha: The commit.
        subject: Its message.

    Returns:
        The commit mapping.
    """
    return {"sha": sha, "commit": {"message": subject}, "parents": [{"sha": "0" * 40}]}


DEFAULT_COMMITS = [
    listed(OLD, "STUP-1: Oldest change (#11)\n\nBody"),
    listed(MIDDLE, "STUP-2: Middle change (#12)"),
    listed(NEW, "STUP-3: Newest change (#13)"),
]


def pull(number: int, ref: str, head: str = NEW, repo: str = REPO) -> dict[str, object]:
    """Build one open pull request into main.

    Args:
        number: The pull request number.
        ref: The head branch.
        head: The head commit.
        repo: The head repository.

    Returns:
        The pull request mapping.
    """
    return {"number": number, "head": {"ref": ref, "sha": head, "repo": {"full_name": repo}}}


def responses(
    repo: str = REPO,
    *,
    unreleased: list[dict[str, object]] | None = None,
    ahead: int | None = None,
    pulls: list[dict[str, object]] | None = None,
    staging: list[dict[str, object]] | None = None,
    closed: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Build the compare, pull and commit listing bodies for one repository.

    Args:
        repo: The repository.
        unreleased: The commits main lacks, oldest first; default OLD, MIDDLE, NEW.
        ahead: The compare ahead_by; default the number of unreleased commits.
        pulls: The open pull requests into main.
        staging: The staging commits newest first; default the unreleased ones newest first.
        closed: The recently closed pull requests into main.

    Returns:
        Path mapped to body.
    """
    if unreleased is None:
        unreleased = DEFAULT_COMMITS
    if staging is None:
        staging = list(reversed(unreleased))
    return {
        f"repos/{repo}/compare/main...staging": {
            "ahead_by": len(unreleased) if ahead is None else ahead,
            "commits": unreleased,
        },
        f"repos/{repo}/pulls?state=open&base=main&per_page=100": pulls or [],
        f"repos/{repo}/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=30": (
            closed or []
        ),
        f"repos/{repo}/commits?sha=staging&per_page=30": staging,
    }


def target(
    repo: str = REPO,
    issue: str = "STUP-960",
    *,
    auto_merge: bool | str = False,
    staging_workspace: str | None = STAGING_WORKSPACE,
    production_workspace: str | None = PRODUCTION_WORKSPACE,
    plan_allowlist: list[str] | None = None,
) -> dict[str, object]:
    """Build one configured repository.

    Args:
        repo: The repository.
        issue: Its tracking issue.
        auto_merge: true, false or "dry-run", as repos.json spells it.
        staging_workspace: The plane workspace a good commit's apply runs in.
        production_workspace: The plane workspace whose plan gates the merge.
        plan_allowlist: Address patterns the production plan may destroy or replace.

    Returns:
        The target mapping.
    """
    return {
        "repository": repo,
        "team": issue.split("-", maxsplit=1)[0],
        "tracking_issue": issue,
        "auto_merge": auto_merge,
        "staging_workspace": staging_workspace,
        "production_workspace": production_workspace,
        "plan_allowlist": tuple(plan_allowlist or ()),
    }


SETTINGS = planner.Settings(30)


def decide(api: FakeGitHub, entry: dict[str, object] | None = None) -> Any:  # noqa: ANN401
    """Plan one repository at NOW with the default settings.

    Args:
        api: The fake API.
        entry: The target; default target().

    Returns:
        The decision.
    """
    return planner.plan_repository(api, entry or target(), NOW, SETTINGS)


def test_a_repository_with_nothing_unreleased_is_up_to_date() -> None:
    """Main already has staging, so one compare call settles it."""
    api = FakeGitHub(responses(unreleased=[], ahead=0))

    decision = decide(api)

    assert decision.outcome == "up-to-date"
    assert api.calls == [f"repos/{REPO}/compare/main...staging"]


def test_a_green_head_is_promoted_with_nothing_left_behind() -> None:
    """When the staging head is known good it is the release, and the notes say so."""
    api = FakeGitHub(responses() | green(NEW))

    decision = decide(api)

    assert decision.outcome == "due"
    assert decision.sha == NEW
    assert decision.title == "STUP-960: Release 2026-12-09"
    assert decision.supersede is False
    assert decision.left_behind == ()
    assert "Nothing: this is the `staging` head." in decision.notes
    assert f"Promotes `{NEW}`" in decision.notes


def test_the_newest_good_commit_past_a_red_head_is_promoted() -> None:
    """A red head is left behind with its reason and the next good commit is promoted."""
    api = FakeGitHub(
        responses() | green(NEW) | runs(NEW, "e2e (staging)", run_of("failure")) | green(MIDDLE)
    )

    decision = decide(api)

    assert decision.outcome == "due"
    assert decision.sha == MIDDLE
    assert [verdict.sha for verdict in decision.left_behind] == [NEW]
    assert decision.left_behind[0].reasons == ("`e2e (staging)` is failure",)
    assert "## Left behind (1)" in decision.notes
    assert "- `ccccccc` STUP-3: Newest change (#13): `e2e (staging)` is failure." in decision.notes
    assert not any(OLD in call for call in api.calls)


def test_the_notes_list_the_included_pull_requests_and_tickets() -> None:
    """Everything from the promoted commit down is included; newer commits are not."""
    api = FakeGitHub(responses() | green(MIDDLE))

    decision = decide(api)

    assert "## Included pull requests (2)" in decision.notes
    assert "- #12 STUP-2: Middle change" in decision.notes
    assert "- #11 STUP-1: Oldest change" in decision.notes
    assert "#13 STUP-3" not in decision.notes.split("## Left behind")[0]
    assert "STUP-2, STUP-1" in decision.notes


def test_nothing_happens_when_no_unreleased_commit_is_good() -> None:
    """No good commit means no pull request, no matrix entry, and every commit's reasons."""
    api = FakeGitHub(responses())

    decision = decide(api)

    assert decision.outcome == "no-green-commit"
    assert decision.sha is None
    assert planner.matrix([decision]) == []
    assert [verdict.sha for verdict in decision.left_behind] == [NEW, MIDDLE, OLD]
    assert "`all-checks-passed` is missing" in decision.left_behind[0].reasons


def test_a_failed_staging_apply_leaves_the_commit_behind() -> None:
    """Green checks are not enough when the staging workspace's apply failed on the commit."""
    api = FakeGitHub(
        responses()
        | green(NEW)
        | runs(
            NEW,
            f"webbpulse-terraform/{STAGING_WORKSPACE}",
            run_of("failure", app="webbpulse-terraform"),
        )
        | green(MIDDLE)
    )

    decision = decide(api)

    assert decision.sha == MIDDLE
    assert decision.left_behind[0].reasons == (f"the `{STAGING_WORKSPACE}` apply is failure",)


@pytest.mark.parametrize("state", ["action_required", None])
def test_an_apply_held_or_still_running_is_not_good(state: str | None) -> None:
    """An apply waiting for confirmation or still running does not vouch for the commit."""
    api = FakeGitHub(
        responses()
        | green(NEW)
        | runs(
            NEW,
            f"webbpulse-terraform/{STAGING_WORKSPACE}",
            run_of(state, app="webbpulse-terraform"),
        )
    )

    decision = decide(api)

    assert decision.left_behind[0].sha == NEW
    assert "apply is" in decision.left_behind[0].reasons[0]


def test_a_commit_the_plane_has_not_reported_on_is_not_good() -> None:
    """With no aggregate plane check the apply cannot be known, so the commit waits."""
    api = FakeGitHub(
        responses()
        | runs(NEW, "all-checks-passed", run_of("success"))
        | runs(NEW, "e2e (staging)", run_of("success"))
    )

    decision = decide(api)

    assert "the plane has not reported on it yet" in decision.left_behind[0].reasons[0]


def test_a_successful_apply_counts_and_a_missing_workspace_run_means_no_apply_was_needed() -> None:
    """A workspace that applied cleanly, or did not run for the commit, does not block it."""
    applied = runs(
        NEW,
        f"webbpulse-terraform/{STAGING_WORKSPACE}",
        run_of(
            "success", app="webbpulse-terraform", summary="Apply: 0 added, 1 changed, 0 destroyed."
        ),
    )
    assert decide(FakeGitHub(responses() | green(NEW) | applied)).sha == NEW
    assert decide(FakeGitHub(responses() | green(NEW))).sha == NEW


def test_a_runs_from_another_app_do_not_count_for_the_apply() -> None:
    """Only the plane's own check runs speak for the apply."""
    api = FakeGitHub(
        responses()
        | runs(NEW, "all-checks-passed", run_of("success"))
        | runs(NEW, "e2e (staging)", run_of("success"))
        | runs(NEW, "webbpulse-terraform", run_of("success", app="impostor"))
    )

    assert decide(api).outcome == "no-green-commit"


def test_a_product_with_no_staging_workspace_skips_the_apply_check() -> None:
    """With no workspace configured, the two checks decide alone and the plane is not asked."""
    api = FakeGitHub(
        responses()
        | runs(NEW, "all-checks-passed", run_of("success"))
        | runs(NEW, "e2e (staging)", run_of("success"))
    )

    decision = decide(api, target(staging_workspace=None))

    assert decision.sha == NEW
    assert not any("webbpulse-terraform" in call for call in api.calls)


def test_all_checks_passed_on_the_merged_pull_request_vouches_for_a_squash_commit() -> None:
    """A squash commit has no CI run of its own, so its staging pull request's head counts."""
    merged = {
        f"repos/{REPO}/commits/{NEW}/pulls": [
            {"base": {"ref": "staging"}, "merge_commit_sha": NEW, "head": {"sha": PR_HEAD}}
        ]
    }
    base = (
        responses()
        | merged
        | runs(NEW, "e2e (staging)", run_of("success"))
        | runs(NEW, "webbpulse-terraform", run_of("success", app="webbpulse-terraform"))
    )

    passed = decide(FakeGitHub(base | runs(PR_HEAD, "all-checks-passed", run_of("success"))))
    failed = decide(FakeGitHub(base | runs(PR_HEAD, "all-checks-passed", run_of("failure"))))

    assert passed.sha == NEW
    assert failed.left_behind[0].reasons == ("`all-checks-passed` is failure",)


CI_PATH = ".github/workflows/ci.yml"


def ci_runs_path(sha: str) -> str:
    """Build the query path for a staging commit's own push runs.

    Args:
        sha: The commit.

    Returns:
        The path.
    """
    return f"repos/{REPO}/actions/runs?head_sha={sha}&branch=staging&event=push&per_page=100"


def ci_run(
    status: str,
    conclusion: str | None = None,
    *,
    run_id: int = 1,
    attempt: int = 1,
    path: str = CI_PATH,
    created: str = "2026-12-09T10:00:00Z",
) -> dict[str, object]:
    """Build one workflow run as the Actions API lists it.

    Args:
        status: The run status.
        conclusion: The conclusion, or None while it is unfinished.
        run_id: The run id.
        attempt: The latest attempt.
        path: The workflow file.
        created: When the run was created.

    Returns:
        The workflow run mapping.
    """
    return {
        "id": run_id,
        "run_attempt": attempt,
        "path": path,
        "status": status,
        "conclusion": conclusion,
        "created_at": created,
    }


def merged_with_green_ci(*ci: dict[str, object]) -> dict[str, object]:
    """Serve a staging head that is good but for its own CI, merged from a green pull request.

    Args:
        *ci: The workflow runs of the head's own pushes.

    Returns:
        Path mapped to body.
    """
    return (
        responses()
        | runs(NEW, "e2e (staging)", run_of("success"))
        | runs(NEW, "webbpulse-terraform", run_of("success", app="webbpulse-terraform"))
        | runs(PR_HEAD, "all-checks-passed", run_of("success"))
        | {
            f"repos/{REPO}/commits/{NEW}/pulls": [
                {"base": {"ref": "staging"}, "merge_commit_sha": NEW, "head": {"sha": PR_HEAD}}
            ],
            ci_runs_path(NEW): {"workflow_runs": list(ci)},
        }
    )


@pytest.mark.parametrize("status", ["queued", "in_progress", "pending", "requested", "waiting"])
def test_an_unfinished_staging_ci_run_is_pending_despite_a_green_pull_request(status: str) -> None:
    """A commit whose own CI has not finished waits for it and is not judged on its pull request."""
    api = FakeGitHub(merged_with_green_ci(ci_run(status)) | green(MIDDLE))

    decision = decide(api)

    assert decision.sha == MIDDLE
    assert decision.left_behind[0].reasons == ("`all-checks-passed` is pending",)


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure", "action_required"])
def test_a_failed_staging_ci_run_holds_the_commit_despite_a_green_pull_request(
    conclusion: str,
) -> None:
    """A run that failed without reporting the check is a failure, not a missing check."""
    api = FakeGitHub(merged_with_green_ci(ci_run("completed", conclusion)) | green(MIDDLE))

    decision = decide(api)

    assert decision.sha == MIDDLE
    assert decision.left_behind[0].reasons == (f"`all-checks-passed` is {conclusion}",)


@pytest.mark.parametrize(
    "ci",
    [
        [],
        [ci_run("completed", "cancelled")],
        [ci_run("in_progress", path=".github/workflows/deploy-backend.yml")],
        [ci_run("completed", "failure", path=".github/workflows/e2e.yml")],
    ],
    ids=["no-run", "cancelled", "deploy-running", "suite-failed"],
)
def test_the_pull_request_vouches_when_no_staging_ci_run_judged_the_commit(
    ci: list[dict[str, object]],
) -> None:
    """With no CI run, a cancelled one or only other workflows, the merged pull request counts."""
    assert decide(FakeGitHub(merged_with_green_ci(*ci))).sha == NEW


def test_a_rerun_of_staging_ci_that_passed_replaces_its_failed_attempt() -> None:
    """The latest attempt decides when an earlier attempt of the same run failed."""
    api = FakeGitHub(
        merged_with_green_ci(ci_run("completed", "success", attempt=2))
        | runs(
            NEW,
            "all-checks-passed",
            run_of("failure", started="2026-12-09T10:10:00Z", run_id=1),
            run_of("success", started="2026-12-09T10:40:00Z", run_id=2),
        )
    )

    assert decide(api).sha == NEW


def test_a_rerun_of_staging_ci_that_passed_without_a_check_leaves_it_to_the_pull_request() -> None:
    """A run listed as passed on its latest attempt does not hold the commit."""
    api = FakeGitHub(merged_with_green_ci(ci_run("completed", "success", attempt=2)))

    assert decide(api).sha == NEW


def test_the_newest_staging_ci_run_decides() -> None:
    """A later run of the same commit replaces an earlier one, whatever order they are listed in."""
    earlier = ci_run("completed", "failure", run_id=1, created="2026-12-09T10:00:00Z")
    later = ci_run("queued", run_id=2, created="2026-12-09T11:00:00Z")

    for listing in ([earlier, later], [later, earlier]):
        decision = decide(FakeGitHub(merged_with_green_ci(*listing) | green(MIDDLE)))
        assert decision.left_behind[0].reasons == ("`all-checks-passed` is pending",)


def test_a_commit_with_its_own_check_does_not_read_its_workflow_runs() -> None:
    """The check on the commit itself wins, so the Actions API is not asked."""
    api = FakeGitHub(responses() | green(NEW))

    assert decide(api).sha == NEW
    assert ci_runs_path(NEW) not in api.calls


@pytest.mark.parametrize(
    ("run", "passed", "waiting"),
    [
        (ci_run("queued"), False, True),
        (ci_run("completed", "failure"), False, False),
        (ci_run("completed", "cancelled"), True, False),
    ],
    ids=["queued", "failed", "cancelled"],
)
def test_the_merge_gate_reads_the_heads_own_staging_ci(
    run: dict[str, object], passed: bool, waiting: bool
) -> None:
    """An open release waits for its head's queued CI and is held by a failed one."""
    gate = planner.checks_gate(FakeGitHub(merged_with_green_ci(run)), target(), NEW)

    assert (gate.passed, gate.waiting) == (passed, waiting)


def test_the_newest_check_run_decides_not_any_green_one() -> None:
    """A rerun that failed after an earlier success leaves the commit behind."""
    api = FakeGitHub(
        responses()
        | green(NEW)
        | runs(
            NEW,
            "e2e (staging)",
            run_of("success", started="2026-12-09T09:00:00Z", run_id=1),
            run_of("failure", started="2026-12-09T11:00:00Z", run_id=2),
        )
        | green(MIDDLE)
    )

    assert decide(api).sha == MIDDLE


def test_an_open_release_already_at_the_chosen_commit_is_left_alone() -> None:
    """Nothing changes when the open release pins the last known good commit."""
    api = FakeGitHub(responses(pulls=[pull(7, "release/2026-12-08-ccccccc", NEW)]) | green(NEW))

    decision = decide(api)

    assert decision.outcome == "release-open"
    assert planner.matrix([decision]) == []


def test_an_open_release_of_an_older_commit_is_superseded() -> None:
    """A newer good commit replaces an open release pinned to an older one."""
    api = FakeGitHub(responses(pulls=[pull(7, "release/2026-12-08-aaaaaaa", OLD)]) | green(NEW))

    decision = decide(api)

    assert decision.outcome == "due"
    assert decision.supersede is True
    assert planner.matrix([decision])[0]["supersede"] is True


@pytest.mark.parametrize(
    ("age", "statuses", "outcome"),
    [
        (timedelta(minutes=5), [], "release-open"),
        (timedelta(minutes=9, seconds=59), ["completed"], "release-open"),
        (timedelta(minutes=10), ["completed"], "due"),
        (timedelta(minutes=60), ["completed", "in_progress"], "release-open"),
        (timedelta(minutes=60), ["queued"], "release-open"),
        (timedelta(minutes=60), ["completed"], "due"),
        (timedelta(hours=1, minutes=59), ["in_progress"], "release-open"),
        (timedelta(hours=2), ["in_progress"], "due"),
    ],
)
def test_a_release_still_being_checked_is_not_superseded(
    age: timedelta, statuses: list[str], outcome: str
) -> None:
    """A newer good commit waits for a release whose checks are running, up to two hours."""
    opened = pull(7, "release/2026-12-08-aaaaaaa", OLD) | {"created_at": (NOW - age).isoformat()}
    found = {"check_runs": [{"status": status} for status in statuses]}
    api = FakeGitHub(
        responses(pulls=[opened])
        | green(NEW)
        | {f"repos/{REPO}/commits/{OLD}/check-runs?per_page=100&page=1": found}
    )

    decision = decide(api)

    assert decision.outcome == outcome
    assert decision.supersede is (outcome == "due")


def test_an_unfinished_check_on_a_later_page_protects_the_release() -> None:
    """Every page of check runs is read before a release counts as finished."""
    opened = pull(7, "release/2026-12-08-aaaaaaa", OLD) | {
        "created_at": (NOW - timedelta(minutes=60)).isoformat()
    }
    path = f"repos/{REPO}/commits/{OLD}/check-runs?per_page=100&page="
    api = FakeGitHub(
        responses(pulls=[opened])
        | green(NEW)
        | {
            f"{path}1": {"check_runs": [{"status": "completed"}] * 100},
            f"{path}2": {"check_runs": [{"status": "queued"}]},
        }
    )

    decision = decide(api)

    assert decision.outcome == "release-open"
    assert "#7 at aaaaaaa is still being checked" in decision.detail


def test_an_open_release_newer_than_the_last_good_commit_is_not_rolled_back() -> None:
    """A release someone pinned to a newer commit is never replaced by an older one."""
    api = FakeGitHub(responses(pulls=[pull(7, "release/2026-12-09-ccccccc", NEW)]) | green(MIDDLE))

    assert decide(api).outcome == "release-open"


def test_an_open_staging_pull_request_into_main_is_left_alone() -> None:
    """A hand-opened staging to main pull request is a release in flight."""
    api = FakeGitHub(responses(pulls=[pull(7, "staging")]) | green(NEW))

    assert decide(api).outcome == "release-open"


def test_a_release_branch_from_a_fork_does_not_count_as_open() -> None:
    """Only release branches in the repository itself count."""
    api = FakeGitHub(
        responses(pulls=[pull(7, "release/x", OLD, repo="someone/Example")]) | green(NEW)
    )

    assert decide(api).supersede is False
    assert decide(api).outcome == "due"


def test_the_search_stops_at_the_first_commit_main_already_has() -> None:
    """A staging commit main already has is never promoted."""
    staging = [listed(NEW, "STUP-3: New (#13)"), listed(RELEASED, "STUP-0: Released (#9)")]
    api = FakeGitHub(responses(unreleased=[DEFAULT_COMMITS[2]], staging=staging) | green(RELEASED))

    decision = decide(api)

    assert decision.outcome == "no-green-commit"
    assert not any(RELEASED in call for call in api.calls)


def test_an_incomplete_compare_keeps_searching_past_listed_commits() -> None:
    """When compare lists fewer commits than ahead_by, older staging commits still count."""
    staging = [*reversed(DEFAULT_COMMITS), listed(RELEASED, "STUP-0: Older (#9)")]
    api = FakeGitHub(
        responses(unreleased=DEFAULT_COMMITS, ahead=250, staging=staging) | green(RELEASED)
    )

    assert decide(api).sha == RELEASED


def test_a_release_opened_today_is_not_superseded_by_a_second_run() -> None:
    """The second nightly run leaves today's open release alone even if it pins an older commit."""
    today = pull(60, "release/2026-12-09-aaaaaaa", OLD)
    api = FakeGitHub(responses(pulls=[today]) | green(NEW))

    decision = decide(api)

    assert decision.outcome == "release-open"
    assert "#60 was already cut today" in decision.detail
    assert decision.supersede is False


def test_a_release_merged_today_is_not_cut_again() -> None:
    """Once today's release merged, newer good commits wait for tomorrow's run."""
    merged = pull(61, "release/2026-12-09-bbbbbbb", MIDDLE) | {"merged_at": "2026-12-09T11:00:00Z"}
    api = FakeGitHub(responses(closed=[merged]) | green(NEW))

    decision = decide(api)

    assert decision.outcome == "release-open"
    assert "#61 was already cut today" in decision.detail


def test_an_older_or_unmerged_release_does_not_block_today() -> None:
    """A release from yesterday, or one closed unmerged today, leaves today's run free."""
    yesterday = pull(58, "release/2026-12-08-aaaaaaa", OLD) | {"merged_at": "2026-12-08T11:00:00Z"}
    abandoned = pull(59, "release/2026-12-09-aaaaaaa", OLD) | {"merged_at": None}
    api = FakeGitHub(responses(closed=[yesterday, abandoned]) | green(NEW))

    assert decide(api).outcome == "due"


def test_a_rate_limit_stops_every_later_query() -> None:
    """Once GitHub refuses for the budget, the remaining repositories are not queried."""
    limited = planner.ApiError("GET x returned HTTP 403", status=403, rate_limited=True)
    bodies = responses(REPO) | responses(OTHER)
    api = FakeGitHub(bodies, {f"repos/{REPO}/compare/main...staging": limited})

    decisions = planner.plan(api, [target(REPO), target(OTHER, "CAR-1")], NOW, SETTINGS)

    assert [decision.outcome for decision in decisions] == ["rate-limited", "rate-limited"]
    assert not any(OTHER in call for call in api.calls)


def test_an_error_in_one_repository_does_not_stop_the_others() -> None:
    """A failed request marks its repository and the plan moves on."""
    broken = planner.ApiError("GET x returned HTTP 500", status=500, rate_limited=False)
    bodies = responses(REPO) | responses(OTHER) | green(NEW, OTHER)
    api = FakeGitHub(bodies, {f"repos/{REPO}/compare/main...staging": broken})

    decisions = planner.plan(api, [target(REPO), target(OTHER, "CAR-1")], NOW, SETTINGS)

    assert [decision.outcome for decision in decisions] == ["error", "due"]
    entry = planner.matrix(decisions)[0]
    assert (entry["repository"], entry["sha"], entry["title"]) == (
        OTHER,
        NEW,
        "CAR-1: Release 2026-12-09",
    )


@pytest.mark.parametrize(
    ("event", "dry_run", "has_client_id", "expected"),
    [
        ("workflow_dispatch", "true", True, "dry-run"),
        ("workflow_dispatch", "true", False, "dry-run"),
        ("workflow_dispatch", "false", True, "live"),
        ("schedule", "", True, "live"),
        ("schedule", "", False, "dry-run"),
    ],
)
def test_the_mode_is_a_dry_run_until_the_release_app_is_configured(
    event: str, dry_run: str, *, has_client_id: bool, expected: str
) -> None:
    """A dispatch lists by default; a schedule acts only once the App's client id is set."""
    assert planner.resolve_mode(event, dry_run, has_client_id=has_client_id) == expected


def test_a_live_dispatch_without_the_release_app_fails() -> None:
    """Asking for live mode with no App configured fails instead of silently listing."""
    with pytest.raises(planner.ConfigError, match="RELEASE_APP_CLIENT_ID"):
        planner.resolve_mode("workflow_dispatch", "false", has_client_id=False)


def write_config(tmp_path: Path, entries: list[object]) -> Path:
    """Write a config file.

    Args:
        tmp_path: A scratch directory.
        entries: The repositories list.

    Returns:
        The config path.
    """
    path = tmp_path / "repos.json"
    path.write_text(json.dumps({"repositories": entries}), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([], "non-empty"),
        ([target(issue="CAR-1") | {"team": "STUP"}], "must be a STUP-N key"),
        ([target(issue="STUP-0")], "must be a STUP-N key"),
        ([target(repo="Example")], "owner/name"),
        ([target(), target()], "twice"),
        ([{"repository": REPO, "team": "STUP"}], "needs a team and a tracking_issue"),
        ([target() | {"auto_merge": "yes"}], 'auto_merge must be true, false or "dry-run"'),
        ([target(staging_workspace="bad name")], "must be a workspace name"),
        ([target() | {"frozen": True}], "sets frozen, which is no longer supported"),
        ([target() | {"frozen": False}], "sets frozen, which is no longer supported"),
        ([target() | {"plan_allowlist": "aws_s3_bucket.*"}], "plan_allowlist must be a list"),
        ([target() | {"plan_allowlist": [""]}], "plan_allowlist must be a list"),
    ],
)
def test_a_malformed_config_is_refused(tmp_path: Path, entries: list[object], message: str) -> None:
    """Every entry needs owner/name, a tracking issue in its team and well-formed options."""
    with pytest.raises(planner.ConfigError, match=message):
        planner.load_targets(write_config(tmp_path, entries))


def test_auto_merge_and_workspaces_are_optional_and_off_by_default(tmp_path: Path) -> None:
    """An entry without the new fields is not merged and checks no plane workspace."""
    entry = {"repository": REPO, "team": "STUP", "tracking_issue": "STUP-1"}

    (loaded,) = planner.load_targets(write_config(tmp_path, [entry]))

    assert loaded["auto_merge"] == "off"
    assert loaded["staging_workspace"] is None
    assert loaded["production_workspace"] is None


def test_the_shipped_config_merges_every_product_live_except_waxtrail() -> None:
    """Only Waxtrail is held; only CarModPicker allowlists its car generation seed re-run."""
    targets = planner.load_targets(TOOL / "repos.json")
    assert sorted(entry["repository"].split("/")[1] for entry in targets) == sorted(
        [
            "Standupless",
            "CarModPicker",
            "WebbPulse-Portfolio",
            "WebbPulse-Site",
            "WebbPulse-Terraform",
            "Flagvane",
            "Watchlamp",
            "Waxtrail",
            "Spanwake",
        ]
    )
    assert all(entry["repository"].startswith("WebbPulse/") for entry in targets)
    modes = {entry["repository"]: entry["auto_merge"] for entry in targets}
    assert modes.pop("WebbPulse/Waxtrail") == "off"
    assert set(modes.values()) == {"live"}
    allowlists = {entry["repository"]: entry["plan_allowlist"] for entry in targets}
    car_allowlist = allowlists.pop("WebbPulse/CarModPicker")
    assert car_allowlist == ("aws_lambda_invocation.car_generation_seed",)
    assert all(allowlist == () for allowlist in allowlists.values())


def test_repositories_are_selected_by_name_or_full_name() -> None:
    """The dispatch filter takes short or full names and keeps config order."""
    targets = [target(REPO), target(OTHER, "CAR-1")]

    selected = planner.select_targets(targets, f"Other, {REPO}")

    assert [entry["repository"] for entry in selected] == [REPO, OTHER]
    assert planner.select_targets(targets, "") == targets
    with pytest.raises(planner.ConfigError, match="Missing is not in"):
        planner.select_targets(targets, "Missing")


def outputs(path: Path) -> dict[str, str]:
    """Read a GITHUB_OUTPUT file.

    Args:
        path: The file.

    Returns:
        Each name mapped to its value.
    """
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines())


def test_a_dry_run_writes_the_matrix_and_lists_what_would_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run writes its mode and matrix and a summary naming each release and left-behind."""
    config = write_config(tmp_path, [target(REPO), target(OTHER, "CAR-1")])
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    api = FakeGitHub(
        responses(REPO)
        | runs(NEW, "e2e (staging)", run_of("failure"))
        | green(MIDDLE)
        | responses(OTHER, unreleased=[DEFAULT_COMMITS[2]])
    )

    code = planner.run(
        [
            "--config",
            str(config),
            "--event",
            "workflow_dispatch",
            "--dry-run-input",
            "true",
            "--has-client-id",
            "true",
            "--now",
            NOW.isoformat(),
        ],
        api,
    )

    assert code == 0
    lines = outputs(output)
    assert lines["mode"] == "dry-run"
    (entry,) = json.loads(lines["matrix"])
    assert entry["repository"] == REPO
    assert entry["sha"] == MIDDLE
    assert entry["title"] == "STUP-960: Release 2026-12-09"
    assert entry["supersede"] is False
    assert "## Left behind (1)" in entry["notes"]
    text = summary.read_text(encoding="utf-8")
    assert "Would open (dry run): `STUP-960: Release 2026-12-09` at `bbbbbbb`" in text
    assert "Left behind: `ccccccc`" in text
    assert f"| {OTHER} | no-green-commit |" in text
    assert api.writes == []


def test_a_failed_repository_fails_the_run_after_writing_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step fails so the error is visible, but the other releases still go out."""
    config = write_config(tmp_path, [target(REPO)])
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    code = planner.run(["--config", str(config), "--now", NOW.isoformat()], FakeGitHub({}))

    assert code == 1
    assert "matrix=[]" in output.read_text(encoding="utf-8")


def test_an_out_of_range_search_depth_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    """A bad depth fails before any API call."""
    api = FakeGitHub({})

    assert planner.run(["--search-depth", "0"], api) == 1
    assert "::error::" in capsys.readouterr().out
    assert api.calls == []


def test_prepare_lists_the_opted_in_repositories_without_calling_the_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prepare stage resolves the mode and the merge matrix from the config alone."""
    config = write_config(
        tmp_path,
        [
            target(REPO, auto_merge=True),
            target(OTHER, "CAR-1"),
            target("WebbPulse/Pilot", "PORT-1", auto_merge="dry-run"),
        ],
    )
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    api = FakeGitHub({})

    code = planner.run(
        ["--stage", "prepare", "--config", str(config), "--has-client-id", "true"], api
    )

    assert code == 0
    lines = outputs(output)
    assert lines["mode"] == "live"
    assert json.loads(lines["merge-matrix"]) == [
        {"repository": REPO, "name": "Example", "mode": "live"},
        {"repository": "WebbPulse/Pilot", "name": "Pilot", "mode": "dry-run"},
    ]
    assert api.calls == []


@pytest.mark.parametrize("stage", ["prepare", "plan"])
@pytest.mark.parametrize("only", ["WebbPulse/Unknown", f"{REPO},WebbPulse/Unknown", "Other/Example"])
def test_a_repositories_input_naming_an_unlisted_repository_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, only: str
) -> None:
    """One name missing from the config stops the run before any read or output."""
    config = write_config(tmp_path, [target(REPO, auto_merge=True)])
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    api = FakeGitHub({})

    code = planner.run(
        ["--stage", stage, "--config", str(config), "--has-client-id", "true", "--only", only],
        api,
    )

    assert code == 1
    assert not output.exists()
    assert api.calls == []


def test_a_dry_run_makes_every_opted_in_repository_a_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dispatched dry run never hands a live mode to any merge job."""
    config = write_config(tmp_path, [target(REPO, auto_merge=True)])
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    code = planner.run(
        [
            "--stage",
            "prepare",
            "--config",
            str(config),
            "--event",
            "workflow_dispatch",
            "--dry-run-input",
            "true",
            "--has-client-id",
            "true",
        ],
        FakeGitHub({}),
    )

    assert code == 0
    assert json.loads(outputs(output)["merge-matrix"]) == [
        {"repository": REPO, "name": "Example", "mode": "dry-run"}
    ]


def merge_bodies(
    *,
    state: str = "clean",
    draft: bool = False,
    head_runs: dict[str, object] | None = None,
    plan_summary: str | None = "Terraform plan: 1 to add, 2 to change, 0 to destroy.",
    plan_text: str = "",
    plan_conclusion: str = "success",
    files: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Build the API bodies the merger reads for one open release.

    Args:
        state: The pull request's mergeable_state.
        draft: Whether the pull request is a draft.
        head_runs: Check runs on the release head; default both checks and the plane green.
        plan_summary: The production workspace plan summary; None for no workspace run.
        plan_text: The production workspace plan check run's output text.
        plan_conclusion: The production workspace plan check run's conclusion.
        files: The files the release changes; default one application file.

    Returns:
        Path mapped to body.
    """
    bodies: dict[str, object] = {
        f"repos/{REPO}/pulls?state=open&base=main&per_page=100": [
            pull(50, "release/2026-12-09-ccccccc", NEW),
            pull(51, "staging", STAGING_HEAD),
        ],
        f"repos/{REPO}/pulls/50": {
            "number": 50,
            "mergeable_state": state,
            "draft": draft,
            "merged": False,
            "head": {"sha": NEW, "ref": "release/2026-12-09-ccccccc"},
        },
        f"repos/{REPO}/branches/staging": {"commit": {"sha": STAGING_HEAD}},
        f"repos/{REPO}/issues/50/comments?per_page=100": [],
        f"repos/{REPO}/compare/main...{NEW}": {
            "commits": DEFAULT_COMMITS,
            "files": files if files is not None else [{"filename": "app/main.py"}],
        },
        f"repos/{REPO}/compare/staging...{NEW}": {"status": "behind"},
        f"repos/{REPO}/commits/{NEW}?per_page=100&page=1": {"files": files or []},
        f"repos/{REPO}/commits/{STAGING_HEAD}/status": {"statuses": []},
        f"repos/{REPO}/commits/{NEW}/status": {"statuses": []},
    }
    bodies |= head_runs if head_runs is not None else green(NEW)
    if plan_summary is not None:
        bodies |= runs(
            NEW,
            f"webbpulse-terraform/{PRODUCTION_WORKSPACE}",
            run_of(plan_conclusion, app="webbpulse-terraform", summary=plan_summary, text=plan_text),
        )
    return bodies


def merge(
    api: FakeGitHub,
    mode: str = "live",
    merger: FakeMerger | None = None,
    auto_merge: str = "live",
    entry: dict[str, object] | None = None,
) -> Any:  # noqa: ANN401
    """Run the merger for the opted-in example repository.

    Args:
        api: The fake API.
        mode: The run's mode.
        merger: The fake merger; default one bound to api.
        auto_merge: The repository's loaded auto_merge setting.
        entry: The target; default target().

    Returns:
        The merge report.
    """
    return planner.merge_repository(
        api,
        (entry or target()) | {"auto_merge": auto_merge},
        mode,
        merger or FakeMerger(api),
    )


def gate_named(report: Any, name: str) -> Any:  # noqa: ANN401
    """Find one gate in a merge report.

    Args:
        report: The merge report.
        name: The gate's name.

    Returns:
        The gate.
    """
    return next(gate for gate in report.gates if gate.name == name)


def freezes(api: FakeGitHub) -> list[str]:
    """List the release-freeze states posted, in order.

    Args:
        api: The fake API.

    Returns:
        Each state.
    """
    return [
        str(body["state"])
        for method, path, body in api.writes
        if method == "POST"
        and path == f"repos/{REPO}/statuses/{STAGING_HEAD}"
        and body["context"] == "release-freeze"
    ]


def comments(api: FakeGitHub) -> list[tuple[str, str, str]]:
    """List the comment writes.

    Args:
        api: The fake API.

    Returns:
        Each as (method, path, body).
    """
    return [
        (method, path, str(body["body"])) for method, path, body in api.writes if "comments" in path
    ]


def test_a_release_whose_gates_all_pass_is_merged_and_verified() -> None:
    """Live mode freezes staging, merges as a merge commit, verifies, and lifts the freeze."""
    api = FakeGitHub(merge_bodies())
    merger = FakeMerger(api)

    report = merge(api, merger=merger)

    assert report.outcome == "merged", report.detail
    assert merger.merges == [(REPO, 50, NEW)]
    assert freezes(api) == ["pending", "success"]
    assert comments(api) == []
    assert f"must verify the main rule suite for {MERGE_SHA} on {REPO}" in report.detail
    assert not any("rule-suites" in path for path in api.calls)
    assert all(gate.passed for gate in report.gates)


def test_a_dry_run_judges_but_writes_nothing() -> None:
    """A dry run reports it would merge, with no status, comment or merge."""
    api = FakeGitHub(merge_bodies())
    merger = FakeMerger(api)

    report = merge(api, "dry-run", merger)

    assert report.outcome == "would-merge"
    assert merger.merges == []
    assert api.writes == []


def test_a_red_check_on_the_head_holds_the_release_with_a_comment() -> None:
    """A failing e2e (staging) on the release head is named on the pull request."""
    head = (
        runs(NEW, "all-checks-passed", run_of("success"))
        | runs(NEW, "e2e (staging)", run_of("failure"))
        | runs(NEW, "webbpulse-terraform", run_of("success", app="webbpulse-terraform"))
    )
    api = FakeGitHub(merge_bodies(head_runs=head))
    merger = FakeMerger(api)

    report = merge(api, merger=merger)

    assert report.outcome == "held"
    assert merger.merges == []
    (written,) = comments(api)
    assert written[0] == "POST"
    assert written[1] == f"repos/{REPO}/issues/50/comments"
    assert "<!-- auto-release-gates -->" in written[2]
    assert "| checks | FAIL | `e2e (staging)` is failure on the head. |" in written[2]
    assert freezes(api) == ["pending", "success"]


@pytest.mark.parametrize(
    "state", ["blocked", "dirty", "unknown", "unstable", "behind", "draft", "has_hooks"]
)
def test_a_merge_state_github_would_refuse_holds_the_release(state: str) -> None:
    """Only a CLEAN merge state is merged; BLOCKED and every other state hold the release."""
    api = FakeGitHub(merge_bodies(state=state))

    report = merge(api)

    assert report.outcome == "held"
    assert [gate.name for gate in report.gates if not gate.passed] == ["merge-state"]


@pytest.mark.parametrize("state", ["clean", "blocked", "unknown", "draft"])
def test_a_draft_is_held_as_a_draft_whatever_merge_state_github_reports(state: str) -> None:
    """A draft GitHub calls CLEAN is never sent to the merger, and the draft is the reason."""
    api = FakeGitHub(merge_bodies(state=state, draft=True))
    merger = FakeMerger(api)

    report = merge(api, merger=merger)

    assert report.outcome == "held"
    assert merger.merges == []
    assert [gate.name for gate in report.gates if not gate.passed] == ["merge-state"]
    assert gate_named(report, "merge-state").detail == "It is a draft."
    assert report.draft_hold is True
    ((_, _, body),) = comments(api)
    assert planner.GATE_MARKER in body
    assert planner.DRAFT_MARKER in body


@pytest.mark.parametrize("state", ["dirty", "behind", "unstable"])
def test_a_draft_with_another_merge_problem_is_a_real_hold(state: str) -> None:
    """A draft that conflicts, is behind or has a failing check names both reasons."""
    api = FakeGitHub(merge_bodies(state=state, draft=True))

    report = merge(api)

    detail = gate_named(report, "merge-state").detail
    assert detail == f"It is a draft. {planner.MERGE_STATE_HOLDS[state]}"
    assert report.draft_hold is False
    ((_, _, body),) = comments(api)
    assert planner.DRAFT_MARKER not in body


def test_an_earlier_gate_comment_is_edited_not_repeated() -> None:
    """Each night updates the one marked comment instead of adding another."""
    bodies = merge_bodies(state="blocked")
    bodies[f"repos/{REPO}/issues/50/comments?per_page=100"] = [
        {"id": 77, "body": "<!-- auto-release-gates -->\nold"}
    ]
    api = FakeGitHub(bodies)

    merge(api)

    assert [(method, path) for method, path, _ in comments(api)] == [
        ("PATCH", f"repos/{REPO}/issues/comments/77")
    ]


DESTROY_TWO = "Terraform plan: 0 to add, 0 to change, 2 to destroy."
TWO_REMOVALS = (
    "  # aws_s3_bucket.logs will be destroyed\n"
    "  # aws_lambda_function.api must be replaced\n"
)


def test_a_production_destroy_outside_the_allowlist_holds_the_release() -> None:
    """A plan that destroys or replaces a resource no allowlist pattern covers is held."""
    api = FakeGitHub(merge_bodies(plan_summary=DESTROY_TWO, plan_text=TWO_REMOVALS))

    report = merge(api, entry=target(plan_allowlist=["aws_s3_bucket.*"]))

    assert report.outcome == "held"
    (gate,) = [gate for gate in report.gates if not gate.passed]
    assert gate.name == "production-plan"
    assert "aws_lambda_function.api, which may hold data" in gate.detail


def test_a_production_destroy_inside_the_allowlist_merges() -> None:
    """Every removed address matching the allowlist lets the release through."""
    api = FakeGitHub(merge_bodies(plan_summary=DESTROY_TWO, plan_text=TWO_REMOVALS))

    report = merge(
        api, entry=target(plan_allowlist=["aws_s3_bucket.*", "aws_lambda_function.api"])
    )

    assert report.outcome == "merged", report.detail
    assert "or allowlisted" in gate_named(report, "production-plan").detail


def removal_plan(*addresses: str) -> dict[str, Any]:
    """Build the plan arguments for a plan that destroys these addresses.

    Args:
        addresses: Each destroyed resource's address.

    Returns:
        The summary and text as the plane's check run writes them.
    """
    items = "\n".join(f"- `- {address}`" for address in addresses)
    return {
        "plan_summary": f"Terraform plan: 1 to add, 3 to change, {len(addresses)} to destroy.",
        "plan_text": f"### Destroy ({len(addresses)})\n\n{items}",
    }


CARMODPICKER_REMOVALS = (
    "aws_cloudwatch_event_rule.ses_outcomes",
    "aws_cloudwatch_event_target.ses_outcomes",
    "module.ses.aws_sesv2_configuration_set_event_destination.notifications[0]",
)
WATCHLAMP_REMOVALS = (
    'module.api.aws_apigatewayv2_route.this["GET /v1/email-confirmations/{token}"]',
    'module.api.aws_apigatewayv2_route.this["POST /v1/email-confirmations/{token}"]',
    "module.github_actions_ci_role.aws_iam_role_policy.this[0]",
)
SPANWAKE_REMOVALS = tuple(
    f'module.api.aws_apigatewayv2_route.this["{route}"]'
    for route in (
        "GET /v1/query/{query_id}",
        "GET /v1/query/{query_id}/results",
        "POST /v1/analysis/traces/{trace_id}/explain",
        "POST /v1/query/errors",
        "POST /v1/query/histograms",
        "POST /v1/query/latency",
        "POST /v1/query/logs",
        "POST /v1/query/trace-search",
        "POST /v1/query/traces",
    )
)


@pytest.mark.parametrize(
    "addresses",
    [CARMODPICKER_REMOVALS, WATCHLAMP_REMOVALS, SPANWAKE_REMOVALS],
    ids=["CarModPicker", "Watchlamp", "Spanwake-117"],
)
def test_real_plans_that_remove_only_configuration_merge(addresses: tuple[str, ...]) -> None:
    """Removals taken from product plans that hold no data need no allowlist."""
    api = FakeGitHub(merge_bodies(**removal_plan(*addresses)))

    report = merge(api, entry=target(plan_allowlist=[]))

    assert report.outcome == "merged", report.detail


@pytest.mark.parametrize(
    "address",
    [
        "aws_dynamodb_table.items",
        'module.data.aws_dynamodb_table.this["users"]',
        "aws_s3_bucket.uploads",
        "aws_s3_object.seed",
        "aws_s3_bucket_versioning.uploads",
        "aws_kms_key.data",
        "aws_secretsmanager_secret.api",
        "aws_ssm_parameter.token",
        "aws_cognito_user_pool.users",
        "aws_rds_cluster.main",
        "aws_cloudwatch_log_group.api",
        "aws_ecr_repository.api",
        "aws_route53_zone.main",
        "aws_route53domains_registered_domain.main",
        "aws_ses_domain_identity.main",
        "aws_sesv2_email_identity.domain",
        "aws_sqs_queue.work",
        "aws_lambda_function.api",
        "aws_cloudfront_distribution.web",
        "aws_something_nobody_listed.x",
        'module.x["aws_iam_role.fake"].aws_dynamodb_table.items',
        'aws_dynamodb_table.items["aws_iam_role.fake"]',
        "aws_iam_role.app (deposed object 1a2b3c4d)",
        "data.aws_iam_role.app",
        "not an address",
    ],
)
def test_one_removal_that_may_hold_data_holds_the_release(address: str) -> None:
    """A data store, an unlisted type or an unreadable address holds, even beside safe ones."""
    api = FakeGitHub(merge_bodies(**removal_plan(*CARMODPICKER_REMOVALS, address)))

    report = merge(api, entry=target(plan_allowlist=[]))

    assert report.outcome == "held"
    detail = gate_named(report, "production-plan").detail
    assert address in detail
    assert "ses_outcomes" not in detail


def test_a_replaced_table_holds_the_release() -> None:
    """A replace destroys the old resource, so it is judged as a destroy."""
    api = FakeGitHub(
        merge_bodies(
            plan_summary="Terraform plan: 1 to add, 0 to change, 1 to destroy.",
            plan_text="### Replace (1)\n\n- `-/+ aws_dynamodb_table.items`",
        )
    )

    assert merge(api, entry=target(plan_allowlist=[])).outcome == "held"


DELETE_ONLY_ADDRESSES = (
    "module.worker.aws_iam_role.this",
    'aws_route53_record.this["old"]',
    "aws_kms_alias.data",
)


@pytest.mark.parametrize("address", DELETE_ONLY_ADDRESSES)
def test_deleting_a_role_record_or_alias_merges(address: str) -> None:
    """A reviewed plain delete of one of these already ran on staging, so it passes."""
    api = FakeGitHub(merge_bodies(**removal_plan(address)))

    report = merge(api, entry=target(plan_allowlist=[]))

    assert report.outcome == "merged", report.detail


@pytest.mark.parametrize("address", DELETE_ONLY_ADDRESSES)
@pytest.mark.parametrize("line", ["- `-/+ {}`", "  # {} must be replaced"])
def test_replacing_a_role_record_or_alias_holds_the_release(address: str, line: str) -> None:
    """A new principal id, a DNS gap or a renamed alias needs someone to look."""
    api = FakeGitHub(
        merge_bodies(
            plan_summary="Terraform plan: 1 to add, 0 to change, 1 to destroy.",
            plan_text=line.format(address),
        )
    )

    report = merge(api, entry=target(plan_allowlist=[]))

    assert report.outcome == "held"
    assert address in gate_named(report, "production-plan").detail


def test_an_address_named_as_both_deleted_and_replaced_counts_as_replaced() -> None:
    """Conflicting lines about one resource are read the careful way."""
    reading = planner.read_plan(
        "Terraform plan: 1 to add, 0 to change, 1 to destroy.",
        "- `- aws_iam_role.app`\n- `-/+ aws_iam_role.app`",
    )

    assert reading.addresses == ("aws_iam_role.app",)
    assert reading.deleted == frozenset()


def test_no_type_that_stores_something_is_listed_as_removable() -> None:
    """Nothing in the list is a store, a key, an identity or a zone."""
    stores = (
        "aws_dynamodb_",
        "aws_kms_key",
        "aws_secretsmanager_",
        "aws_ssm_",
        "aws_cognito_",
        "aws_rds_",
        "aws_db_",
        "aws_route53_zone",
        "aws_route53domains_",
        "aws_sesv2_email_identity",
        "aws_ses_domain_identity",
    )
    exact = {"aws_s3_bucket", "aws_s3_object", "aws_cloudwatch_log_group", "aws_ecr_repository"}

    listed = planner.REPLACEABLE_TYPES | planner.DELETABLE_TYPES
    assert not [name for name in listed if name.startswith(stores)]
    assert not listed & exact
    assert not planner.REPLACEABLE_TYPES & planner.DELETABLE_TYPES


def test_a_destroy_the_check_run_does_not_name_is_held_even_with_an_allowlist() -> None:
    """A count with no addresses cannot be matched, so the plan was not read in full."""
    api = FakeGitHub(merge_bodies(plan_summary=DESTROY_TWO))

    report = merge(api, entry=target(plan_allowlist=["*"]))

    assert report.outcome == "held"
    assert "names 0 addresses" in gate_named(report, "production-plan").detail


def test_an_errored_production_plan_holds_the_release() -> None:
    """A plan that failed proves nothing about what the merge would apply."""
    api = FakeGitHub(merge_bodies(plan_conclusion="failure"))

    report = merge(api)

    assert report.outcome == "held"
    assert "plan is failure" in gate_named(report, "production-plan").detail


@pytest.mark.parametrize(
    "summary",
    ["Terraform plan: no changes.", "Terraform plan: 3 to add, 1 to change, 0 to destroy."],
)
def test_a_clean_production_plan_merges(summary: str) -> None:
    """No changes, or changes that destroy nothing, pass the plan gate."""
    api = FakeGitHub(merge_bodies(plan_summary=summary))

    report = merge(api)

    assert report.outcome == "merged", report.detail
    assert "destroys nothing" in gate_named(report, "production-plan").detail


def test_the_plan_reader_counts_removals_and_names_their_addresses() -> None:
    """The reader takes the destroy count from the summary and addresses from the text."""
    reading = planner.read_plan(DESTROY_TWO, TWO_REMOVALS + "  # aws_iam_role.x will be created\n")

    assert reading.destroys == 2
    assert reading.addresses == ("aws_s3_bucket.logs", "aws_lambda_function.api")
    assert planner.read_plan("Planned and finished", "").destroys is None


PLANE_CHECK_RUN: dict[str, Any] = json.loads(
    (ROOT / "tests" / "fixtures" / "auto-release" / "plane-replace-check-run.json").read_text()
)
PLANE_SUMMARY: str = PLANE_CHECK_RUN["output"]["summary"]
PLANE_TEXT: str = PLANE_CHECK_RUN["output"]["text"]
PLANE_REPLACED = "aws_lambda_invocation.car_generation_seed"


def test_the_plan_reader_names_replacements_in_the_plane_check_text() -> None:
    """The plane's `-/+` list items are read as removals; updates and creates are not."""
    reading = planner.read_plan(PLANE_SUMMARY, PLANE_TEXT)

    assert reading.destroys == 1
    assert reading.addresses == (PLANE_REPLACED,)


def test_the_plan_reader_names_destroys_and_moved_resources_in_the_plane_check_text() -> None:
    """A `- ` destroy item counts, and a moved-from or imported suffix is not the address."""
    text = (
        "### Replace (1)\n\n"
        '- `-/+ aws_route53_record.this["a b"]`, moved from `aws_route53_record.old`\n\n'
        "### Destroy (2)\n\n"
        "- `- aws_s3_bucket.logs`\n"
        "- `- module.x.aws_sqs_queue.dead`, imported\n\n"
        "### Move (1)\n\n"
        "- `aws_iam_role.a` moved to `aws_iam_role.b`\n\n"
        "### Create (1)\n\n"
        "- `+ aws_s3_bucket.new`"
    )

    reading = planner.read_plan(
        "Terraform plan: 2 to add, 0 to change, 3 to destroy.", text
    )

    assert reading.addresses == (
        'aws_route53_record.this["a b"]',
        "aws_s3_bucket.logs",
        "module.x.aws_sqs_queue.dead",
    )


def test_a_plane_replacement_inside_the_allowlist_merges() -> None:
    """The real plane check run's replacement is matched against the allowlist and passes."""
    api = FakeGitHub(merge_bodies(plan_summary=PLANE_SUMMARY, plan_text=PLANE_TEXT))

    report = merge(api, entry=target(plan_allowlist=["aws_lambda_invocation.*"]))

    assert report.outcome == "merged", report.detail
    assert PLANE_REPLACED in gate_named(report, "production-plan").detail


def test_a_plane_replacement_outside_the_allowlist_holds_the_release() -> None:
    """The real plane check run's replacement still holds when no pattern covers it."""
    api = FakeGitHub(merge_bodies(plan_summary=PLANE_SUMMARY, plan_text=PLANE_TEXT))

    report = merge(api, entry=target(plan_allowlist=[]))

    assert report.outcome == "held"
    detail = gate_named(report, "production-plan").detail
    assert f"{PLANE_REPLACED}, which may hold data" in detail


def test_a_plane_destroy_with_no_listed_address_holds_even_with_an_allowlist() -> None:
    """A destroy count whose check text lists only updates and creates cannot be matched."""
    text = PLANE_TEXT.split("### Update")[1]
    api = FakeGitHub(merge_bodies(plan_summary=PLANE_SUMMARY, plan_text=text))

    report = merge(api, entry=target(plan_allowlist=["*"]))

    assert report.outcome == "held"
    assert "names 0 addresses" in gate_named(report, "production-plan").detail


def test_a_cut_short_plane_list_holds_even_with_an_allowlist() -> None:
    """A plane list cut short at GitHub's limit names fewer addresses than the count."""
    text = (
        "### Destroy (3)\n\n"
        "- `- aws_s3_bucket.a`\n"
        "- `- aws_s3_bucket.b`\n\n"
        "... and 1 more, see the run page."
    )
    summary = "Terraform plan: 0 to add, 0 to change, 3 to destroy."
    api = FakeGitHub(merge_bodies(plan_summary=summary, plan_text=text))

    report = merge(api, entry=target(plan_allowlist=["*"]))

    assert report.outcome == "held"
    assert "names 2 addresses" in gate_named(report, "production-plan").detail


def test_a_missing_production_plan_check_holds_the_release() -> None:
    """Without the PLAT-365 webbpulse-terraform check on the head the plan is unknown."""
    head = runs(NEW, "all-checks-passed", run_of("success")) | runs(
        NEW, "e2e (staging)", run_of("success")
    )
    api = FakeGitHub(merge_bodies(head_runs=head, plan_summary=None))

    report = merge(api)

    assert report.outcome == "held"
    assert "PLAT-365" in gate_named(report, "production-plan").detail


def test_a_release_the_plane_had_nothing_to_run_on_passes_the_plan_gate() -> None:
    """When the plane says no workspace runs on the head, there is no plan to wait for."""
    nothing = run_of("success", app="webbpulse-terraform", title="No runs needed")
    head = (
        runs(NEW, "all-checks-passed", run_of("success"))
        | runs(NEW, "e2e (staging)", run_of("success"))
        | runs(NEW, "webbpulse-terraform", nothing)
    )
    api = FakeGitHub(merge_bodies(head_runs=head, plan_summary=None))

    report = merge(api)

    assert report.outcome == "merged"
    assert "nothing to plan" in gate_named(report, "production-plan").detail


def test_a_production_plan_that_never_posted_holds_the_release() -> None:
    """Runs finished on the head but none planned production, so the plan is missing."""
    finished = run_of("success", app="webbpulse-terraform", title="All runs finished")
    head = (
        runs(NEW, "all-checks-passed", run_of("success"))
        | runs(NEW, "e2e (staging)", run_of("success"))
        | runs(NEW, "webbpulse-terraform", finished)
    )
    api = FakeGitHub(merge_bodies(head_runs=head, plan_summary=None))

    report = merge(api)

    assert report.outcome == "held"
    detail = gate_named(report, "production-plan").detail
    assert "production plan is missing" in detail
    assert "All runs finished" in detail


def test_an_unreadable_plan_summary_holds_the_release() -> None:
    """A summary with no destroy count cannot prove the plan is safe."""
    api = FakeGitHub(merge_bodies(plan_summary="No changes reported."))

    assert merge(api).outcome == "held"


def test_a_failed_ancestry_check_fails_loudly_and_lifts_the_freeze() -> None:
    """A merge that is not a merge commit of the release raises, and the freeze still ends."""
    api = FakeGitHub(merge_bodies())

    with pytest.raises(planner.ReleaseInvariantError, match="not a merge commit"):
        merge(api, merger=FakeMerger(api, parents=[MAIN_BEFORE]))
    assert freezes(api) == ["pending", "success"]


PR_HEAD = "e" * 40
REVIEWER = "webbpulse-reviewer[bot]"
WORKFLOW_FILES = [{"filename": ".github/workflows/ci.yml"}]


def review(
    number: int, state: str, commit: str = PR_HEAD, login: str = REVIEWER, kind: str = "Bot"
) -> dict[str, object]:
    """Build one pull request review.

    Args:
        number: The review id; a higher id is a later review.
        state: The review state.
        commit: The head the review was left on.
        login: The reviewer's login.
        kind: The reviewer's account type.

    Returns:
        The review mapping.
    """
    return {"id": number, "state": state, "commit_id": commit, "user": {"login": login, "type": kind}}


def merged_pull(
    number: int = 13,
    merge_commit: str = NEW,
    *,
    base: str = "staging",
    merged: bool = True,
) -> dict[str, object]:
    """Build a pull request as the commit-to-pulls API lists it.

    Args:
        number: The pull request number.
        merge_commit: Its merge commit.
        base: The branch it targets.
        merged: Whether it merged.

    Returns:
        The pull request mapping.
    """
    return {
        "number": number,
        "merged_at": "2026-12-26T00:00:00Z" if merged else None,
        "merge_commit_sha": merge_commit,
        "base": {"ref": base},
        "head": {"sha": PR_HEAD},
    }


def workflow_commit(
    reviews: list[dict[str, object]] | None,
    *,
    pulls: list[dict[str, object]] | None = None,
    sha: str = NEW,
) -> dict[str, object]:
    """Serve one release commit that changes a workflow, its pull request and its reviews.

    Args:
        reviews: The reviews of pull request 13; None serves no review list at all.
        pulls: The pull requests associated with the commit; default the one it merged as.
        sha: The commit.

    Returns:
        Path mapped to body.
    """
    bodies: dict[str, object] = {
        f"repos/{REPO}/commits/{sha}?per_page=100&page=1": {"files": WORKFLOW_FILES},
        f"repos/{REPO}/commits/{sha}/pulls?per_page=100&page=1": (
            pulls if pulls is not None else [merged_pull(merge_commit=sha)]
        ),
    }
    if reviews is not None:
        bodies[f"repos/{REPO}/pulls/13/reviews?per_page=100&page=1"] = reviews
    return bodies


def workflow_gate(api: FakeGitHub) -> Any:
    """Merge with the nightly merger and return its workflow-changes gate.

    Args:
        api: The fake client.

    Returns:
        The workflow-changes gate.
    """
    return gate_named(merge(api), "workflow-changes")


def test_a_workflow_change_approved_at_the_merged_head_is_released() -> None:
    """The Reviewer App approved the exact head the pull request merged at."""
    api = FakeGitHub(merge_bodies() | workflow_commit([review(1, "APPROVED")]))
    merger = FakeMerger(api)

    report = merge(api, merger=merger)

    assert report.outcome == "merged", report.detail
    assert merger.merges == [(REPO, 50, NEW)]
    assert "approved by webbpulse-reviewer[bot]: #13" in gate_named(report, "workflow-changes").detail


def test_a_release_with_no_workflow_change_is_released() -> None:
    """No commit touches a workflow, so no approval is needed."""
    api = FakeGitHub(merge_bodies())

    gate = workflow_gate(api)

    assert gate.passed
    assert gate.detail == "It changes no workflow."


@pytest.mark.parametrize(
    ("reviews", "why"),
    [
        pytest.param([], "none", id="not-approved"),
        pytest.param([review(1, "APPROVED", "d" * 40)], "earlier-head", id="earlier-head"),
        pytest.param([review(1, "DISMISSED")], "dismissed", id="dismissed"),
        pytest.param(
            [review(1, "APPROVED"), review(2, "CHANGES_REQUESTED")], "changes", id="changes-later"
        ),
        pytest.param(
            [review(1, "APPROVED", login="tylerwebb", kind="User")], "user", id="non-app-user"
        ),
        pytest.param(
            [review(1, "APPROVED", login="other-reviewer[bot]")], "bot", id="another-bot"
        ),
        pytest.param([review(1, "APPROVED", kind="User")], "spoof", id="bot-login-as-user"),
        pytest.param([review(1, "COMMENTED"), review(2, "PENDING")], "comment", id="comments"),
    ],
)
def test_a_workflow_change_without_a_standing_app_approval_is_held(
    reviews: list[dict[str, object]], why: str
) -> None:
    """Only the Reviewer App's standing approval of the merged head releases a workflow change."""
    api = FakeGitHub(merge_bodies() | workflow_commit(reviews))
    merger = FakeMerger(api)

    report = merge(api, merger=merger)

    assert report.outcome == "held", why
    assert merger.merges == []
    detail = gate_named(report, "workflow-changes").detail
    assert "#13 (ccccccc) changes .github/workflows/ci.yml" in detail
    assert f"merged head {PR_HEAD[:7]}" in detail


def test_an_approval_superseded_by_a_later_approval_of_the_head_is_released() -> None:
    """An earlier request for changes stands aside once the App approves the merged head."""
    api = FakeGitHub(
        merge_bodies()
        | workflow_commit([review(1, "CHANGES_REQUESTED"), review(2, "COMMENTED"), review(3, "APPROVED")])
    )

    assert workflow_gate(api).passed


@pytest.mark.parametrize(
    "pulls",
    [
        pytest.param([], id="no-pull-request"),
        pytest.param([merged_pull(merge_commit="f" * 40)], id="unrelated-merged-pull"),
        pytest.param([merged_pull(merged=False)], id="open-pull"),
        pytest.param([merged_pull(base="main")], id="pull-into-main"),
    ],
)
def test_a_workflow_commit_no_merged_staging_pull_request_made_is_held(
    pulls: list[dict[str, object]],
) -> None:
    """A pull request only counts when it merged into staging as this very commit."""
    api = FakeGitHub(merge_bodies() | workflow_commit([review(1, "APPROVED")], pulls=pulls))

    gate = workflow_gate(api)

    assert not gate.passed
    assert "no merged pull request into staging made it" in gate.detail


def test_a_review_read_that_fails_holds_the_release() -> None:
    """An API error while reading approvals fails closed."""
    path = f"repos/{REPO}/pulls/13/reviews?per_page=100&page=1"
    api = FakeGitHub(
        merge_bodies() | workflow_commit(None),
        {path: planner.ApiError("HTTP 502", status=502, rate_limited=False)},
    )

    gate = workflow_gate(api)

    assert not gate.passed
    assert gate.detail.startswith("The workflow approvals could not be read: HTTP 502")


def test_a_compare_short_of_its_total_holds_the_release() -> None:
    """Incomplete pagination of the release commits fails closed."""
    bodies = merge_bodies()
    compare = bodies[f"repos/{REPO}/compare/main...{NEW}"]
    assert isinstance(compare, dict)
    bodies[f"repos/{REPO}/compare/main...{NEW}"] = compare | {"total_commits": 400}

    gate = workflow_gate(FakeGitHub(bodies))

    assert not gate.passed
    assert "could not be read" in gate.detail


def test_a_workflow_file_past_the_first_page_of_a_commit_is_found() -> None:
    """A commit with more than 100 files is read page by page."""
    first: list[dict[str, object]] = [{"filename": f"app/{index}.py"} for index in range(100)]
    api = FakeGitHub(
        merge_bodies()
        | workflow_commit([])
        | {
            f"repos/{REPO}/commits/{NEW}?per_page=100&page=1": {"files": first},
            f"repos/{REPO}/commits/{NEW}?per_page=100&page=2": {"files": WORKFLOW_FILES},
        }
    )

    gate = workflow_gate(api)

    assert not gate.passed
    assert "#13 (ccccccc) changes .github/workflows/ci.yml" in gate.detail


def test_a_commit_too_large_to_list_holds_the_release() -> None:
    """GitHub lists at most 3000 files of a commit, so a larger one cannot be cleared."""
    bodies = merge_bodies()
    for page in range(1, 31):
        files = [{"filename": f"app/{page}-{index}.py"} for index in range(100)]
        bodies[f"repos/{REPO}/commits/{NEW}?per_page=100&page={page}"] = {"files": files}
    bodies[f"repos/{REPO}/commits/{NEW}?per_page=100&page=31"] = {"files": []}

    gate = workflow_gate(FakeGitHub(bodies))

    assert not gate.passed
    assert "too many to read in full" in gate.detail


@pytest.mark.parametrize(
    ("first_parent_files", "passed"),
    [
        pytest.param(WORKFLOW_FILES, False, id="changes-a-workflow"),
        pytest.param([{"filename": "app/main.py"}], True, id="changes-no-workflow"),
    ],
)
def test_a_merge_commit_is_judged_against_its_first_parent(
    first_parent_files: list[dict[str, object]], *, passed: bool
) -> None:
    """A back-merge from main is checked for the workflows it changes on staging."""
    bodies = merge_bodies()
    parent = "a" * 40
    merge_commit = {
        "sha": NEW,
        "commit": {"message": "Merge main into staging"},
        "parents": [{"sha": parent}, {"sha": MAIN_BEFORE}],
    }
    compare = bodies[f"repos/{REPO}/compare/main...{NEW}"]
    assert isinstance(compare, dict)
    bodies[f"repos/{REPO}/compare/main...{NEW}"] = compare | {
        "commits": [*DEFAULT_COMMITS[:2], merge_commit]
    }
    bodies[f"repos/{REPO}/compare/{parent}...{NEW}"] = {"files": first_parent_files}

    gate = workflow_gate(FakeGitHub(bodies))

    assert gate.passed is passed
    if not passed:
        assert "ccccccc changes .github/workflows/ci.yml but no merged pull request" in gate.detail


def test_a_workflow_renamed_away_still_counts_as_a_workflow_change() -> None:
    """Moving a file out of .github/workflows/ changes a workflow too."""
    api = FakeGitHub(
        merge_bodies(
            files=[{"filename": "old/ci.yml", "previous_filename": ".github/workflows/ci.yml"}]
        )
    )

    assert merge(api).outcome == "held"


def test_a_merge_that_is_not_a_merge_commit_of_the_release_fails_loudly() -> None:
    """A squash or rebase would put a commit on main that staging lacks."""
    api = FakeGitHub(merge_bodies())

    with pytest.raises(planner.ReleaseInvariantError, match="not a merge commit"):
        merge(api, merger=FakeMerger(api, parents=[MAIN_BEFORE]))


class StagingRewritingMerger(FakeMerger):
    """Merges, then serves staging as no longer carrying the released commit."""

    def merge(self, repository: str, number: int, head_sha: str) -> None:
        """Merge, then rewrite staging under the release.

        Args:
            repository: The repository.
            number: The pull request number.
            head_sha: The judged head.
        """
        super().merge(repository, number, head_sha)
        self.api.bodies[f"repos/{repository}/compare/staging...{head_sha}"] = {
            "status": "diverged"
        }


def test_a_released_commit_missing_from_staging_fails_loudly() -> None:
    """If staging no longer carries the release after the merge, main has diverged from it."""
    api = FakeGitHub(merge_bodies())

    with pytest.raises(planner.ReleaseInvariantError, match="has diverged"):
        merge(api, merger=StagingRewritingMerger(api))


def test_a_release_head_not_on_staging_is_held_before_merging() -> None:
    """A release pull request opened by hand at a commit staging lacks is not merged."""
    bodies = merge_bodies()
    bodies[f"repos/{REPO}/compare/staging...{NEW}"] = {"status": "diverged"}
    api = FakeGitHub(bodies)
    merger = FakeMerger(api)

    report = merge(api, merger=merger)

    assert report.outcome == "held"
    assert merger.merges == []
    assert [gate.name for gate in report.gates if not gate.passed] == ["known-good"]


def test_a_release_head_whose_staging_apply_failed_is_held() -> None:
    """Only a last known good staging commit is promoted, even if its checks are green."""
    api = FakeGitHub(
        merge_bodies()
        | runs(
            NEW,
            f"webbpulse-terraform/{STAGING_WORKSPACE}",
            run_of("failure", app="webbpulse-terraform"),
        )
    )
    merger = FakeMerger(api)

    report = merge(api, merger=merger)

    assert report.outcome == "held"
    assert merger.merges == []
    gate = gate_named(report, "known-good")
    assert not gate.passed
    assert f"the `{STAGING_WORKSPACE}` apply is failure" in gate.detail


def freeze_status(state: str, description: str = "Hold for the TF-247 outage.") -> object:
    """Serve a combined status carrying one release-freeze status.

    Args:
        state: The status state.
        description: Its description.

    Returns:
        The combined status body.
    """
    return {
        "statuses": [
            {"context": "ci/other", "state": "success"},
            {"context": "release-freeze", "state": state, "description": description},
        ]
    }


@pytest.mark.parametrize("where", [STAGING_HEAD, NEW])
def test_a_release_freeze_holds_the_release_and_keeps_the_freeze(where: str) -> None:
    """A failure freeze on the staging or release head holds it and is never overwritten."""
    bodies = merge_bodies()
    bodies[f"repos/{REPO}/commits/{where}/status"] = freeze_status("failure")
    api = FakeGitHub(bodies)
    merger = FakeMerger(api)

    report = merge(api, merger=merger)

    assert report.outcome == "held"
    assert merger.merges == []
    assert freezes(api) == []
    (written,) = comments(api)
    assert "| release-freeze | FAIL |" in written[2]
    assert "Hold for the TF-247 outage." in written[2]


def test_a_pending_freeze_left_by_a_dead_run_is_taken_over() -> None:
    """Only this job sets pending, so a stale one does not hold the release."""
    bodies = merge_bodies()
    bodies[f"repos/{REPO}/commits/{STAGING_HEAD}/status"] = freeze_status("pending")
    api = FakeGitHub(bodies)

    report = merge(api)

    assert report.outcome == "merged", report.detail
    assert freezes(api) == ["pending", "success"]


class FreezingMerger(FakeMerger):
    """Merges after someone sets a failure freeze on the staging head mid-validation."""

    def merge(self, repository: str, number: int, head_sha: str) -> None:
        """Freeze staging by hand, then merge.

        Args:
            repository: The repository.
            number: The pull request number.
            head_sha: The judged head.
        """
        self.api.bodies[f"repos/{repository}/commits/{STAGING_HEAD}/status"] = freeze_status(
            "failure"
        )
        super().merge(repository, number, head_sha)


def test_a_freeze_set_during_validation_is_not_lifted() -> None:
    """The job lifts only its own freeze, never one a person set while it ran."""
    api = FakeGitHub(merge_bodies())

    report = merge(api, merger=FreezingMerger(api))

    assert report.outcome == "merged", report.detail
    assert freezes(api) == ["pending"]


def test_a_dry_run_repository_is_never_merged_in_a_live_run() -> None:
    """auto_merge "dry-run" judges every gate and writes nothing, whatever the run's mode."""
    api = FakeGitHub(merge_bodies())
    merger = FakeMerger(api)

    report = merge(api, "live", merger, auto_merge="dry-run")

    assert report.outcome == "would-merge"
    assert merger.merges == []
    assert api.writes == []
    assert all(gate.passed for gate in report.gates)


def test_the_merge_stage_keeps_a_dry_run_repository_dry_when_asked_for_live(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The merge stage itself refuses to go live for a repository opted in as a dry run."""
    config = write_config(tmp_path, [target(REPO, auto_merge="dry-run")])
    api = FakeGitHub(merge_bodies())
    merger = FakeMerger(api)

    code = planner.run(
        ["--stage", "merge", "--config", str(config), "--repository", REPO, "--mode", "live"],
        api,
        merger=merger,
    )

    assert code == 0
    assert merger.merges == []
    assert api.writes == []
    assert f"{REPO}: would-merge. Would merge #50." in capsys.readouterr().out


def test_a_red_e2e_holds_a_product_with_a_staging_workspace() -> None:
    """A product deployed to staging needs `e2e (staging)` green on the release head."""
    head = (
        runs(NEW, "all-checks-passed", run_of("success"))
        | runs(NEW, "e2e (staging)", run_of("failure"))
        | {
            key: value
            for key, value in green(NEW).items()
            if "all-checks-passed" not in key and "e2e" not in key
        }
    )
    api = FakeGitHub(merge_bodies(head_runs=head))

    report = merge(api)

    assert report.outcome == "held"
    assert "`e2e (staging)` is failure" in gate_named(report, "checks").detail


def test_a_product_without_staging_gates_on_ci_alone() -> None:
    """With no staging workspace there is no staging e2e, so `all-checks-passed` decides."""
    api = FakeGitHub(merge_bodies())

    passed = planner.checks_gate(api, target(staging_workspace=None), NEW)

    assert passed.passed, passed.detail
    assert passed.detail == "`all-checks-passed` passed."
    assert not any("e2e" in call for call in api.calls)


def test_a_red_ci_check_holds_a_product_without_staging() -> None:
    """`all-checks-passed` still gates a product with no staging workspace."""
    head = runs(NEW, "all-checks-passed", run_of("failure"))
    api = FakeGitHub(merge_bodies(head_runs=head))

    held = planner.checks_gate(api, target(staging_workspace=None), NEW)

    assert not held.passed
    assert "`all-checks-passed` is failure" in held.detail


def test_no_open_release_branch_means_nothing_to_merge() -> None:
    """A staging pull request into main is a person's, so only release/* is merged."""
    api = FakeGitHub(
        {f"repos/{REPO}/pulls?state=open&base=main&per_page=100": [pull(51, "staging")]}
    )

    report = merge(api)

    assert report.outcome == "no-release"
    assert api.writes == []


def test_the_merge_stage_refuses_a_repository_not_opted_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only a repository whose config sets auto_merge can be merged."""
    config = write_config(tmp_path, [target(REPO)])
    api = FakeGitHub(merge_bodies())

    code = planner.run(
        ["--stage", "merge", "--config", str(config), "--repository", REPO, "--mode", "live"],
        api,
        merger=FakeMerger(api),
    )

    assert code == 1
    assert "not one opted-in repository" in capsys.readouterr().out
    assert api.calls == []


def test_the_merge_stage_fails_the_job_on_a_broken_invariant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken ancestry invariant reaches the job as a failure and its summary."""
    config = write_config(tmp_path, [target(REPO, auto_merge=True)])
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    api = FakeGitHub(merge_bodies())

    code = planner.run(
        ["--stage", "merge", "--config", str(config), "--repository", REPO, "--mode", "live"],
        api,
        merger=FakeMerger(api, parents=[MAIN_BEFORE]),
    )

    assert code == 1
    assert "**error**" in summary.read_text(encoding="utf-8")


def test_gh_merges_as_a_merge_commit_pinned_to_the_judged_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The merge is never a squash, never deletes the branch, and refuses a moved head."""
    seen: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        """Record the command and succeed.

        Args:
            command: The command.
            **_kwargs: Ignored.

        Returns:
            A successful process.
        """
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(planner.subprocess, "run", fake_run)

    planner.GhMerger().merge(REPO, 50, NEW)

    (command,) = seen
    assert command[:4] == ["gh", "pr", "merge", "50"]
    assert "--merge" in command
    assert command[command.index("--match-head-commit") + 1] == NEW
    assert "--squash" not in command
    assert "--delete-branch" not in command
    assert "--admin" not in command


def test_a_failed_gh_merge_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused merge surfaces as an API error."""
    monkeypatch.setattr(
        planner.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 1, "", "blocked"),
    )

    with pytest.raises(planner.ApiError, match="blocked"):
        planner.GhMerger().merge(REPO, 50, NEW)


GATE_REPO = "WebbPulse/.github"
GATE_TIMEOUT_MINUTES = 5
GATE_RUNS_PATH = (
    f"repos/{GATE_REPO}/actions/workflows/auto-release.yml/runs?event=schedule"
    "&created=%3E%3D2026-12-26T12%3A00%3A00Z&per_page=100"
)


def utc(text: str) -> datetime:
    """Parse a UTC time written as YYYY-MM-DDTHH:MM:SS.

    Args:
        text: The time, without a zone.

    Returns:
        The aware time in UTC.
    """
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def scheduled_run(run_id: int, created: str, conclusion: str | None = None) -> dict[str, object]:
    """Build a scheduled workflow run as the runs API lists it.

    Args:
        run_id: The run's id.
        created: Its UTC creation time, YYYY-MM-DDTHH:MM:SS.
        conclusion: Its conclusion, None while queued or running.

    Returns:
        The run.
    """
    status = "queued" if conclusion is None else "completed"
    return {
        "id": run_id,
        "event": "schedule",
        "created_at": f"{created}Z",
        "status": status,
        "conclusion": conclusion,
    }


def gate_verdict(run_id: int, created: str, *others: dict[str, object]) -> Any:  # noqa: ANN401
    """Run the gate decision for a scheduled run, listing it alongside the others.

    Args:
        run_id: This run's id.
        created: Its UTC creation time, YYYY-MM-DDTHH:MM:SS.
        *others: The day's other scheduled runs.

    Returns:
        The verdict.
    """
    runs = [*others, scheduled_run(run_id, created)]
    return planner.gate_decision("schedule", run_id, utc(created), runs)


def test_the_first_run_after_4am_pacific_is_the_first_pass() -> None:
    """The earliest scheduled run created at or after 04:00 Pacific opens the releases."""
    verdict = gate_verdict(10, "2026-12-26T12:05:00", scheduled_run(11, "2026-12-26T12:25:00"))

    assert verdict.go is True
    assert verdict.role == "first-pass"
    assert verdict.detail == "First pass: started 5 minutes after 04:00 Pacific."


def test_a_run_after_the_first_pass_already_went_is_skipped() -> None:
    """Once an earlier run took the first pass, a run inside the next 90 minutes stops."""
    earlier = scheduled_run(9, "2026-12-26T12:01:00", "success")

    verdict = gate_verdict(10, "2026-12-26T12:05:00", earlier)

    assert verdict.go is False
    assert verdict.role == "skipped"
    assert "run 9 took the first pass" in verdict.detail
    assert "05:31 Pacific" in verdict.detail


def test_a_run_created_before_4am_pacific_is_skipped() -> None:
    """A run from the overnight schedule that starts before 04:00 Pacific does nothing."""
    verdict = gate_verdict(10, "2026-12-26T11:59:59")

    assert verdict.go is False
    assert verdict.role == "skipped"
    assert "03:59 Pacific, before the first pass" in verdict.detail


def test_the_second_pass_is_the_first_run_90_minutes_after_the_first() -> None:
    """A run created exactly 90 minutes after the first pass merges what it opened."""
    first = scheduled_run(9, "2026-12-26T12:01:00", "success")

    verdict = gate_verdict(10, "2026-12-26T13:31:00", first)

    assert verdict.go is True
    assert verdict.role == "second-pass"
    assert verdict.detail == (
        "Second pass: started 0 minutes after 05:31 Pacific, 90 minutes after first pass run 9."
    )


def test_a_run_just_short_of_90_minutes_after_the_first_pass_is_skipped() -> None:
    """One second short of the 90 minute gap is still too early for the second pass."""
    first = scheduled_run(9, "2026-12-26T12:01:00", "success")

    verdict = gate_verdict(10, "2026-12-26T13:30:59", first)

    assert verdict.go is False
    assert "run 9 took the first pass" in verdict.detail


def test_a_run_after_both_passes_is_skipped() -> None:
    """Every run after the second pass stops, naming both passes."""
    first = scheduled_run(9, "2026-12-26T12:01:00", "success")
    second = scheduled_run(12, "2026-12-26T13:40:00", "success")

    verdict = gate_verdict(13, "2026-12-26T14:00:00", first, second)

    assert verdict.go is False
    assert verdict.detail == "Skipped: runs 9 and 12 took today's two passes."


def test_a_very_late_first_pass_still_waits_90_minutes_for_the_second() -> None:
    """When the first pass starts at 13:00 Pacific, a run 80 minutes later is not the second."""
    first = scheduled_run(20, "2026-12-26T21:00:00", "success")
    early = scheduled_run(21, "2026-12-26T22:20:00", "success")

    assert gate_verdict(20, "2026-12-26T21:00:00").detail == (
        "First pass: started 540 minutes after 04:00 Pacific."
    )
    assert gate_verdict(21, "2026-12-26T22:20:00", first).go is False
    verdict = gate_verdict(22, "2026-12-26T22:40:00", first, early)
    assert verdict.go is True
    assert verdict.role == "second-pass"
    assert "started 10 minutes after 14:30 Pacific" in verdict.detail


def test_a_tie_on_creation_time_goes_to_the_lower_run_id() -> None:
    """Two runs created in the same second agree that the lower id is the first pass."""
    lower = scheduled_run(30, "2026-12-26T12:07:00")
    higher = scheduled_run(31, "2026-12-26T12:07:00")

    assert gate_verdict(30, "2026-12-26T12:07:00", higher).go is True
    assert gate_verdict(31, "2026-12-26T12:07:00", lower).go is False


def test_a_run_cancelled_while_queued_is_passed_over() -> None:
    """A run the concurrency group cancelled before its gate ran does not take a pass."""
    cancelled = scheduled_run(9, "2026-12-26T12:01:00", "cancelled")

    verdict = gate_verdict(10, "2026-12-26T12:05:00", cancelled)

    assert verdict.role == "first-pass"


def test_runs_from_before_4am_in_the_list_do_not_count() -> None:
    """A listed run created before 04:00 Pacific cannot be the first pass."""
    overnight = scheduled_run(9, "2026-12-26T11:47:00", "success")

    assert gate_verdict(10, "2026-12-26T12:07:00", overnight).role == "first-pass"


@pytest.mark.parametrize(
    ("created", "go", "detail"),
    [
        ("2027-03-14T10:59:00", False, "03:59 Pacific, before the first pass"),
        ("2027-03-14T11:00:00", True, "started 0 minutes after 04:00 Pacific"),
        ("2027-11-07T11:30:00", False, "03:30 Pacific, before the first pass"),
        ("2027-11-07T12:00:00", True, "started 0 minutes after 04:00 Pacific"),
        ("2027-11-06T11:00:00", True, "started 0 minutes after 04:00 Pacific"),
    ],
)
def test_4am_is_pacific_wall_clock_time_across_daylight_saving(
    created: str, *, go: bool, detail: str
) -> None:
    """04:00 is 11:00 UTC from the March change and 12:00 UTC from the November one."""
    verdict = gate_verdict(10, created)

    assert verdict.go is go
    assert detail in verdict.detail


def test_the_second_pass_gap_is_elapsed_time_across_the_november_change() -> None:
    """On 2027-11-07 the second pass is 90 real minutes after the first, in UTC."""
    first = scheduled_run(9, "2027-11-07T12:00:00", "success")

    assert gate_verdict(10, "2027-11-07T13:29:00", first).go is False
    assert gate_verdict(11, "2027-11-07T13:30:00", first).role == "second-pass"


def test_a_dispatch_always_goes_without_reading_the_runs() -> None:
    """A dispatched run passes the gate and makes no API call."""
    api = FakeGitHub({})

    verdict = planner.gate(api, GATE_REPO, "workflow_dispatch", 10)

    assert verdict.go is True
    assert verdict.role == "dispatch"
    assert api.calls == []
    assert planner.gate_decision("workflow_dispatch", 10, utc("2026-12-26T03:00:00"), []).go


def test_the_gate_reads_this_run_and_the_days_scheduled_runs() -> None:
    """The gate lists scheduled runs created from 04:00 Pacific on this run's date."""
    api = FakeGitHub(
        {
            f"repos/{GATE_REPO}/actions/runs/10": scheduled_run(10, "2026-12-26T12:05:00"),
            GATE_RUNS_PATH: {
                "total_count": 2,
                "workflow_runs": [
                    scheduled_run(11, "2026-12-26T12:25:00"),
                    scheduled_run(10, "2026-12-26T12:05:00"),
                ],
            },
        }
    )

    verdict = planner.gate(api, GATE_REPO, "schedule", 10)

    assert verdict.role == "first-pass"
    assert api.calls == [f"repos/{GATE_REPO}/actions/runs/10", GATE_RUNS_PATH]


def test_a_run_before_4am_skips_without_listing_the_runs() -> None:
    """A run created before 04:00 Pacific needs only its own creation time."""
    api = FakeGitHub(
        {f"repos/{GATE_REPO}/actions/runs/10": scheduled_run(10, "2026-12-26T09:00:00")}
    )

    verdict = planner.gate(api, GATE_REPO, "schedule", 10)

    assert verdict.go is False
    assert api.calls == [f"repos/{GATE_REPO}/actions/runs/10"]


@pytest.mark.parametrize("broken", ["run", "list", "created_at"])
def test_an_api_error_stops_the_run_with_a_warning(
    broken: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed read writes go=false and a warning, and the job still succeeds."""
    run_path = f"repos/{GATE_REPO}/actions/runs/10"
    current: dict[str, object] = scheduled_run(10, "2026-12-26T12:05:00")
    if broken == "created_at":
        current = {"id": 10}
    bodies: dict[str, object] = {run_path: current}
    failure = planner.ApiError("GET runs returned HTTP 502", status=502, rate_limited=False)
    failures: dict[str, Exception] = {}
    if broken == "run":
        failures[run_path] = failure
    if broken == "list":
        failures[GATE_RUNS_PATH] = failure
    output = tmp_path / "output"
    step_summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))

    code = planner.run(
        ["--stage", "gate", "--event", "schedule", "--repository", GATE_REPO, "--run-id", "10"],
        FakeGitHub(bodies, failures),
    )

    assert code == 0
    assert outputs(output)["go"] == "false"
    assert capsys.readouterr().out.startswith("::warning::Skipped: the gate failed.")
    assert step_summary.read_text(encoding="utf-8").count("\n") == 1


def test_the_gate_stage_writes_go_and_a_one_line_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first pass writes go=true and names how late it started."""
    api = FakeGitHub(
        {
            f"repos/{GATE_REPO}/actions/runs/10": scheduled_run(10, "2026-12-26T12:05:00"),
            GATE_RUNS_PATH: {"workflow_runs": [scheduled_run(10, "2026-12-26T12:05:00")]},
        }
    )
    output = tmp_path / "output"
    step_summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))

    code = planner.run(
        ["--stage", "gate", "--event", "schedule", "--repository", GATE_REPO, "--run-id", "10"],
        api,
    )

    assert code == 0
    assert outputs(output)["go"] == "true"
    assert step_summary.read_text(encoding="utf-8") == (
        "First pass: started 5 minutes after 04:00 Pacific.\n"
    )


def workflow() -> dict[Any, Any]:
    """Parse auto-release.yml.

    Returns:
        The workflow document.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_the_workflow_fires_every_20_minutes_in_the_morning_and_dispatches_as_a_dry_run() -> None:
    """The schedule fires from 04:07 to 11:47 Pacific, off the hour; a dispatch lists."""
    triggers = workflow()[True]
    schedule = triggers["schedule"]
    assert schedule == [{"cron": "7,27,47 4-11 * * *", "timezone": "America/Los_Angeles"}]
    assert all(
        minute % 30 != 0
        for entry in schedule
        for minute in cron_field(entry["cron"].split()[0], 59)
    )
    assert triggers["workflow_dispatch"]["inputs"]["dry-run"]["default"] is True


def cron_field(field: str, highest: int) -> list[int]:
    """Expand one cron field of numbers, ranges, steps and stars.

    Args:
        field: The field, such as ``7,27,47`` or ``4-11`` or ``*/20``.
        highest: The largest value the field allows; the smallest is 0.

    Returns:
        The values the field matches, ascending.
    """
    values: set[int] = set()
    for part in field.split(","):
        span, _, step = part.partition("/")
        if span == "*":
            low, high = 0, highest
        elif "-" in span:
            first, last = span.split("-")
            low, high = int(first), int(last)
        else:
            low = high = int(span)
        values.update(range(low, high + 1, int(step) if step else 1))
    return sorted(values)


def scheduled_slots() -> list[time]:
    """List the Pacific wall clock times auto-release.yml is scheduled at each day.

    Every schedule entry must run every day in the gate's own time zone, so its slots
    compare directly with FIRST_PASS_FROM.

    Returns:
        The slots, ascending.
    """
    slots: set[time] = set()
    for entry in workflow()[True]["schedule"]:
        assert entry["timezone"] == planner.PACIFIC.key
        minute, hour, day, month, weekday = entry["cron"].split()
        assert (day, month, weekday) == ("*", "*", "*")
        slots.update(time(h, m) for h in cron_field(hour, 23) for m in cron_field(minute, 59))
    return sorted(slots)


def slot_offset(slot: time) -> timedelta:
    """Measure a wall clock time from midnight.

    Args:
        slot: The time.

    Returns:
        The duration since midnight.
    """
    return timedelta(hours=slot.hour, minutes=slot.minute)


def test_every_on_time_scheduled_run_can_take_the_first_pass() -> None:
    """No slot falls before FIRST_PASS_FROM, where the gate stops a run that starts on time."""
    slots = scheduled_slots()
    assert slots
    assert [slot for slot in slots if slot < planner.FIRST_PASS_FROM] == []


def test_on_time_scheduled_runs_can_take_a_second_pass_the_same_pacific_day() -> None:
    """Some slot falls SECOND_PASS_GAP or more after a first pass slot, before midnight.

    The gate counts passes per Pacific date, so the second pass must come the same day.
    """
    offsets = [slot_offset(slot) for slot in scheduled_slots()]
    first_offsets = [offset for offset in offsets if offset >= slot_offset(planner.FIRST_PASS_FROM)]
    assert any(
        later - first >= planner.SECOND_PASS_GAP for first in first_offsets for later in offsets
    )


def test_the_gate_picks_both_passes_from_on_time_scheduled_runs() -> None:
    """Runs created exactly at every slot of one Pacific day yield a first and a second pass."""
    day = date(2026, 12, 28)
    created = [
        datetime.combine(day, slot, tzinfo=planner.PACIFIC).astimezone(UTC)
        for slot in scheduled_slots()
    ]
    runs: list[dict[str, object]] = [
        {"id": number, "created_at": moment.isoformat(), "conclusion": None}
        for number, moment in enumerate(created, start=1)
    ]
    roles = [
        planner.gate_decision("schedule", number, moment, runs).role
        for number, moment in enumerate(created, start=1)
    ]
    assert roles.count("first-pass") == 1
    assert roles.count("second-pass") == 1


def test_the_gate_runs_first_and_a_no_go_skips_every_later_job() -> None:
    """Only the gate's pick reaches prepare, and every later job then skips without failing."""
    document = workflow()
    jobs = document["jobs"]
    assert next(iter(jobs)) == "gate"
    gate_job = jobs["gate"]
    assert gate_job["permissions"] == {"actions": "read", "contents": "read"}
    assert gate_job["timeout-minutes"] == GATE_TIMEOUT_MINUTES
    assert gate_job["outputs"] == {"go": "${{ steps.gate.outputs.go }}"}
    step = gate_job["steps"][-1]
    assert step["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "EVENT": "${{ github.event_name }}",
        "REPOSITORY": "${{ github.repository }}",
        "RUN_ID": "${{ github.run_id }}",
    }
    assert "--stage gate" in step["run"]
    assert "GH_TOKEN" not in step["run"]
    assert jobs["prepare"]["needs"] == "gate"
    assert jobs["prepare"]["if"] == "${{ needs.gate.outputs.go == 'true' }}"
    assert "if" in jobs["merge"]
    assert "always()" not in jobs["merge"]["if"]
    assert "needs.prepare.result == 'success'" in jobs["plan"]["if"]
    assert "needs.plan.outputs.mode == 'live'" in jobs["release"]["if"]
    assert document["concurrency"] == {"group": "auto-release", "cancel-in-progress": False}


def test_the_plan_job_reports_held_releases() -> None:
    """The plan step turns the report on."""
    (step,) = [s for s in workflow()["jobs"]["plan"]["steps"] if s.get("id") == "plan"]
    assert "--report" in step["run"].split()


def test_a_hold_or_a_failed_job_fails_the_run() -> None:
    """The last job needs every other one and fails, so the doorbell can raise an alarm."""
    jobs = workflow()["jobs"]
    attention = jobs["attention"]
    assert set(attention["needs"]) == set(jobs) - {"attention"}
    assert attention["name"] == "Release needs attention"
    assert attention["permissions"] == {}
    assert "contains(needs.*.result, 'failure')" in attention["if"]
    assert "needs.plan.outputs.held == 'true'" in attention["if"]
    assert jobs["plan"]["outputs"]["held"] == "${{ steps.plan.outputs.held }}"
    assert attention["steps"][-1]["run"].rstrip().endswith("exit 1")


def test_every_job_is_read_only_bounded_and_pinned() -> None:
    """Jobs read with least privilege, have timeouts, and pin every action to a commit.
    """
    document = workflow()
    assert document["permissions"] == {"contents": "read"}
    assert document["concurrency"]["cancel-in-progress"] is False
    expected = {
        "prepare": {"contents": "read"},
        "merge": {"contents": "read"},
        "plan": {"contents": "read"},
    }
    for name, permissions in expected.items():
        job = document["jobs"][name]
        assert job["permissions"] == permissions
        assert job["timeout-minutes"] <= 15
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"])


def test_the_order_is_merge_before_plan() -> None:
    """Last night's release merges before tonight's is cut, even if the merge job fails."""
    jobs = workflow()["jobs"]
    assert jobs["merge"]["needs"] == "prepare"
    assert jobs["plan"]["needs"] == ["prepare", "merge"]
    assert "!cancelled()" in jobs["plan"]["if"]
    assert jobs["release"]["needs"] == "plan"


def test_the_merge_job_uses_the_release_app_only_in_live_mode() -> None:
    """The App token is minted in the release Environment, scoped to one repository."""
    job = workflow()["jobs"]["merge"]
    assert job["environment"] == "${{ matrix.mode == 'live' && 'release' || '' }}"
    assert job["strategy"]["max-parallel"] == 1
    assert job["strategy"]["fail-fast"] is False
    token = next(step for step in job["steps"] if step.get("id") == "token")
    assert token["if"] == "matrix.mode == 'live'"
    assert token["with"]["repositories"] == "${{ matrix.name }}"
    assert "permission-workflows" not in token["with"]
    assert "permission-administration" not in token["with"]
    assert token["with"]["permission-statuses"] == "write"
    assert token["with"]["permission-checks"] == "read"
    merge_step = job["steps"][-1]
    fallback = {"GH_TOKEN": "${{ steps.token.outputs.token || github.token }}"}
    assert fallback.items() <= merge_step["env"].items()
    assert merge_step["env"]["MODE"] == "${{ matrix.mode }}"
    assert "--stage merge" in merge_step["run"]


def test_live_releases_go_through_the_pinned_release_branch_flow() -> None:
    """Each due repository is handed to release-branch.yml with its sha, title and notes."""
    job = workflow()["jobs"]["release"]
    assert "needs.plan.outputs.mode == 'live'" in job["if"]
    assert "!cancelled()" in job["if"]
    assert job["uses"] == "./.github/workflows/release-branch.yml"
    assert job["with"] == {
        "repository": "${{ matrix.repository }}",
        "sha": "${{ matrix.sha }}",
        "title": "${{ matrix.title }}",
        "supersede": "${{ matrix.supersede }}",
        "notes": "${{ matrix.notes }}",
        "environment": "release",
    }
    assert job["secrets"] == "inherit"
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["max-parallel"] <= 2
    assert job["permissions"] == {
        "contents": "read",
        "checks": "read",
        "pull-requests": "read",
    }


def test_the_readme_documents_the_workflow() -> None:
    """The workflow README has a section for it, marked with the releases that shaped it."""
    text = README.read_text(encoding="utf-8")
    assert "## `auto-release.yml`" in text
    assert "Since 3.73.0 (PLAT-378)" in text
    assert "Since 3.79.0 (PLAT-505)" in text
    assert "Since 3.97.0 (PLAT-505)" in text
    assert "## `auto-release-enrollment.yml`" in text
    assert "Since 3.167.0 (PLAT-894)" in text


def run_reporting_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api: FakeGitHub, *, live: bool
) -> int:
    """Run the plan stage with the not-released report on, live or as a dry run.

    Args:
        tmp_path: The test's directory.
        monkeypatch: The pytest monkeypatch fixture.
        api: The fake GitHub client.
        live: Whether the run is a live scheduled run rather than a dry-run dispatch.

    Returns:
        The stage's exit code.
    """
    config = write_config(tmp_path, [target(REPO), target(OTHER, "CAR-1")])
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    mode = (
        ["--event", "schedule"]
        if live
        else ["--event", "workflow_dispatch", "--dry-run-input", "true"]
    )
    return planner.run(
        [
            "--config",
            str(config),
            *mode,
            "--has-client-id",
            "true",
            "--now",
            NOW.isoformat(),
            "--report",
        ],
        api,
    )


@pytest.mark.parametrize("live", [True, False])
def test_the_report_names_a_repository_with_red_e2e_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    live: bool,  # noqa: FBT001
) -> None:
    """A repository whose only unreleased commit has red e2e is in the log and summary."""
    api = FakeGitHub(
        responses(REPO, unreleased=[], ahead=0)
        | responses(OTHER, unreleased=[DEFAULT_COMMITS[2]])
        | runs(NEW, "e2e (staging)", run_of("failure"), repo=OTHER)
    )

    code = run_reporting_plan(tmp_path, monkeypatch, api, live=live)

    assert code == 0
    assert api.writes == []
    out = capsys.readouterr().out
    assert f"| {OTHER} | no-green-commit |" in out
    assert "`e2e (staging)` is failure" in out
    assert f"| {OTHER} | no-green-commit |" in (tmp_path / "summary").read_text()
    assert step_outputs(tmp_path / "output")["held"] == "false"


@pytest.mark.parametrize(("live", "held"), [(True, "true"), (False, "false")])
def test_a_held_release_is_reported_and_marks_a_live_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    live: bool,  # noqa: FBT001
    held: str,
) -> None:
    """An open release held by its gates is named, and only a live run ends red for it."""
    release = pull(60, "release/2026-12-09-ccccccc", NEW, repo=OTHER)
    gate = {"body": f"{planner.GATE_MARKER}\nheld", "html_url": "https://example.test/c/1"}
    api = FakeGitHub(
        responses(REPO, unreleased=[], ahead=0)
        | responses(OTHER, pulls=[release])
        | green(NEW, OTHER)
        | {f"repos/{OTHER}/issues/60/comments?per_page=100": [gate]}
    )

    run_reporting_plan(tmp_path, monkeypatch, api, live=live)

    row = f"| {OTHER} | held | Release #60: see [its comment](https://example.test/c/1). |"
    assert row in capsys.readouterr().out
    assert step_outputs(tmp_path / "output")["held"] == held


def test_a_release_held_only_for_being_a_draft_does_not_mark_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comment the merger leaves on a draft does not turn the nightly run red."""
    merging = FakeGitHub(merge_bodies(draft=True))
    merge(merging)
    ((_, _, body),) = comments(merging)
    release = pull(60, "release/2026-12-09-ccccccc", NEW, repo=OTHER)
    api = FakeGitHub(
        responses(REPO, unreleased=[], ahead=0)
        | responses(OTHER, pulls=[release])
        | green(NEW, OTHER)
        | {f"repos/{OTHER}/issues/60/comments?per_page=100": [{"body": body}]}
    )

    run_reporting_plan(tmp_path, monkeypatch, api, live=True)

    assert step_outputs(tmp_path / "output")["held"] == "false"


def test_a_release_opened_without_a_gate_comment_is_not_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A release pull request no gate has held yet is still on its way, not held."""
    waiting = pull(60, "release/2026-12-09-ccccccc", NEW, repo=OTHER)
    api = FakeGitHub(
        responses(REPO, unreleased=[], ahead=0)
        | responses(OTHER, pulls=[waiting])
        | green(NEW, OTHER)
        | {f"repos/{OTHER}/issues/60/comments?per_page=100": []}
    )

    run_reporting_plan(tmp_path, monkeypatch, api, live=True)

    assert "released, up to date or on its way" in capsys.readouterr().out
    assert step_outputs(tmp_path / "output")["held"] == "false"


def test_held_releases_that_cannot_be_read_count_as_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The releases still go out, but the run ends red rather than hiding a hold."""
    waiting = pull(60, "release/2026-12-09-ccccccc", NEW, repo=OTHER)
    comments_path = f"repos/{OTHER}/issues/60/comments?per_page=100"
    api = FakeGitHub(
        responses(REPO, unreleased=[], ahead=0)
        | responses(OTHER, pulls=[waiting])
        | green(NEW, OTHER),
        failures={comments_path: planner.ApiError("HTTP 403", status=403, rate_limited=False)},
    )

    code = run_reporting_plan(tmp_path, monkeypatch, api, live=True)

    assert code == 0
    assert "::error::Could not read the held releases" in capsys.readouterr().out
    assert step_outputs(tmp_path / "output")["held"] == "true"


NEWER = "d" * 40
RELEASE_PULL = pull(50, "release/2026-12-09-ccccccc", NEW)


@pytest.mark.parametrize(
    ("e2e", "state"),
    [
        (runs(NEW, "e2e (staging)", run_of("skipped")), "skipped"),
        (runs(NEW, "e2e (staging)", run_of("neutral")), "neutral"),
        (runs(NEW, "e2e (staging)", run_of("cancelled")), "cancelled"),
        (runs(NEW, "Suite (staging) / gate", run_of("success")), "missing"),
        (runs(NEW, "e2e (staging)", run_of("success", app="someone-else")), "missing"),
    ],
)
def test_an_e2e_that_did_not_pass_on_github_actions_leaves_the_commit_behind(
    e2e: dict[str, object], state: str
) -> None:
    """Skipped, neutral, cancelled, missing or another app's e2e (staging) is not green.

    A suite whose gate job passed while every suite job was skipped publishes no
    `e2e (staging)` run at all, so it reads as missing.
    """
    api = FakeGitHub(
        responses(unreleased=[DEFAULT_COMMITS[2]])
        | runs(NEW, "all-checks-passed", run_of("success"))
        | runs(NEW, "webbpulse-terraform", run_of("success", app="webbpulse-terraform"))
        | e2e
    )

    decision = decide(api)

    assert decision.outcome == "no-green-commit"
    (verdict,) = decision.left_behind
    assert verdict.reasons == (f"`e2e (staging)` is {state}",)


def step_outputs(path: Path) -> dict[str, str]:
    """Read a GITHUB_OUTPUT file that may hold heredoc-delimited multi-line values.

    Args:
        path: The file.

    Returns:
        Each name mapped to its value.
    """
    values: dict[str, str] = {}
    lines = iter(path.read_text(encoding="utf-8").splitlines())
    for line in lines:
        heredoc = re.fullmatch(r"([A-Za-z_-]+)<<(\S+)", line)
        if heredoc is None:
            name, value = line.split("=", 1)
            values[name] = value
            continue
        body: list[str] = []
        for inner in lines:
            if inner == heredoc.group(2):
                break
            body.append(inner)
        values[heredoc.group(1)] = "\n".join(body)
    return values


def promote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    api: FakeGitHub,
    *,
    entries: list[object] | None = None,
    mode: str = "live",
    merger: FakeMerger | None = None,
) -> tuple[int, dict[str, str], str]:
    """Run the promote stage for the example repository.

    Args:
        tmp_path: The test's directory.
        monkeypatch: The pytest monkeypatch fixture.
        api: The fake GitHub client.
        entries: The config's repositories; default the example opted in live.
        mode: The run's mode.
        merger: The fake merger; default one bound to api.

    Returns:
        The exit code, the step outputs and the step summary.
    """
    config = write_config(tmp_path, entries or [target(auto_merge=True)])
    output = tmp_path / "promote-output"
    summary = tmp_path / "promote-summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    code = planner.run(
        [
            "--stage",
            "promote",
            "--repository",
            REPO,
            "--mode",
            mode,
            "--config",
            str(config),
            "--now",
            NOW.isoformat(),
        ],
        api,
        merger=merger or FakeMerger(api),
    )
    values = step_outputs(output) if output.exists() else {}
    text = summary.read_text(encoding="utf-8") if summary.exists() else ""
    return code, values, text


def diff(sha: str, *filenames: str) -> dict[str, object]:
    """Serve the compare of main with a commit, listing the files it changes.

    Args:
        sha: The commit compared with main.
        filenames: The changed files; none serves one application file.

    Returns:
        Path mapped to body.
    """
    files = [{"filename": name} for name in filenames or ("app/main.py",)]
    return {f"repos/{REPO}/compare/main...{sha}": {"commits": [], "files": files}}


class PromotingMerger(FakeMerger):
    """Merges the release and moves main up to it, leaving NEWER as the only unreleased commit."""

    def merge(self, repository: str, number: int, head_sha: str) -> None:
        """Merge, close the release and serve the compare and staging log after it.

        Args:
            repository: The repository.
            number: The pull request number.
            head_sha: The judged head.
        """
        super().merge(repository, number, head_sha)
        newest = listed(NEWER, "STUP-4: Change after the release (#14)")
        self.api.bodies |= {
            f"repos/{repository}/pulls?state=open&base=main&per_page=100": [],
            f"repos/{repository}/compare/main...staging": {"ahead_by": 1, "commits": [newest]},
            f"repos/{repository}/commits?sha=staging&per_page=30": [
                newest,
                *reversed(DEFAULT_COMMITS),
            ],
        }


@pytest.mark.parametrize(
    "entries",
    [[target(auto_merge=False)], [target(OTHER, "CAR-1", auto_merge=True)]],
    ids=["auto-merge-off", "not-configured"],
)
def test_promote_on_a_repository_not_enrolled_does_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entries: list[object]
) -> None:
    """A repository with auto_merge off, or absent from the config, is left untouched."""
    api = FakeGitHub({})

    code, values, text = promote(tmp_path, monkeypatch, api, entries=entries)

    assert code == 0
    assert values["result"] == "not-enrolled"
    assert "sha" not in values
    assert text == f"{REPO} is not enrolled in auto-promote.\n"
    assert api.calls == []
    assert api.writes == []


def test_promote_merges_a_green_release_then_makes_the_newer_green_commit_due(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After merging the open release, the same run promotes the newest green commit past it."""
    api = FakeGitHub(
        merge_bodies() | responses(pulls=[RELEASE_PULL]) | green(NEWER) | diff(NEWER)
    )
    merger = PromotingMerger(api)

    code, values, text = promote(tmp_path, monkeypatch, api, merger=merger)

    assert code == 0
    assert merger.merges == [(REPO, 50, NEW)]
    assert values["result"] == "due"
    assert values["mode"] == "live"
    assert values["open"] == "true"
    assert values["merged-sha"].startswith("1111111")
    assert values["sha"] == NEWER
    assert values["title"] == "STUP-960: Release 2026-12-09"
    assert values["supersede"] == "false"
    assert values["notes"].startswith("## Promotion")
    assert "#14 STUP-4: Change after the release" in values["notes"]
    release = json.loads(values["release"])
    assert release["sha"] == NEWER
    assert release["notes"].rstrip("\n") == values["notes"]
    assert "**due**: Merged #50 as 1111111." in text


def test_promote_reports_a_held_release_and_cuts_no_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gate holding the open release is the result, with no merge and no due release."""
    api = FakeGitHub(merge_bodies(state="blocked") | responses(pulls=[RELEASE_PULL]))
    merger = FakeMerger(api)

    code, values, text = promote(tmp_path, monkeypatch, api, merger=merger)

    assert code == 0
    assert merger.merges == []
    assert values["result"] == "held"
    assert values["merged-sha"] == ""
    assert values["open"] == "false"
    assert "sha" not in values
    assert "#50 held by merge-state." in text
    assert "| merge-state | FAIL |" in text


@pytest.mark.parametrize(
    ("check", "attention"),
    [
        ({"status": "in_progress", "conclusion": None}, "false"),
        ({"status": "completed", "conclusion": "failure"}, "true"),
    ],
)
def test_a_held_release_asks_for_attention_only_once_its_checks_finished(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    check: dict[str, object],
    attention: str,
) -> None:
    """A release waiting for a running check is held without calling anyone."""
    api = FakeGitHub(
        merge_bodies()
        | responses(pulls=[RELEASE_PULL])
        | runs(NEW, "e2e (staging)", run_of("success") | check)
    )

    code, values, _ = promote(tmp_path, monkeypatch, api)

    assert code == 0
    assert values["result"] == "held"
    assert values["attention"] == attention
    assert values["draft-hold"] == "false"


@pytest.mark.parametrize(
    ("state", "e2e", "draft_hold", "attention"),
    [
        ("clean", "success", "true", "false"),
        ("blocked", "success", "true", "false"),
        ("clean", "failure", "false", "true"),
        ("dirty", "success", "false", "true"),
    ],
)
def test_a_draft_asks_for_attention_only_when_something_else_holds_it_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    e2e: str,
    draft_hold: str,
    attention: str,
) -> None:
    """A draft alone is a chosen hold; a failing check or a conflict on it still calls someone."""
    api = FakeGitHub(
        merge_bodies(state=state, draft=True)
        | responses(pulls=[RELEASE_PULL])
        | runs(NEW, "e2e (staging)", run_of(e2e))
    )
    merger = FakeMerger(api)

    code, values, _ = promote(tmp_path, monkeypatch, api, merger=merger)

    assert code == 0
    assert merger.merges == []
    assert values["result"] == "held"
    assert values["draft-hold"] == draft_hold
    assert values["attention"] == attention


def test_promote_merges_a_green_release_that_changes_a_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Promote merges a workflow change the Reviewer App approved at its merged head."""
    workflow: list[dict[str, object]] = [
        {"filename": "app/main.py"},
        {"filename": ".github/workflows/ci.yml"},
    ]
    api = FakeGitHub(
        merge_bodies(files=workflow)
        | workflow_commit([review(1, "APPROVED")])
        | {f"repos/{REPO}/commits/{NEW}?per_page=100&page=1": {"files": workflow}}
        | responses(pulls=[RELEASE_PULL])
        | green(NEWER)
        | diff(NEWER, ".github/workflows/deploy.yml")
    )
    merger = PromotingMerger(api)

    code, values, text = promote(tmp_path, monkeypatch, api, merger=merger)

    assert code == 0
    assert merger.merges == [(REPO, 50, NEW)]
    assert values["result"] == "due"
    assert values["open"] == "true"
    assert values["sha"] == NEWER
    assert "hold" not in values
    assert "Every workflow change is approved by webbpulse-reviewer[bot]: #13." in text
    assert "::warning::" not in capsys.readouterr().out


def test_every_status_the_merger_posts_is_the_release_freeze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A status from the repository's token never claims a required check's context."""
    api = FakeGitHub(
        merge_bodies() | responses(pulls=[RELEASE_PULL]) | green(NEWER) | diff(NEWER)
    )

    promote(tmp_path, monkeypatch, api, merger=PromotingMerger(api))

    statuses = [body for _, path, body in api.writes if "/statuses/" in path]
    assert statuses
    assert {body["context"] for body in statuses} == {planner.FREEZE_CONTEXT}
    required = {"all-checks-passed", "e2e (staging)", "Standards / Standards"}
    assert planner.FREEZE_CONTEXT not in required


def test_promote_with_no_green_commit_names_every_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Red e2e on every unreleased commit means no release, with each reason in the summary."""
    bodies = responses()
    for sha in (NEW, MIDDLE, OLD):
        bodies |= green(sha) | runs(sha, "e2e (staging)", run_of("failure"))
    api = FakeGitHub(bodies)

    code, values, text = promote(tmp_path, monkeypatch, api)

    assert code == 0
    assert values["result"] == "no-green-commit"
    assert "sha" not in values
    assert "Left behind: `ccccccc` `e2e (staging)` is failure" in text
    assert "`aaaaaaa` `e2e (staging)` is failure" in text
    assert api.writes == []


def test_promote_releases_again_on_a_day_a_release_already_merged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Promote-on-green ignores the once-a-day rule; the nightly plan stage still honours it."""
    merged = pull(61, "release/2026-12-09-bbbbbbb", MIDDLE) | {"merged_at": "2026-12-09T11:00:00Z"}
    api = FakeGitHub(
        responses(unreleased=[DEFAULT_COMMITS[2]], closed=[merged]) | green(NEW) | diff(NEW)
    )

    code, values, _ = promote(tmp_path, monkeypatch, api)

    assert code == 0
    assert values["result"] == "due"
    assert values["sha"] == NEW

    config = write_config(tmp_path, [target(auto_merge=True)])
    nightly_output = tmp_path / "nightly-output"
    nightly_summary = tmp_path / "nightly-summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(nightly_output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(nightly_summary))
    nightly = planner.run(["--config", str(config), "--now", NOW.isoformat()], api)

    assert nightly == 0
    assert json.loads(outputs(nightly_output)["matrix"]) == []
    text = nightly_summary.read_text(encoding="utf-8")
    assert f"| {REPO} | release-open |" in text
    assert "#61 was already cut today" in text


@pytest.mark.parametrize(
    ("auto_merge", "mode"), [(True, "dry-run"), ("dry-run", "live")], ids=["run", "repository"]
)
def test_a_dry_run_promote_judges_but_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auto_merge: bool | str, mode: str
) -> None:
    """A dry run, by the run's mode or the repository's opt-in, merges and writes nothing."""
    staging = [listed(NEWER, "STUP-4: Change after the release (#14)"), *reversed(DEFAULT_COMMITS)]
    api = FakeGitHub(
        merge_bodies()
        | responses(unreleased=[*DEFAULT_COMMITS, staging[0]], pulls=[RELEASE_PULL])
        | green(NEWER)
        | diff(NEWER)
    )
    merger = FakeMerger(api)

    code, values, text = promote(
        tmp_path,
        monkeypatch,
        api,
        entries=[target(auto_merge=auto_merge)],
        mode=mode,
        merger=merger,
    )

    assert code == 0
    assert values["mode"] == "dry-run"
    assert values["result"] == "due"
    assert values["sha"] == NEWER
    assert values["supersede"] == "true"
    assert "Would merge #50." in text
    assert merger.merges == []
    assert api.writes == []


def test_promote_fails_the_step_when_it_cannot_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An API error is an error result and a failed step; a malformed repository is refused."""
    code, values, text = promote(tmp_path, monkeypatch, FakeGitHub({}))

    assert code == 1
    assert values["result"] == "error"
    assert "returned HTTP 404" in text
    assert "::error::" in capsys.readouterr().out

    refused = planner.run(["--stage", "promote", "--repository", "Example"], FakeGitHub({}))

    assert refused == 1
    assert "::error::--repository must be owner/name" in capsys.readouterr().out


ORG_REPOS = "orgs/WebbPulse/repos?type=public&per_page=100&page=1"


def write_enrollment_config(
    tmp_path: Path,
    entries: list[object],
    excluded: list[object] | None = None,
) -> Path:
    """Write a config file with an excluded list.

    Args:
        tmp_path: A scratch directory.
        entries: The repositories list.
        excluded: The excluded list.

    Returns:
        The config path.
    """
    document: dict[str, object] = {"repositories": entries, "excluded": excluded or []}
    path = tmp_path / "repos.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def product(repo: str, *environments: str, staging_branch: bool = True) -> dict[str, object]:
    """Serve one repository's Environments and, optionally, its staging branch.

    Args:
        repo: The repository.
        *environments: Its Environment names.
        staging_branch: Whether it has a staging branch.

    Returns:
        Path mapped to body for FakeGitHub.
    """
    bodies: dict[str, object] = {
        f"repos/{repo}/environments?per_page=100": {
            "environments": [{"name": name} for name in environments]
        }
    }
    if staging_branch:
        bodies[f"repos/{repo}/branches/staging"] = {"name": "staging"}
    return bodies


def planned(repo: str, branch: str, *workspaces: str) -> dict[str, object]:
    """Serve a branch whose second newest commit has plane checks for some workspaces.

    Args:
        repo: The repository.
        branch: The branch.
        *workspaces: The workspaces that planned on it.

    Returns:
        Path mapped to body for FakeGitHub.
    """
    older, newer = ("d" * 40, "7" * 40) if branch == "main" else ("8" * 40, "6" * 40)
    bodies: dict[str, object] = {
        f"repos/{repo}/commits?sha={branch}&per_page=30": [{"sha": newer}, {"sha": older}]
    }
    for name in workspaces:
        check = f"webbpulse-terraform/{name}"
        bodies |= runs(older, check, run_of("success", app="webbpulse-terraform"), repo=repo)
    forged = "webbpulse-terraform/Typo-production"
    return bodies | runs(newer, forged, run_of("success"), repo=repo)


def promotes(repo: str, uses: str = "WebbPulse/.github/.github/workflows/promote.yml@v3") -> (
    dict[str, object]
):
    """Serve a main branch whose promote.yml uses one workflow, beside a README.

    Args:
        repo: The repository.
        uses: The rest of the `uses:` line.

    Returns:
        Path mapped to body for FakeGitHub.
    """
    root = f"repos/{repo}/contents/.github/workflows"
    text = f"jobs:\n  promote:\n    uses: {uses}\n"
    return {
        f"{root}?ref=main": [{"name": "README.md"}, {"name": "promote.yml"}],
        f"{root}/promote.yml?ref=main": {"content": base64.b64encode(text.encode()).decode()},
    }


def org(*repos: dict[str, object]) -> dict[str, object]:
    """Serve the organization's public repositories.

    Args:
        *repos: The repository objects.

    Returns:
        Path mapped to body for FakeGitHub.
    """
    return {ORG_REPOS: list(repos)}


def listed_repo(repo: str, **flags: bool) -> dict[str, object]:
    """Build one organization repository listing.

    Args:
        repo: The repository.
        **flags: archived, fork or private.

    Returns:
        The listing.
    """
    return {"full_name": repo} | flags


@pytest.mark.parametrize(
    ("excluded", "message"),
    [
        ([{"repository": OTHER}], "needs a reason"),
        ([{"repository": OTHER, "reason": "  "}], "needs a reason"),
        ([{"reason": "why"}], "owner/name"),
        ([{"repository": OTHER, "reason": "a"}, {"repository": OTHER, "reason": "b"}], "twice"),
    ],
)
def test_every_exclusion_needs_a_reason_and_a_repository_listed_once(
    tmp_path: Path, excluded: list[object], message: str
) -> None:
    """An exclusion names one repository once and says why."""
    config = write_enrollment_config(tmp_path, [target(REPO)], excluded)

    with pytest.raises(planner.ConfigError, match=message):
        planner.load_exclusions(config)


def test_the_release_stages_never_read_the_excluded_list(tmp_path: Path) -> None:
    """A configured repository may be excluded, and a bad list cannot stop a release."""
    config = write_enrollment_config(tmp_path, [target(REPO)], [{"repository": REPO}])

    assert [entry["repository"] for entry in planner.load_targets(config)] == [REPO]


def test_an_excluded_configured_repository_is_reported_as_excluded() -> None:
    """Excluding a configured repository hides its findings behind the reason."""
    api = FakeGitHub(org(listed_repo(REPO)) | product(REPO, "staging", "production"))

    found = planner.discover(
        api, "WebbPulse", [target(REPO)], [planner.Exclusion(REPO, "Hands on.")]
    )

    assert found.enrollments == [planner.Enrollment(REPO, "excluded", "Hands on.")]


def test_discovery_judges_every_product_against_the_rule() -> None:
    """Products with both Environments and a staging branch are found, and each is judged."""
    live = planner.Target(
        repository=REPO,
        team="STUP",
        tracking_issue="STUP-960",
        auto_merge="live",
        staging_workspace=STAGING_WORKSPACE,
        production_workspace=PRODUCTION_WORKSPACE,
        plan_allowlist=(),
    )
    typo = live | {"repository": "WebbPulse/Typo", "production_workspace": "Typo-production"}
    pilot = live | {"repository": "WebbPulse/Pilot", "auto_merge": "dry-run"}
    gone = live | {"repository": "WebbPulse/Gone"}
    uncalled = live | {"repository": "WebbPulse/Uncalled"}
    api = FakeGitHub(
        org(
            listed_repo(REPO),
            listed_repo("WebbPulse/Typo"),
            listed_repo("WebbPulse/Pilot"),
            listed_repo("WebbPulse/New"),
            listed_repo("WebbPulse/Kept"),
            listed_repo("WebbPulse/Provider"),
            listed_repo("WebbPulse/Library"),
            listed_repo("WebbPulse/Old", archived=True),
            listed_repo("WebbPulse/Forked", fork=True),
        )
        | product(REPO, "staging", "production")
        | planned(REPO, "main", PRODUCTION_WORKSPACE)
        | planned(REPO, "staging", STAGING_WORKSPACE)
        | promotes(REPO)
        | product("WebbPulse/Uncalled", "staging", "production")
        | planned("WebbPulse/Uncalled", "main", PRODUCTION_WORKSPACE)
        | planned("WebbPulse/Uncalled", "staging", STAGING_WORKSPACE)
        | product("WebbPulse/Typo", "staging", "production")
        | planned("WebbPulse/Typo", "main", "Typo")
        | planned("WebbPulse/Typo", "staging", STAGING_WORKSPACE)
        | product("WebbPulse/Pilot", "staging", "production", "e2e")
        | product("WebbPulse/New", "staging", "production")
        | product("WebbPulse/Kept", "staging", "production")
        | product("WebbPulse/Provider", "staging", "production", staging_branch=False)
        | product("WebbPulse/Library", "publish", "release-tag")
        | product("WebbPulse/Gone", "production", staging_branch=False)
    )

    found = planner.discover(
        api,
        "WebbPulse",
        [live, typo, pilot, gone, uncalled],
        [planner.Exclusion("WebbPulse/Kept", "Released by hand")],
    )

    assert found.discovered == [
        REPO,
        "WebbPulse/Kept",
        "WebbPulse/New",
        "WebbPulse/Pilot",
        "WebbPulse/Typo",
        "WebbPulse/Uncalled",
    ]
    statuses = {line.repository: line.status for line in found.enrollments}
    assert statuses == {
        REPO: "live",
        "WebbPulse/Gone": "missing-environments",
        "WebbPulse/Kept": "excluded",
        "WebbPulse/New": "not-enrolled",
        "WebbPulse/Pilot": "not-live",
        "WebbPulse/Provider": "no-staging-branch",
        "WebbPulse/Typo": "unknown-workspace",
        "WebbPulse/Uncalled": "no-promote-caller",
    }
    details = {line.repository: line.detail for line in found.enrollments}
    assert (
        "`Typo-production` has not planned on the last 30 `main` commits"
        in details["WebbPulse/Typo"]
    )
    assert "no staging Environment and it has no staging branch" in details["WebbPulse/Gone"]
    assert details["WebbPulse/Kept"] == "Released by hand"
    assert not any("Old" in path or "Forked" in path for path in api.calls)
    assert api.writes == []


def test_a_failed_discovery_is_reported() -> None:
    """A read failure discovers nothing and says so."""
    api = FakeGitHub(
        {},
        {ORG_REPOS: planner.ApiError("rate limited", status=403, rate_limited=True)},
    )

    found = planner.discover(api, "WebbPulse", [], [])

    assert found.discovered == []
    ((line),) = found.enrollments
    assert line.status == "discovery-failed"
    assert "rate limited" in line.detail


def enrollments() -> list[object]:
    """Build a report with one line needing attention and one that does not.

    Returns:
        The report lines.
    """
    return [
        planner.Enrollment(REPO, "live", "Configured and merging live."),
        planner.Enrollment(OTHER, "not-enrolled", "Staging | production."),
    ]


def test_the_report_puts_what_needs_attention_first() -> None:
    """The report counts and lists the lines needing attention before the rest."""
    text = planner.enrollment_report(enrollments(), "https://example.test/run")

    assert text.startswith("### Auto-release enrollment (report-only)\n")
    assert "1 product repositories need attention." in text
    assert text.index(OTHER) < text.index(REPO)
    assert "Staging / production." in text
    assert "Judged by [this run](https://example.test/run)." in text


def test_the_enroll_stage_reports_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Enroll summarizes and annotates a product that is missing, and exits 0."""
    config = write_enrollment_config(tmp_path, [target(REPO)])
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    api = FakeGitHub(org(listed_repo(OTHER)) | product(OTHER, "staging", "production"))

    code = planner.run(["--stage", "enroll", "--config", str(config)], api)

    assert code == 0
    text = summary.read_text(encoding="utf-8")
    assert f"| {OTHER} | not-enrolled |" in text
    assert f"::warning::{OTHER} not-enrolled:" in capsys.readouterr().out
    assert api.writes == []


def test_the_shipped_config_excludes_the_products_kept_out_on_purpose() -> None:
    """Omnissiah and the provider are excluded with reasons."""
    config = TOOL / "repos.json"

    excluded = {entry.repository: entry.reason for entry in planner.load_exclusions(config)}

    assert sorted(excluded) == [
        "WebbPulse/Omnissiah",
        "WebbPulse/terraform-provider-webbpulse",
    ]
    assert all(excluded.values())


@pytest.mark.parametrize(
    ("uses", "calls"),
    [
        ("WebbPulse/.github/.github/workflows/promote.yml@v3", True),
        ("'WebbPulse/.github/.github/workflows/promote.yml@v3'", True),
        ("WebbPulse/.github/.github/workflows/promote.yml@v30", False),
        ("WebbPulse/.github/.github/workflows/e2e.yml@v3", False),
        ("other # uses: WebbPulse/.github/.github/workflows/promote.yml@v3", False),
    ],
)
def test_only_a_real_call_to_promote_counts(uses: str, *, calls: bool) -> None:
    """A caller is a `uses:` of promote.yml at v3, not another workflow, tag or comment."""
    assert planner.has_promote_caller(FakeGitHub(promotes(REPO, uses)), REPO) is calls


def test_the_enrollment_workflow_is_read_only_and_has_no_schedule() -> None:
    """The check runs on pushes to main and dispatch, and can write nothing on GitHub."""
    path = WORKFLOW.with_name("auto-release-enrollment.yml")
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    (job,) = workflow["jobs"].values()

    assert workflow[True] == {"push": {"branches": ["main"]}, "workflow_dispatch": None}
    assert workflow["permissions"] == job["permissions"] == {"contents": "read"}
    assert "--stage enroll" in job["steps"][-1]["run"]
    assert "secrets." not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(("rate_limited", "judged"), [(False, True), (True, False)])
def test_one_failed_read_does_not_hide_the_other_products(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    rate_limited: bool,
    judged: bool,
) -> None:
    """Other products are still judged unless rate limited."""
    config = write_enrollment_config(tmp_path, [target(REPO)])
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    error = planner.ApiError("read failed", status=500, rate_limited=rate_limited)
    api = FakeGitHub(
        org(listed_repo(REPO), listed_repo(OTHER)) | product(OTHER, "staging", "production"),
        {f"repos/{REPO}/environments?per_page=100": error},
    )

    code = planner.run(["--stage", "enroll", "--config", str(config)], api)

    text = summary.read_text(encoding="utf-8")
    assert code == 0
    assert f"| {REPO} | discovery-failed | read failed. |" in text
    assert (f"| {OTHER} | not-enrolled |" in text) is judged
