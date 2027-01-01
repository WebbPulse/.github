"""Behaviour of promote-hub.yml: one enrolled product promoted on demand by the Release App."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from test_plat752_signed_in_read_only import evaluate

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "promote-hub.yml"
CONFIG = ROOT / "tools" / "auto-release" / "repos.json"
REPO = "WebbPulse/Example"
HEAD = "a" * 40
PULL = f"repos/{REPO}/pulls/7"
RUNS = f"repos/{REPO}/commits/{HEAD}/check-runs?per_page=100"
OPEN = {"state": "open", "head": {"sha": HEAD}}

GH_STUB = """\
import json
import os
import sys

path = sys.argv[-1]
with open(os.environ["GH_FIXTURE"], encoding="utf-8") as handle:
    answers = json.load(handle)[path]
with open(os.environ["GH_CALLS"], "a+", encoding="utf-8") as handle:
    handle.write(path + "\\n")
    handle.seek(0)
    count = handle.read().splitlines().count(path)
answer = answers[min(count, len(answers)) - 1]
if answer is None:
    sys.exit(1)
sys.stdout.write(json.dumps(answer))
"""


def workflow() -> dict[object, object]:
    """Parse the workflow.

    Returns:
        The workflow document.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def job(name: str) -> dict[str, object]:
    """Return one job.

    Args:
        name: The job id.

    Returns:
        The job mapping.
    """
    jobs = workflow()["jobs"]
    assert isinstance(jobs, dict)
    entry = jobs[name]
    assert isinstance(entry, dict)
    return entry


def steps(name: str) -> list[dict[str, object]]:
    """Return one job's steps.

    Args:
        name: The job id.

    Returns:
        The step mappings.
    """
    entries = job(name)["steps"]
    assert isinstance(entries, list)
    return entries


def script(name: str) -> str:
    """Return the last step's script of one job.

    Args:
        name: The job id.

    Returns:
        The bash script.
    """
    run = steps(name)[-1]["run"]
    assert isinstance(run, str)
    return run


def validate(
    tmp_path: Path, repository: str, *, ref: str = "refs/heads/main", config: Path = CONFIG
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the validation step.

    Args:
        tmp_path: A scratch directory.
        repository: The dispatched input.
        ref: The ref the run is on.
        config: The enrolment file.

    Returns:
        The finished process and the step outputs it wrote.
    """
    output = tmp_path / "output"
    output.touch()
    process = subprocess.run(
        ["bash", "-c", script("validate")],
        env={
            "PATH": os.environ["PATH"],
            "REPOSITORY": repository,
            "RUN_REF": ref,
            "CONFIG": str(config),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return process, output.read_text(encoding="utf-8")


def settle(
    tmp_path: Path, fixture: dict[str, list[object]], polls: int = 6
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the waiting step with a stubbed gh and a sleep that returns at once.

    Args:
        tmp_path: A scratch directory.
        fixture: Each API path mapped to its answers in order; None fails the call.
        polls: The most polls allowed.

    Returns:
        The finished process and the API paths requested.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    stub = tools / "gh.py"
    stub.write_text(GH_STUB, encoding="utf-8")
    commands = {"gh": f'exec "{sys.executable}" "{stub}" "$@"', "sleep": "exit 0"}
    for name, command in commands.items():
        tool = tools / name
        tool.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
        tool.chmod(0o755)
    answers = tmp_path / "fixture.json"
    answers.write_text(json.dumps(fixture), encoding="utf-8")
    calls = tmp_path / "calls"
    calls.touch()
    process = subprocess.run(
        ["bash", "-c", script("settle")],
        env={
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "GH_FIXTURE": str(answers),
            "GH_CALLS": str(calls),
            "REPOSITORY": REPO,
            "NUMBER": "7",
            "MAX_POLLS": str(polls),
            "POLL_SECONDS": "120",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return process, calls.read_text(encoding="utf-8").splitlines()


def runs(*statuses: str) -> list[dict[str, object]]:
    """Build one slurped page of check runs.

    Args:
        *statuses: One status per check run.

    Returns:
        The pages as gh returns them.
    """
    return [{"check_runs": [{"status": status} for status in statuses]}]


def test_the_only_input_is_the_repository() -> None:
    """A caller can name a product and nothing else, never a commit or a ref."""
    triggers = workflow()[True]
    assert isinstance(triggers, dict)
    assert set(triggers) == {"workflow_dispatch"}
    assert set(triggers["workflow_dispatch"]["inputs"]) == {"repository"}
    assert triggers["workflow_dispatch"]["inputs"]["repository"]["required"] is True


def test_every_live_enrolled_repository_is_accepted(tmp_path: Path) -> None:
    """Each repository the real config enrols passes and is handed on."""
    entries = json.loads(CONFIG.read_text(encoding="utf-8"))["repositories"]
    enrolled = [entry["repository"] for entry in entries if entry["auto_merge"] is True]
    assert enrolled
    for index, repository in enumerate(enrolled):
        scratch = tmp_path / str(index)
        scratch.mkdir()
        process, output = validate(scratch, repository)
        assert process.returncode == 0, process.stdout + process.stderr
        name = repository.split("/")[1]
        assert output == f"repository={repository}\nname={name}\n"


@pytest.mark.parametrize(
    "repository",
    [
        "",
        "Standupless",
        "webbpulse/standupless",
        "WebbPulse/Omnissiah",
        "WebbPulse/.github",
        "Other/Standupless",
        "WebbPulse/Standupless,WebbPulse/Flagvane",
        "WebbPulse/Standupless\nWebbPulse/Flagvane",
        'WebbPulse/Standupless" or true',
        "WebbPulse/$(id)",
    ],
)
def test_anything_not_enrolled_is_refused(tmp_path: Path, repository: str) -> None:
    """Unknown, excluded, short, listed and hostile values all fail with no output."""
    process, output = validate(tmp_path, repository)
    assert process.returncode == 1
    assert "::error::" in process.stdout
    assert output == ""


@pytest.mark.parametrize("auto_merge", [False, "dry-run"])
def test_a_repository_not_enrolled_for_live_merges_is_refused(
    tmp_path: Path, auto_merge: object
) -> None:
    """A listed repository still needs auto_merge set to true."""
    config = tmp_path / "repos.json"
    entry = {"repository": REPO, "auto_merge": auto_merge}
    config.write_text(json.dumps({"repositories": [entry]}), encoding="utf-8")
    process, output = validate(tmp_path, REPO, config=config)
    assert process.returncode == 1
    assert output == ""


@pytest.mark.parametrize("content", ["", "{}", "not json"])
def test_an_unreadable_config_fails_closed(tmp_path: Path, content: str) -> None:
    """An empty or broken config enrols nobody."""
    config = tmp_path / "repos.json"
    config.write_text(content, encoding="utf-8")
    process, output = validate(tmp_path, "WebbPulse/Standupless", config=config)
    assert process.returncode == 1
    assert output == ""


def test_a_run_off_main_is_refused(tmp_path: Path) -> None:
    """A dispatch on another branch stops before the key's Environment is reached."""
    process, output = validate(tmp_path, "WebbPulse/Standupless", ref="refs/heads/tw/other")
    assert process.returncode == 1
    assert output == ""


def test_passes_for_one_repository_never_overlap() -> None:
    """Runs queue per repository and are never cancelled while running."""
    assert workflow()["concurrency"] == {
        "group": "${{ format('promote-{0}', inputs.repository) }}",
        "cancel-in-progress": False,
    }


def test_jobs_hold_little_and_are_bounded_and_pinned() -> None:
    """Nothing is granted by default, no job can write, and every action is pinned."""
    document = workflow()
    assert document["permissions"] == {}
    jobs = document["jobs"]
    assert isinstance(jobs, dict)
    for name, entry in jobs.items():
        assert set(entry["permissions"].values()) <= {"read"}, name
        if "uses" in entry:
            continue
        assert entry["timeout-minutes"] <= 60
        for step in entry["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"])


def test_no_script_interpolates_an_expression() -> None:
    """Every value reaches bash through the environment."""
    for name in ("validate", "promote", "settle", "finish"):
        for step in steps(name):
            assert "${{" not in str(step.get("run", ""))


@pytest.mark.parametrize("name", ["promote", "finish"])
def test_each_pass_runs_the_whole_promote_stage(name: str) -> None:
    """Both passes mint a token for the one repository and run the same gated stage."""
    entry = job(name)
    assert entry["environment"] == "release"
    needs = entry["needs"]
    assert needs == "validate" or (isinstance(needs, list) and "validate" in needs)
    token = next(step for step in steps(name) if step.get("id") == "token")
    assert token["with"] == {
        "client-id": "${{ vars.RELEASE_APP_CLIENT_ID }}",
        "private-key": "${{ secrets.RELEASE_APP_PRIVATE_KEY }}",
        "owner": "${{ github.repository_owner }}",
        "repositories": "${{ needs.validate.outputs.name }}",
        "permission-contents": "write",
        "permission-pull-requests": "write",
        "permission-statuses": "write",
        "permission-checks": "read",
    }
    stage = steps(name)[-1]
    assert stage["env"] == {
        "GH_TOKEN": "${{ steps.token.outputs.token }}",
        "REPOSITORY": "${{ needs.validate.outputs.repository }}",
    }
    assert script(name).split() == [
        "set",
        "-euo",
        "pipefail",
        "python",
        "-I",
        "tools/auto-release/auto_release.py",
        "\\",
        "--stage",
        "promote",
        "\\",
        "--mode",
        "live",
        "\\",
        "--repository",
        '"$REPOSITORY"',
    ]


def test_the_second_pass_is_handed_nothing_from_the_first() -> None:
    """The finishing pass takes only the validated name, so it re-reads all state."""
    assert job("finish")["needs"] == ["validate", "settle"]
    assert steps("finish") == steps("promote")


def test_a_due_release_goes_through_release_branch() -> None:
    """The release is opened by the shared flow, only when the stage says it is due."""
    entry = job("release")
    condition = "needs.promote.outputs.open == 'true' && needs.promote.outputs.mode == 'live'"
    assert entry["if"] == f"${{{{ {condition} }}}}"
    assert entry["uses"] == "./.github/workflows/release-branch.yml"
    assert entry["with"] == {
        "repository": "${{ needs.validate.outputs.repository }}",
        "sha": "${{ needs.promote.outputs.sha }}",
        "title": "${{ needs.promote.outputs.title }}",
        "supersede": "${{ needs.promote.outputs.supersede == 'true' }}",
        "notes": "${{ needs.promote.outputs.notes }}",
        "environment": "release",
    }


def test_the_wait_holds_no_app_token_and_ends_before_its_job_does() -> None:
    """The wait reads with the workflow's own token and stops itself inside the timeout."""
    entry = job("settle")
    assert "environment" not in entry
    (step,) = steps("settle")
    env = step["env"]
    assert isinstance(env, dict)
    assert env["GH_TOKEN"] == "${{ github.token }}"
    timeout = entry["timeout-minutes"]
    assert isinstance(timeout, int)
    assert int(env["POLL_SECONDS"]) >= 120
    assert int(env["MAX_POLLS"]) * int(env["POLL_SECONDS"]) < timeout * 60


def test_the_wait_ends_after_two_quiet_polls(tmp_path: Path) -> None:
    """One quiet poll is not enough, since the pull request's own checks register late."""
    process, calls = settle(
        tmp_path,
        {
            PULL: [OPEN],
            RUNS: [
                runs("completed"),
                runs("completed", "in_progress"),
                runs("completed", "completed"),
            ],
        },
    )
    assert process.returncode == 0
    assert calls.count(RUNS) == 4
    assert "::warning::" not in process.stdout


def test_the_wait_ends_when_the_pull_request_closes(tmp_path: Path) -> None:
    """A release someone else merged or closed needs no more waiting."""
    process, calls = settle(tmp_path, {PULL: [{**OPEN, "state": "closed"}], RUNS: [runs()]})
    assert process.returncode == 0
    assert calls == [PULL]


def test_the_wait_is_bounded(tmp_path: Path) -> None:
    """Checks that never finish end the wait with a warning and the gates decide."""
    process, calls = settle(tmp_path, {PULL: [OPEN], RUNS: [runs("queued")]}, polls=3)
    assert process.returncode == 0
    assert calls.count(RUNS) == 3
    assert "::warning::" in process.stdout


def test_a_failed_read_is_not_a_quiet_poll(tmp_path: Path) -> None:
    """An API error resets the count instead of ending the wait or the job."""
    process, calls = settle(
        tmp_path,
        {PULL: [OPEN], RUNS: [runs("completed"), None, runs("completed")]},
    )
    assert process.returncode == 0
    assert calls.count(RUNS) == 4


def test_a_hold_or_a_failed_job_fails_the_run() -> None:
    """The last job needs every other one and fails, so the doorbell can raise an alarm."""
    jobs = workflow()["jobs"]
    assert isinstance(jobs, dict)
    attention = job("attention")
    assert attention["name"] == "Release needs attention"
    assert attention["permissions"] == {}
    needs = attention["needs"]
    assert isinstance(needs, list)
    assert set(needs) == set(jobs) - {"attention"}
    condition = str(attention["if"])
    assert "contains(needs.*.result, 'failure')" in condition
    assert "needs.finish.outputs.result == 'held'" in condition
    assert "needs.promote.outputs.attention == 'true'" in condition
    outputs = job("promote")["outputs"]
    assert isinstance(outputs, dict)
    assert outputs["attention"] == "${{ steps.stage.outputs.attention }}"
    assert "${{" not in script("attention")
    assert script("attention").rstrip().endswith("exit 1")


@pytest.mark.parametrize(
    ("context", "alarms"),
    [
        ({"needs.finish.outputs.result": "held", "needs.finish.outputs.draft-hold": "true"}, False),
        ({"needs.finish.outputs.result": "held", "needs.finish.outputs.draft-hold": "false"}, True),
        ({"needs.finish.outputs.result": "held"}, True),
        ({"needs.finish.outputs.result": "merged"}, False),
        ({"needs.finish.result": "skipped", "needs.promote.outputs.attention": "true"}, True),
        ({"needs.finish.result": "skipped", "needs.promote.outputs.attention": "false"}, False),
        ({"needs.finish.outputs.draft-hold": "true", "job-failed": "true"}, True),
    ],
)
def test_only_a_draft_hold_ends_the_run_without_an_alarm(
    context: dict[str, str],
    alarms: bool,  # noqa: FBT001
) -> None:
    """The alarm job skips a release held only for being a draft, and no other hold or failure."""
    condition = (
        str(job("attention")["if"])
        .replace("!cancelled()", "always()")
        .replace("contains(needs.*.result, 'failure')", "job-failed")
    )
    outputs = job("finish")["outputs"]
    assert isinstance(outputs, dict)

    assert bool(evaluate(condition, context)) is alarms
    assert outputs["draft-hold"] == "${{ steps.stage.outputs.draft-hold }}"
