"""Page captures are taken beside the suite and compared where no pull request code runs (PLAT-1131)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
REVIEW: dict[str, Any] = yaml.safe_load((WORKFLOWS / "visual-review.yml").read_text(encoding="utf-8"))
JOB: dict[str, Any] = REVIEW["jobs"]["visual-review"]
E2E_STEPS: list[dict[str, Any]] = yaml.safe_load((WORKFLOWS / "e2e-local.yml").read_text(encoding="utf-8"))["jobs"][
    "e2e-local"
]["steps"]
MARKER = "<!-- webbpulse-visual-review -->"


def step(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    """Return the one step with this name.

    Args:
        steps: A job's steps.
        name: The step's name.

    Returns:
        The step.
    """
    (found,) = [candidate for candidate in steps if candidate.get("name") == name]
    return found


def run_step(name: str, tmp_path: Path, answers: dict[str, str], **env: str) -> tuple[str, str]:
    """Run one of the review job's scripts against a stand-in `gh`.

    Args:
        name: The step's name.
        tmp_path: The test's directory.
        answers: What `gh` prints for each method, GET for a plain read.
        env: The step's variables.

    Returns:
        The step's output file, and every `gh` command line.
    """
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for method, answer in answers.items():
        (tmp_path / method).write_text(answer, encoding="utf-8")
    fake = binaries / "gh"
    fake.write_text(
        f"""#!/usr/bin/env bash
echo "$*" >> "{tmp_path}/calls"
method=GET query=
while [ $# -gt 0 ]; do
  case "$1" in -X) method="$2"; shift ;; --jq) query="$2"; shift ;; esac
  shift
done
[ -f "{tmp_path}/$method" ] || exit 0
if [ -n "$query" ]; then jq -r "$query" "{tmp_path}/$method"; else cat "{tmp_path}/$method"; fi
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    (tmp_path / "calls").touch()
    output, summary = tmp_path / "output", tmp_path / "summary"
    output.touch()
    subprocess.run(
        ["bash", "-c", step(JOB["steps"], name)["run"]],
        check=True,
        env={
            "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "WebbPulse/Example",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
            **env,
        },
    )
    return output.read_text(encoding="utf-8"), (tmp_path / "calls").read_text(encoding="utf-8")


def artifact(run: int, created: str, **changes: Any) -> dict[str, Any]:
    """One baseline as the artifacts API lists it."""
    source = {"id": run, "head_branch": "staging", "head_repository_id": 1, "repository_id": 1}
    source |= {key: value for key, value in changes.items() if key in source}
    return {
        "name": "visual-baseline",
        "expired": changes.get("expired", False),
        "created_at": created,
        "workflow_run": source,
    }


def test_the_review_job_has_only_the_permissions_it_uses() -> None:
    """It reads artifacts and writes one comment, and the workflow's default is read-only."""
    assert REVIEW["permissions"] == {"contents": "read"}
    assert JOB["permissions"] == {"actions": "read", "contents": "read", "pull-requests": "write"}


def test_the_review_job_skips_forks_and_drafts() -> None:
    """A fork's read-only token could not comment, and a draft is not ready to review."""
    condition = JOB["if"]
    assert "github.event.pull_request.head.repo.full_name == github.repository" in condition
    assert "!github.event.pull_request.draft" in condition


def test_the_review_job_never_checks_out_or_runs_the_callers_code() -> None:
    """Its token can write, so the only code it runs comes from this repository."""
    checkouts = [item for item in JOB["steps"] if str(item.get("uses", "")).startswith("actions/checkout@")]
    assert [item["with"]["repository"] for item in checkouts] == ["WebbPulse/.github"]
    assert checkouts[0]["with"]["persist-credentials"] is False
    local = [item["uses"] for item in JOB["steps"] if str(item.get("uses", "")).startswith("./")]
    assert all(action.startswith("./.visual-review-tooling/") for action in local)
    assert "secrets" not in json.dumps(REVIEW["jobs"])


def test_only_the_steps_that_call_github_get_the_token() -> None:
    """The step that decodes images made by a pull request has no token."""
    holders = [item["name"] for item in JOB["steps"] if "github.token" in json.dumps(item)]
    assert holders == [
        "Find the base branch's latest captures",
        "Download the base branch's captures",
        "Write the summary and update the pull request comment",
    ]


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_the_newest_usable_baseline_wins(tmp_path: Path) -> None:
    """Another branch, a fork's branch of the same name and an expired artifact are passed over."""
    listed = [
        artifact(1, "2027-01-01T00:00:00Z"),
        artifact(2, "2027-01-02T00:00:00Z"),
        artifact(3, "2027-01-03T00:00:00Z", head_branch="tw/other"),
        artifact(4, "2027-01-04T00:00:00Z", head_repository_id=9),
        artifact(5, "2027-01-05T00:00:00Z", expired=True),
    ]

    output, _ = run_step(
        "Find the base branch's latest captures",
        tmp_path,
        {"GET": json.dumps({"artifacts": listed})},
        BASE_BRANCH="staging",
    )

    assert output == "run-id=2\n"


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_no_baseline_is_not_an_error(tmp_path: Path) -> None:
    """The first pull request after adoption has nothing to compare with."""
    output, _ = run_step(
        "Find the base branch's latest captures", tmp_path, {"GET": '{"artifacts": []}'}, BASE_BRANCH="staging"
    )
    assert output == "run-id=\n"


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
@pytest.mark.parametrize(
    ("author", "attention", "expected"),
    [
        ("github-actions[bot]", "false", "-X PATCH repos/WebbPulse/Example/issues/comments/7"),
        ("someone", "true", "-X POST repos/WebbPulse/Example/issues/5/comments"),
        ("someone", "false", None),
    ],
)
def test_the_comment_is_updated_in_place_or_posted_only_when_needed(
    tmp_path: Path, author: str, attention: str, expected: str | None
) -> None:
    """Its own comment is edited, a person's copy of the marker is ignored, and a quiet result stays quiet."""
    comment = tmp_path / "comment.md"
    comment.write_text(f"{MARKER}\nbody\n", encoding="utf-8")
    comments = [{"id": 7, "user": {"login": author}, "body": f"{MARKER}\nold"}]

    _, calls = run_step(
        "Write the summary and update the pull request comment",
        tmp_path,
        {"GET": json.dumps(comments)},
        COMMENT=str(comment),
        ATTENTION=attention,
        PULL_REQUEST="5",
    )

    writes = [line for line in calls.splitlines() if "-X" in line]
    assert len(writes) == (1 if expected else 0)
    assert expected is None or expected in writes[0]
    assert (tmp_path / "summary").read_text(encoding="utf-8").startswith(MARKER)


def test_capturing_pages_follows_a_passing_suite_and_never_fails_the_job() -> None:
    """A capture problem is reported by the review, and a slow one is cut off."""
    names = [item.get("name") for item in E2E_STEPS]
    capture = step(E2E_STEPS, "Capture the pages for visual review")
    assert names.index("Run the suite") < names.index("Capture the pages for visual review")
    assert "inputs.visual-review" in capture["if"]
    assert "steps.suite.outcome == 'success'" in capture["if"]
    assert "github.event.pull_request.draft != true" in capture["if"]
    assert capture["continue-on-error"] is True
    assert capture["timeout-minutes"] <= 6


def test_captures_go_through_the_scan_and_expire() -> None:
    """A baseline outlives the gaps between merges, and a pull request's raw captures last a day."""
    upload = step(E2E_STEPS, "Upload the page captures")
    assert upload["uses"].endswith("/actions/scanned-upload")
    assert upload["continue-on-error"] is True
    assert upload["with"]["retention-days"] == "${{ github.event_name == 'pull_request' && 1 || 30 }}"
    assert "'visual-captures' || 'visual-baseline'" in upload["with"]["name"]
