"""Behaviour of promote.yml: key-free promotion of green staging through GITHUB_TOKEN."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "promote.yml"
README = ROOT / ".github" / "workflows" / "README.md"
REPO = "WebbPulse/Example"
MERGED = "d" * 40
DISPATCH = "POST repos/WebbPulse/Example/actions/workflows/{name}/dispatches"
RUNS = "GET repos/WebbPulse/Example/actions/workflows/{name}/runs"
MAIN = "GET repos/WebbPulse/Example/commits/main"


class Answer(TypedDict, total=False):
    """One stubbed gh answer.

    Attributes:
        fail: Whether the call exits non-zero.
        body: The JSON written to stdout.
    """

    fail: bool
    body: object


Fixture = dict[str, list[Answer]]

GH_STUB = """\
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["GH_FIXTURE"], encoding="utf-8") as handle:
    fixture = json.load(handle)
with open(os.environ["GH_STATE"], encoding="utf-8") as handle:
    state = json.load(handle)
if args[:2] == ["run", "watch"]:
    key = "WATCH " + args[2]
    payload = None
else:
    method = args[args.index("--method") + 1] if "--method" in args else "GET"
    payload = None
    if "--input" in args:
        with open(args[args.index("--input") + 1], encoding="utf-8") as handle:
            payload = json.load(handle)
    key = method + " " + args[1]
state["calls"].append({"key": key, "payload": payload})
count = sum(1 for call in state["calls"] if call["key"] == key)
with open(os.environ["GH_STATE"], "w", encoding="utf-8") as handle:
    json.dump(state, handle)
matches = [prefix for prefix in fixture if key.startswith(prefix)]
if not matches:
    sys.stderr.write("gh: Not Found (HTTP 404)\\n")
    sys.exit(1)
answers = fixture[max(matches, key=len)]
answer = answers[min(count, len(answers)) - 1]
if answer.get("fail"):
    sys.stderr.write("gh: failed\\n")
    sys.exit(1)
sys.stdout.write(json.dumps(answer.get("body", {})))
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
    """Return one job of the workflow.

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
    """Return the steps of one job.

    Args:
        name: The job id.

    Returns:
        The step mappings.
    """
    entries = job(name)["steps"]
    assert isinstance(entries, list)
    return entries


@dataclass
class Result:
    """A finished step script and what it did.

    Attributes:
        process: The finished bash process.
        summary: What it wrote to the step summary.
        calls: Each gh call as its key with its JSON payload.
    """

    process: subprocess.CompletedProcess[str]
    summary: str
    calls: list[dict[str, object]]

    @property
    def log(self) -> str:
        """Return stdout and stderr together.

        Returns:
            The combined output.
        """
        return self.process.stdout + self.process.stderr

    def requested(self) -> list[str]:
        """Return the gh call keys in order.

        Returns:
            One key per call.
        """
        return [str(call["key"]) for call in self.calls]


def run_script(tmp_path: Path, script: str, fixture: Fixture, **env: str) -> Result:
    """Run a step script with a stubbed gh and a sleep that returns at once.

    Args:
        tmp_path: A scratch directory.
        script: The step's run script.
        fixture: Call key prefixes mapped to the answers served, one per repeat call.
        **env: Step environment variables.

    Returns:
        The finished script.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    stub = tools / "gh.py"
    stub.write_text(GH_STUB, encoding="utf-8")
    wrapper = tools / "gh"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)
    sleeper = tools / "sleep"
    sleeper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleeper.chmod(0o755)
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"calls": []}), encoding="utf-8")
    summary = tmp_path / "summary"
    summary.write_text("", encoding="utf-8")
    process = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "GH_FIXTURE": str(fixture_path),
            "GH_STATE": str(state_path),
            "GITHUB_STEP_SUMMARY": str(summary),
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    calls = json.loads(state_path.read_text(encoding="utf-8"))["calls"]
    return Result(process, summary.read_text(encoding="utf-8"), calls)


def production(tmp_path: Path, fixture: Fixture, **env: str) -> Result:
    """Run the production step with the defaults a Site caller passes.

    Args:
        tmp_path: A scratch directory.
        fixture: The gh answers.
        **env: Overrides of the step environment.

    Returns:
        The finished step.
    """
    script = steps("production")[0]["run"]
    assert isinstance(script, str)
    defaults = {
        "REPOSITORY": REPO,
        "MERGED_SHA": MERGED,
        "PRODUCTION_WORKFLOWS": "deploy-site.yml\n",
        "E2E_WORKFLOW": "e2e.yml",
        "PRODUCTION_BRANCH": "main",
        "SERVER_URL": "https://github.com",
    }
    return run_script(tmp_path, script, fixture, **(defaults | env))


def dispatched(run_id: int) -> Answer:
    """Answer a dispatch with its run details.

    Args:
        run_id: The run the dispatch started.

    Returns:
        The answer.
    """
    return {"body": {"workflow_run_id": run_id}}


def released(extra: Fixture | None = None) -> Fixture:
    """Build the answers for a merged release whose deploy and e2e dispatch succeed.

    Args:
        extra: Answers that replace or add to the defaults, keyed by call prefix.

    Returns:
        The fixture.
    """
    base: Fixture = {
        MAIN: [{"body": {"sha": MERGED}}],
        DISPATCH.format(name="deploy-site.yml"): [dispatched(11)],
        "WATCH 11": [{}],
        DISPATCH.format(name="e2e.yml"): [dispatched(12)],
    }
    return base | (extra or {})


def test_the_workflow_grants_nothing_by_default_and_each_job_least_privilege() -> None:
    """Only the jobs that write ask for write, and the workflow itself grants nothing."""
    assert workflow()["permissions"] == {}
    assert job("promote")["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "checks": "read",
        "statuses": "write",
    }
    assert job("release")["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "checks": "read",
    }
    assert job("production")["permissions"] == {"actions": "write", "contents": "read"}


def test_runs_one_at_a_time_per_repository_and_every_job_is_bounded() -> None:
    """Two promotions of one repository never overlap, and no job runs unbounded."""
    concurrency = workflow()["concurrency"]
    assert concurrency == {
        "group": "${{ format('promote-{0}', github.repository) }}",
        "cancel-in-progress": False,
    }
    for name in ("promote", "release", "production"):
        assert isinstance(job(name)["timeout-minutes"], int)


def test_only_tooling_is_checked_out_without_credentials() -> None:
    """No job checks out product code, and the tooling checkout keeps no token."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "pull_request_target" not in text
    for name in ("promote", "release", "production"):
        for entry in steps(name):
            uses = entry.get("uses")
            if isinstance(uses, str) and uses.startswith("actions/checkout@"):
                options = entry["with"]
                assert isinstance(options, dict)
                assert options["repository"] == "WebbPulse/.github"
                assert options["persist-credentials"] is False


def test_every_input_has_a_description() -> None:
    """Callers can read what every input does."""
    trigger = workflow()[True]
    assert isinstance(trigger, dict)
    inputs = trigger["workflow_call"]["inputs"]
    assert set(inputs) == {"production-workflows", "e2e-workflow", "dry-run"}
    assert all(entry["description"] for entry in inputs.values())


def test_the_deploy_follows_the_merged_sha_not_the_verdict() -> None:
    """A pass that merged and then found the next release due still deploys."""
    condition = job("production")["if"]
    assert isinstance(condition, str)
    assert "needs.promote.outputs.merged-sha != ''" in condition
    assert "result" not in condition
    assert "!inputs.dry-run" in condition
    assert job("production")["needs"] == "promote"


def test_a_release_opens_only_when_the_stage_says_open_and_live() -> None:
    """A repository repos.json keeps in dry-run, or a dry-run call, opens nothing."""
    condition = job("release")["if"]
    assert isinstance(condition, str)
    assert "needs.promote.outputs.open == 'true'" in condition
    assert "needs.promote.outputs.mode == 'live'" in condition
    assert "!inputs.dry-run" in condition


def test_the_release_pull_request_is_opened_with_github_token() -> None:
    """The shared release script runs on GITHUB_TOKEN, no App key and no Environment."""
    assert "environment" not in job("release")
    for entry in steps("release"):
        if entry.get("id") in {"resolve", "open"}:
            env = entry["env"]
            assert isinstance(env, dict)
            assert env["GH_TOKEN"] == "${{ github.token }}"
            assert "release_branch.sh" in str(env["RELEASE_SCRIPT"])


def test_the_stage_runs_dry_when_the_caller_asks() -> None:
    """The dry-run input reaches the stage as its mode."""
    stage = next(entry for entry in steps("promote") if entry.get("id") == "stage")
    env = stage["env"]
    assert isinstance(env, dict)
    assert env["MODE"] == "${{ inputs.dry-run && 'dry-run' || 'live' }}"
    assert env["GH_TOKEN"] == "${{ github.token }}"
    assert "--stage promote" in str(stage["run"])


def test_a_merged_release_deploys_then_dispatches_e2e_with_its_sha(
    tmp_path: Path,
) -> None:
    """The deploy is dispatched on main and waited on before e2e gets the merged sha."""
    result = production(tmp_path, released())
    assert result.process.returncode == 0, result.log
    assert result.requested() == [
        MAIN,
        DISPATCH.format(name="deploy-site.yml"),
        "WATCH 11",
        DISPATCH.format(name="e2e.yml"),
    ]
    assert result.calls[1]["payload"] == {"ref": "main", "return_run_details": True}
    assert result.calls[3]["payload"] == {
        "ref": "main",
        "inputs": {"sha": MERGED},
        "return_run_details": True,
    }
    assert "actions/runs/11" in result.summary
    assert "actions/runs/12" in result.summary


def test_each_production_workflow_finishes_before_the_next_starts(
    tmp_path: Path,
) -> None:
    """Several deploys run in the order given, each waited on in turn."""
    fixture = released(
        {
            DISPATCH.format(name="deploy-api.yml"): [dispatched(21)],
            "WATCH 21": [{}],
        }
    )
    result = production(
        tmp_path,
        fixture,
        PRODUCTION_WORKFLOWS="deploy-api.yml\n  deploy-site.yml  \n\n",
    )
    assert result.process.returncode == 0, result.log
    assert result.requested()[1:5] == [
        DISPATCH.format(name="deploy-api.yml"),
        "WATCH 21",
        DISPATCH.format(name="deploy-site.yml"),
        "WATCH 11",
    ]


def test_a_failed_deploy_is_red_and_e2e_is_never_dispatched(tmp_path: Path) -> None:
    """E2E would test the old build, so a failed deploy stops the pass."""
    result = production(tmp_path, released({"WATCH 11": [{"fail": True}]}))
    assert result.process.returncode == 1
    assert "::error::deploy-site.yml did not succeed" in result.log
    assert DISPATCH.format(name="e2e.yml") not in result.requested()


def test_a_flaky_dispatch_is_retried(tmp_path: Path) -> None:
    """A dispatch that fails twice and then succeeds still deploys."""
    fixture = released(
        {
            DISPATCH.format(name="deploy-site.yml"): [
                {"fail": True},
                {"fail": True},
                dispatched(11),
            ]
        }
    )
    result = production(tmp_path, fixture)
    assert result.process.returncode == 0, result.log
    assert result.requested().count(DISPATCH.format(name="deploy-site.yml")) == 3


def test_a_dispatch_that_fails_three_times_is_red_and_named(tmp_path: Path) -> None:
    """After three attempts the job fails naming the workflow it could not start."""
    fixture = released({DISPATCH.format(name="deploy-site.yml"): [{"fail": True}]})
    result = production(tmp_path, fixture)
    assert result.process.returncode == 1
    assert result.requested().count(DISPATCH.format(name="deploy-site.yml")) == 3
    assert (
        "::error::Dispatching deploy-site.yml on main failed three times" in result.log
    )
    assert "Dispatching deploy-site.yml" in result.summary


def test_a_failed_e2e_dispatch_is_red(tmp_path: Path) -> None:
    """Production deployed but unverified is still a failure."""
    fixture = released({DISPATCH.format(name="e2e.yml"): [{"fail": True}]})
    result = production(tmp_path, fixture)
    assert result.process.returncode == 1
    assert "::error::Dispatching e2e.yml with sha" in result.log


def test_without_run_details_the_newest_dispatched_run_is_watched(
    tmp_path: Path,
) -> None:
    """A dispatch that returns no run id falls back to the runs list."""
    fixture = released(
        {
            DISPATCH.format(name="deploy-site.yml"): [{}],
            RUNS.format(name="deploy-site.yml"): [
                {"body": {"workflow_runs": []}},
                {
                    "body": {
                        "workflow_runs": [
                            {"id": 30, "created_at": "2026-12-27T10:00:00Z"},
                            {"id": 31, "created_at": "2026-12-27T10:00:05Z"},
                        ]
                    }
                },
            ],
            "WATCH 31": [{}],
        }
    )
    result = production(tmp_path, fixture)
    assert result.process.returncode == 0, result.log
    assert "WATCH 31" in result.requested()
    assert "event=workflow_dispatch&branch=main" in result.requested()[2]


def test_a_rerun_after_main_moved_on_dispatches_nothing(tmp_path: Path) -> None:
    """Re-running an old pass never redeploys over a newer release."""
    result = production(tmp_path, released({MAIN: [{"body": {"sha": "e" * 40}}]}))
    assert result.process.returncode == 0, result.log
    assert result.requested() == [MAIN]
    assert "has moved on" in result.summary


def test_an_unsafe_workflow_name_is_refused_before_any_call(tmp_path: Path) -> None:
    """A workflow name cannot smuggle a path into the dispatch URL."""
    result = production(tmp_path, released(), PRODUCTION_WORKFLOWS="../x.yml")
    assert result.process.returncode == 1
    assert result.requested() == []


def test_no_production_workflow_is_refused(tmp_path: Path) -> None:
    """A merge that nothing would deploy is red, not silently green."""
    result = production(tmp_path, released(), PRODUCTION_WORKFLOWS="\n")
    assert result.process.returncode == 1
    assert "would never deploy" in result.log


def summarise(tmp_path: Path, **env: str) -> Result:
    """Run the promote job's summary step.

    Args:
        tmp_path: A scratch directory.
        **env: The stage outputs and inputs.

    Returns:
        The finished step.
    """
    entry = next(
        item for item in steps("promote") if item.get("name") == "Summarise the outcome"
    )
    script = entry["run"]
    assert isinstance(script, str)
    defaults = {
        "RESULT": "",
        "MODE": "live",
        "DRY_RUN": "false",
        "MERGED_SHA": "",
        "HOLD": "",
        "SHA": "",
        "TITLE": "",
        "SUPERSEDE": "",
        "PRODUCTION_WORKFLOWS": "deploy-site.yml",
        "E2E_WORKFLOW": "e2e.yml",
    }
    return run_script(tmp_path, script, {}, **(defaults | env))


def test_every_non_release_states_its_reason(tmp_path: Path) -> None:
    """Each verdict that promotes nothing says why in the summary."""
    for index, result in enumerate(
        ("held", "up-to-date", "release-open", "no-green-commit", "not-enrolled")
    ):
        scratch = tmp_path / str(index)
        scratch.mkdir()
        outcome = summarise(scratch, RESULT=result)
        assert outcome.process.returncode == 0, outcome.log
        assert "Not promoted: " in outcome.summary, result


def test_a_workflow_hold_names_the_gate_and_the_opened_release(tmp_path: Path) -> None:
    """A release held by workflow-changes says it is opened for an orchestrator merge."""
    outcome = summarise(tmp_path, RESULT="held", HOLD="workflow-changes", SHA="c" * 40)
    assert outcome.process.returncode == 0, outcome.log
    assert "held by `workflow-changes`" in outcome.summary
    assert "opened for an orchestrator merge" in outcome.summary


def test_an_error_verdict_is_red(tmp_path: Path) -> None:
    """The stage's error verdict fails the job."""
    outcome = summarise(tmp_path, RESULT="error")
    assert outcome.process.returncode == 1
    assert "Not promoted" in outcome.summary


def test_a_merge_followed_by_a_due_release_reports_both(tmp_path: Path) -> None:
    """A pass that merged and found the next release due says so in one line."""
    outcome = summarise(
        tmp_path, RESULT="due", MERGED_SHA=MERGED, SHA="f" * 40, TITLE="PLAT-1: Release"
    )
    assert outcome.process.returncode == 0, outcome.log
    assert MERGED in outcome.summary
    assert "f" * 40 in outcome.summary


def test_a_dry_run_says_what_it_would_do(tmp_path: Path) -> None:
    """A dry run names the release it would open and the workflows it would dispatch."""
    outcome = summarise(
        tmp_path, RESULT="due", DRY_RUN="true", MERGED_SHA=MERGED, SHA="f" * 40
    )
    assert "Dry run, nothing written or dispatched." in outcome.summary
    assert "Would open the release pull request" in outcome.summary
    assert "Would dispatch deploy-site.yml on main, then e2e.yml" in outcome.summary


def test_the_readme_documents_the_caller() -> None:
    """The workflows README lists promote.yml and its caller permissions."""
    text = README.read_text(encoding="utf-8")
    assert "## `promote.yml`" in text
    assert "WebbPulse/.github/.github/workflows/promote.yml@v3" in text
