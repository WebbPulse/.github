"""Behaviour of auto-release.yml and the planner behind it, tools/auto-release."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from datetime import UTC, datetime, timedelta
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
NOW = datetime(2026, 12, 9, 20, 0, tzinfo=UTC)
CHECK_QUERY = "check-runs?check_name=e2e%20%28staging%29&filter=all&per_page=100"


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
    """Serves canned API bodies by exact path and records each request.

    Attributes:
        bodies: Path mapped to the body served.
        failures: Path mapped to the ApiError raised instead.
        calls: Each requested path in order.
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
        if path not in self.bodies:
            message = f"GET {path} returned HTTP 404"
            raise planner.ApiError(message, status=404, rate_limited=False)
        return self.bodies[path]


def commit(sha: str, hours_ago: float) -> dict[str, object]:
    """Build one commit as the compare API lists it.

    Args:
        sha: The commit sha.
        hours_ago: How long before NOW it was committed.

    Returns:
        The commit mapping.
    """
    date = (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"sha": sha, "commit": {"committer": {"date": date}}}


def run_of(
    conclusion: str | None,
    *,
    started: str = "2026-12-09T10:00:00Z",
    run_id: int = 1,
    app: str = "github-actions",
) -> dict[str, object]:
    """Build one check run.

    Args:
        conclusion: The conclusion, or None for a run in progress.
        started: When it started.
        run_id: The run id, the tie breaker.
        app: The publishing app's slug.

    Returns:
        The check run mapping.
    """
    return {
        "id": run_id,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "started_at": started,
        "app": {"slug": app},
    }


def pull(number: int, ref: str, repo: str = REPO) -> dict[str, object]:
    """Build one open pull request into main.

    Args:
        number: The pull request number.
        ref: The head branch.
        repo: The head repository.

    Returns:
        The pull request mapping.
    """
    return {"number": number, "head": {"ref": ref, "repo": {"full_name": repo}}}


def responses(
    repo: str = REPO,
    *,
    unreleased: list[dict[str, object]] | None = None,
    ahead: int | None = None,
    pulls: list[dict[str, object]] | None = None,
    staging: list[str] | None = None,
    runs: dict[str, list[dict[str, object]]] | None = None,
) -> dict[str, object]:
    """Build the API bodies for one repository.

    Args:
        repo: The repository.
        unreleased: The commits main lacks, oldest first; default three, the oldest 20h old.
        ahead: The compare ahead_by; default the number of unreleased commits.
        pulls: The open pull requests into main.
        staging: The staging commits newest first; default the unreleased ones newest first.
        runs: Each commit's e2e (staging) runs; default none.

    Returns:
        Path mapped to body.
    """
    if unreleased is None:
        unreleased = [commit(OLD, 20), commit(MIDDLE, 10), commit(NEW, 1)]
    if staging is None:
        staging = [str(entry["sha"]) for entry in reversed(unreleased)]
    bodies: dict[str, object] = {
        f"repos/{repo}/compare/main...staging": {
            "ahead_by": len(unreleased) if ahead is None else ahead,
            "commits": unreleased,
        },
        f"repos/{repo}/pulls?state=open&base=main&per_page=100": pulls or [],
        f"repos/{repo}/commits?sha=staging&per_page=30": [{"sha": sha} for sha in staging],
    }
    for sha in staging:
        bodies[f"repos/{repo}/commits/{sha}/{CHECK_QUERY}"] = {
            "check_runs": (runs or {}).get(sha, [])
        }
    return bodies


def target(repo: str = REPO, issue: str = "STUP-960") -> dict[str, str]:
    """Build one configured repository.

    Args:
        repo: The repository.
        issue: Its tracking issue.

    Returns:
        The target mapping.
    """
    return {"repository": repo, "team": issue.split("-", maxsplit=1)[0], "tracking_issue": issue}


SETTINGS = planner.Settings(timedelta(hours=12), 30)


def decide(api: FakeGitHub, repo: str = REPO) -> Any:  # noqa: ANN401
    """Plan one repository at NOW with the default settings.

    Args:
        api: The fake API.
        repo: The repository.

    Returns:
        The decision.
    """
    return planner.plan_repository(api, target(repo), NOW, SETTINGS)


def test_a_repository_with_nothing_unreleased_is_up_to_date() -> None:
    """Main already has staging, so one compare call settles it."""
    api = FakeGitHub(responses(unreleased=[], ahead=0))

    decision = decide(api)

    assert decision.outcome == "up-to-date"
    assert api.calls == [f"repos/{REPO}/compare/main...staging"]


def test_staging_ahead_for_under_12_hours_is_not_due() -> None:
    """The oldest unreleased commit decides, and a young one stops before any other call."""
    api = FakeGitHub(responses(unreleased=[commit(MIDDLE, 11.5), commit(NEW, 1)]))

    decision = decide(api)

    assert decision.outcome == "not-due"
    assert "11.5h, under 12.0h" in decision.detail
    assert len(api.calls) == 1


def test_a_due_release_takes_the_newest_staging_commit_whose_e2e_passed() -> None:
    """Pending, failed and other apps' runs are skipped; the title carries the tracking key."""
    api = FakeGitHub(
        responses(
            runs={
                NEW: [run_of(None), run_of("success", app="someone-else", run_id=2)],
                MIDDLE: [run_of("success")],
                OLD: [run_of("success")],
            }
        )
    )

    decision = decide(api)

    assert decision.outcome == "due"
    assert decision.sha == MIDDLE
    assert decision.title == "STUP-960: Release 2026-12-09"
    assert f"repos/{REPO}/commits/{OLD}/{CHECK_QUERY}" not in api.calls


def test_the_newest_check_run_decides_not_any_green_one() -> None:
    """A rerun that failed after a green run makes the commit not green."""
    api = FakeGitHub(
        responses(
            runs={
                NEW: [
                    run_of("success", started="2026-12-09T10:00:00Z", run_id=1),
                    run_of("failure", started="2026-12-09T11:00:00Z", run_id=2),
                ],
                MIDDLE: [run_of("success")],
            }
        )
    )

    assert decide(api).sha == MIDDLE


@pytest.mark.parametrize("ref", ["release/2026-12-08-aaaaaaa", "staging"])
def test_a_repository_with_an_open_release_pull_request_is_skipped(ref: str) -> None:
    """An open release/* or staging pull request into main means no second one."""
    api = FakeGitHub(responses(pulls=[pull(41, ref)], runs={NEW: [run_of("success")]}))

    decision = decide(api)

    assert decision.outcome == "release-open"
    assert "#41" in decision.detail
    assert not any("check-runs" in call for call in api.calls)


def test_a_release_branch_from_a_fork_does_not_count_as_open() -> None:
    """Only a head branch in the repository itself is a release."""
    api = FakeGitHub(
        responses(
            pulls=[pull(7, "release/x", repo="someone/Example"), pull(8, "feature/y")],
            runs={NEW: [run_of("success")]},
        )
    )

    assert decide(api).outcome == "due"


def test_the_search_stops_at_the_first_commit_main_already_has() -> None:
    """A green commit main already carries is never released, and is not even checked."""
    api = FakeGitHub(
        responses(
            unreleased=[commit(NEW, 20)],
            staging=[NEW, RELEASED],
            runs={NEW: [run_of("failure")], RELEASED: [run_of("success")]},
        )
    )

    decision = decide(api)

    assert decision.outcome == "no-green-commit"
    assert f"repos/{REPO}/commits/{RELEASED}/{CHECK_QUERY}" not in api.calls


def test_an_incomplete_compare_keeps_searching_past_listed_commits() -> None:
    """When main lacks more commits than compare listed, unlisted ones may still be released."""
    api = FakeGitHub(
        responses(
            unreleased=[commit(OLD, 30)],
            ahead=400,
            staging=[NEW, OLD],
            runs={NEW: [run_of("success")]},
        )
    )

    decision = decide(api)

    assert decision.outcome == "due"
    assert decision.sha == NEW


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
    bodies = responses(REPO) | responses(OTHER, runs={NEW: [run_of("success")]})
    api = FakeGitHub(bodies, {f"repos/{REPO}/compare/main...staging": broken})

    decisions = planner.plan(api, [target(REPO), target(OTHER, "CAR-1")], NOW, SETTINGS)

    assert [decision.outcome for decision in decisions] == ["error", "due"]
    assert planner.matrix(decisions) == [
        {"repository": OTHER, "sha": NEW, "title": "CAR-1: Release 2026-12-09"}
    ]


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
    """A dispatch lists by default; a schedule opens only once the App's client id is set."""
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
    ],
)
def test_a_malformed_config_is_refused(tmp_path: Path, entries: list[object], message: str) -> None:
    """Every entry needs owner/name and a tracking issue in its own team."""
    with pytest.raises(planner.ConfigError, match=message):
        planner.load_targets(write_config(tmp_path, entries))


def test_the_shipped_config_covers_the_ten_products() -> None:
    """Each product repository maps to a standing tracking issue in its own team."""
    targets = planner.load_targets(TOOL / "repos.json")
    assert sorted(entry["repository"].split("/")[1] for entry in targets) == sorted(
        [
            "Standupless",
            "CarModPicker",
            "WebbPulse-Portfolio",
            "WebbPulse-Site",
            "WebbPulse-Terraform",
            "Omnissiah",
            "Flagvane",
            "Watchlamp",
            "Waxtrail",
            "Spanwake",
        ]
    )
    assert all(entry["repository"].startswith("WebbPulse/") for entry in targets)


def test_repositories_are_selected_by_name_or_full_name() -> None:
    """The dispatch filter takes short or full names and keeps config order."""
    targets = [target(REPO), target(OTHER, "CAR-1")]

    selected = planner.select_targets(targets, f"Other, {REPO}")

    assert [entry["repository"] for entry in selected] == [REPO, OTHER]
    assert planner.select_targets(targets, "") == targets
    with pytest.raises(planner.ConfigError, match="Missing is not in"):
        planner.select_targets(targets, "Missing")


def test_a_dry_run_writes_the_matrix_and_lists_what_would_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run writes its mode and matrix and a summary naming each would-be pull request."""
    config = write_config(tmp_path, [target(REPO), target(OTHER, "CAR-1")])
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    api = FakeGitHub(
        responses(REPO, runs={NEW: [run_of("success")]})
        | responses(OTHER, unreleased=[commit(NEW, 2)])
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
    lines = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert lines["mode"] == "dry-run"
    assert json.loads(lines["matrix"]) == [
        {"repository": REPO, "sha": NEW, "title": "STUP-960: Release 2026-12-09"}
    ]
    text = summary.read_text(encoding="utf-8")
    assert "Would open (dry run): `STUP-960: Release 2026-12-09` at `ccccccc`" in text
    assert f"| {OTHER} | not-due |" in text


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


@pytest.mark.parametrize("argv", [["--search-depth", "0"], ["--threshold-hours", "-1"]])
def test_out_of_range_settings_are_refused(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """A bad depth or threshold fails before any API call."""
    api = FakeGitHub({})

    assert planner.run(argv, api) == 1
    assert "::error::" in capsys.readouterr().out
    assert api.calls == []


def workflow() -> dict[Any, Any]:
    """Parse auto-release.yml.

    Returns:
        The workflow document.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_the_workflow_runs_daily_and_dispatches_as_a_dry_run_by_default() -> None:
    """A schedule runs it once a day; a dispatch defaults to listing only."""
    triggers = workflow()[True]
    assert len(triggers["schedule"]) == 1
    minute, hour, *rest = triggers["schedule"][0]["cron"].split()
    assert minute.isdigit()
    assert hour.isdigit()
    assert rest == ["*", "*", "*"]
    assert triggers["workflow_dispatch"]["inputs"]["dry-run"]["default"] is True


def test_the_plan_job_only_reads_and_is_bounded() -> None:
    """The planner reads with the default token, never cancels a run, and has a timeout."""
    document = workflow()
    assert document["permissions"] == {"contents": "read"}
    assert document["concurrency"]["cancel-in-progress"] is False
    job = document["jobs"]["plan"]
    assert job["permissions"] == {"contents": "read"}
    assert job["timeout-minutes"] <= 15
    plan_step = next(step for step in job["steps"] if step.get("id") == "plan")
    assert {"GH_TOKEN": "${{ github.token }}"}.items() <= plan_step["env"].items()
    assert plan_step["env"]["HAS_CLIENT_ID"] == "${{ vars.RELEASE_APP_CLIENT_ID != '' }}"
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"])


def test_live_releases_go_through_the_pinned_release_branch_flow() -> None:
    """Each due repository is handed to release-branch.yml with its sha and title."""
    job = workflow()["jobs"]["release"]
    assert "needs.plan.outputs.mode == 'live'" in job["if"]
    assert "!cancelled()" in job["if"]
    assert job["uses"] == "./.github/workflows/release-branch.yml"
    assert job["with"] == {
        "repository": "${{ matrix.repository }}",
        "sha": "${{ matrix.sha }}",
        "title": "${{ matrix.title }}",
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
    """The workflow README has a section for it, marked with the release that added it."""
    text = README.read_text(encoding="utf-8")
    assert "## `auto-release.yml`" in text
    assert "Since 3.73.0 (PLAT-378)" in text
