"""Behaviour of release-branch.yml: picking the commit and opening the pinned release."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "release-branch.yml"
README = ROOT / ".github" / "workflows" / "README.md"
SCRIPT = ROOT / "tools" / "release-branch" / "release_branch.sh"
REPO = "WebbPulse/Example"
SHA = "c" * 40
OLDER = "b" * 40
OLDEST = "a" * 40
CHECKS = "GET repos/WebbPulse/Example/commits/{sha}/check-runs"
STAGING_COMPARE = "GET repos/WebbPulse/Example/compare/staging...{sha}"
MAIN_COMPARE = "GET repos/WebbPulse/Example/compare/main...{sha}"
COMMITS = "GET repos/WebbPulse/Example/commits?sha=staging"
PULLS = "GET repos/WebbPulse/Example/pulls?state=open&base=main"
MATCHING_REFS = "GET repos/WebbPulse/Example/git/matching-refs/heads/"
BRANCH_REF = "refs/heads/release/2026-12-09-ccccccc"

GH_STUB = """\
import json
import os
import sys

args = sys.argv[1:]
url = args[1]
method = "GET"
payload = None
if "--method" in args:
    method = args[args.index("--method") + 1]
if "--input" in args:
    with open(args[args.index("--input") + 1], encoding="utf-8") as handle:
        payload = json.load(handle)
key = method + " " + url
with open(os.environ["GH_FIXTURE"], encoding="utf-8") as handle:
    fixture = json.load(handle)
with open(os.environ["GH_STATE"], encoding="utf-8") as handle:
    state = json.load(handle)
state["calls"].append({"key": key, "payload": payload})
with open(os.environ["GH_STATE"], "w", encoding="utf-8") as handle:
    json.dump(state, handle)
matches = [prefix for prefix in fixture if key.startswith(prefix)]
if not matches:
    sys.stdout.write(json.dumps({"message": "Not Found", "status": "404"}))
    sys.stderr.write("gh: Not Found (HTTP 404)\\n")
    sys.exit(1)
body = fixture[max(matches, key=len)]
if isinstance(body, dict) and "http_error" in body:
    sys.stdout.write(json.dumps({"message": body["http_error"]}))
    sys.stderr.write("gh: " + body["http_error"] + "\\n")
    sys.exit(1)
sys.stdout.write(json.dumps(body))
"""


def step(step_id: str) -> dict[str, object]:
    """Return one step of the release job.

    Args:
        step_id: The step's id.

    Returns:
        The step mapping.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = document["jobs"]["release"]["steps"]
    return next(entry for entry in steps if entry.get("id") == step_id)


def check_run(
    conclusion: str | None,
    *,
    started: str = "2026-12-09T10:00:00Z",
    run_id: int = 1,
    app: str = "github-actions",
) -> dict[str, object]:
    """Build one check run as the check runs API returns it.

    Args:
        conclusion: The conclusion, or None for a run still in progress.
        started: When the run started.
        run_id: The check run id, the tie breaker within one second.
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


def checks(*runs: dict[str, object]) -> dict[str, object]:
    """Wrap check runs in a listing.

    Args:
        *runs: The check runs.

    Returns:
        The listing body.
    """
    return {"total_count": len(runs), "check_runs": list(runs)}


def pull(number: int, ref: str, sha: str, repo: str = REPO) -> dict[str, object]:
    """Build one open pull request as the pulls API returns it.

    Args:
        number: The pull request number.
        ref: The head branch.
        sha: The head commit.
        repo: The head repository's full name.

    Returns:
        The pull request mapping.
    """
    return {
        "number": number,
        "head": {"ref": ref, "sha": sha, "repo": {"full_name": repo}},
    }


@dataclass
class Result:
    """A finished step script and what it did.

    Attributes:
        process: The finished bash process.
        outputs: The step outputs it wrote.
        calls: Each API request as `METHOD path` with its JSON payload.
    """

    process: subprocess.CompletedProcess[str]
    outputs: dict[str, str]
    calls: list[dict[str, object]]

    @property
    def log(self) -> str:
        """Return stdout and stderr together.

        Returns:
            The combined output.
        """
        return self.process.stdout + self.process.stderr

    def requested(self) -> list[str]:
        """Return the requested API keys in order.

        Returns:
            One `METHOD path` entry per request.
        """
        return [str(call["key"]) for call in self.calls]


def run_step(
    tmp_path: Path, step_id: str, fixture: dict[str, object], **env: str
) -> Result:
    """Run one step's script with a stubbed gh.

    Args:
        tmp_path: A scratch directory.
        step_id: Which step to run.
        fixture: `METHOD path` prefixes mapped to the body served; the longest prefix wins.
        **env: Step environment variables.

    Returns:
        The finished step.
    """
    tools = tmp_path / "bin"
    tools.mkdir()
    script = tools / "gh.py"
    script.write_text(GH_STUB, encoding="utf-8")
    wrapper = tools / "gh"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"calls": []}), encoding="utf-8")
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")

    run = step(step_id)["run"]
    assert isinstance(run, str)
    environment = {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "GH_FIXTURE": str(fixture_path),
        "GH_STATE": str(state_path),
        "GITHUB_OUTPUT": str(output),
        "REPOSITORY": REPO,
        "OWNER": "WebbPulse",
        "STAGING_BRANCH": "staging",
        "PRODUCTION_BRANCH": "main",
        "CHECK_NAME": "e2e (staging)",
        "RELEASE_SCRIPT": str(SCRIPT),
        **env,
    }
    process = subprocess.run(
        ["bash", "-c", run],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    outputs: dict[str, str] = {}
    for line in output.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        outputs[name] = value
    calls = json.loads(state_path.read_text(encoding="utf-8"))["calls"]
    return Result(process, outputs, calls)


def resolve(tmp_path: Path, fixture: dict[str, object], **env: str) -> Result:
    """Run the resolve step with the workflow's defaults.

    Args:
        tmp_path: A scratch directory.
        fixture: The API responses.
        **env: Overrides of the step environment.

    Returns:
        The finished step.
    """
    defaults = {
        "INPUT_SHA": "",
        "CHECK_APP": "github-actions",
        "SEARCH_DEPTH": "30",
        "SUPERSEDE": "false",
    }
    return run_step(tmp_path, "resolve", fixture, **(defaults | env))


def green(
    sha: str = SHA, *, ahead: int = 3, pulls: list[object] | None = None
) -> dict[str, object]:
    """Build the responses for a staging commit that passed and is ahead of main.

    Args:
        sha: The commit.
        ahead: How many commits main lacks.
        pulls: The open pull requests into main.

    Returns:
        The fixture.
    """
    return {
        STAGING_COMPARE.format(sha=sha): {"status": "behind"},
        CHECKS.format(sha=sha): checks(check_run("success")),
        MAIN_COMPARE.format(sha=sha): {"ahead_by": ahead},
        PULLS: pulls or [],
    }


def test_an_explicit_green_staging_sha_is_released(tmp_path: Path) -> None:
    """A staging commit whose e2e passed gets a dated release branch named for its short sha."""
    result = resolve(tmp_path, green(), INPUT_SHA=SHA)

    assert result.process.returncode == 0, result.log
    assert result.outputs["result"] == "release"
    assert result.outputs["sha"] == SHA
    assert re.fullmatch(r"release/\d{4}-\d{2}-\d{2}-ccccccc", result.outputs["branch"])
    assert result.outputs["ahead"] == "3"
    assert result.outputs["superseded"] == "[]"
    assert result.outputs["repository-name"] == "Example"


def test_a_sha_not_on_staging_is_refused(tmp_path: Path) -> None:
    """A commit staging does not carry is refused before its checks are read."""
    fixture = green() | {STAGING_COMPARE.format(sha=SHA): {"status": "diverged"}}

    result = resolve(tmp_path, fixture, INPUT_SHA=SHA)

    assert result.process.returncode == 1
    assert "is not on staging" in result.log
    assert not any("check-runs" in key for key in result.requested())


def test_the_newest_check_run_decides_not_any_green_one(tmp_path: Path) -> None:
    """An older green run does not outvote a newer failed run of the same check."""
    fixture = green() | {
        CHECKS.format(sha=SHA): checks(
            check_run("success", started="2026-12-09T10:00:00Z", run_id=1),
            check_run("failure", started="2026-12-09T11:00:00Z", run_id=2),
        )
    }

    result = resolve(tmp_path, fixture, INPUT_SHA=SHA)

    assert result.process.returncode == 1
    assert "is 'failure', not success" in result.log


def test_a_missing_check_blocks_an_explicit_sha(tmp_path: Path) -> None:
    """A commit with no e2e run at all is not released."""
    fixture = green() | {CHECKS.format(sha=SHA): checks()}

    result = resolve(tmp_path, fixture, INPUT_SHA=SHA)

    assert result.process.returncode == 1
    assert "is 'missing', not success" in result.log


@pytest.mark.parametrize("value", ["staging", "c" * 7, "C" * 40])
def test_a_sha_that_is_not_a_full_commit_is_refused_before_any_call(
    tmp_path: Path, value: str
) -> None:
    """Branch names, short shas and uppercase shas are refused without touching the API."""
    result = resolve(tmp_path, green(), INPUT_SHA=value)

    assert result.process.returncode == 1
    assert "full 40 character" in result.log
    assert result.calls == []


def test_an_empty_sha_picks_the_newest_staging_commit_whose_check_passed(
    tmp_path: Path,
) -> None:
    """A scheduled run skips pending commits and other apps' runs and stops at the first green one."""
    fixture = {
        COMMITS: [{"sha": SHA}, {"sha": OLDER}, {"sha": OLDEST}],
        CHECKS.format(sha=SHA): checks(
            check_run(None), check_run("success", app="someone-else", run_id=9)
        ),
        CHECKS.format(sha=OLDER): checks(check_run("success")),
        CHECKS.format(sha=OLDEST): checks(check_run("success")),
        MAIN_COMPARE.format(sha=OLDER): {"ahead_by": 2},
        PULLS: [],
    }

    result = resolve(tmp_path, fixture)

    assert result.process.returncode == 0, result.log
    assert result.outputs["sha"] == OLDER
    assert result.outputs["result"] == "release"
    assert CHECKS.format(sha=OLDEST) not in result.requested()


def test_an_empty_sha_fails_when_no_recent_commit_passed(tmp_path: Path) -> None:
    """A scheduled run with no green commit in range fails loudly."""
    fixture = {
        COMMITS: [{"sha": SHA}],
        CHECKS.format(sha=SHA): checks(check_run("failure")),
    }

    result = resolve(tmp_path, fixture)

    assert result.process.returncode == 1
    assert "nothing safe to release" in result.log


def test_a_commit_main_already_has_is_nothing_to_release(tmp_path: Path) -> None:
    """A commit main already contains ends the run without opening anything."""
    result = resolve(tmp_path, green(ahead=0), INPUT_SHA=SHA)

    assert result.process.returncode == 0, result.log
    assert result.outputs["result"] == "nothing-to-release"
    assert PULLS not in result.requested()


def test_an_open_release_is_left_alone_by_default(tmp_path: Path) -> None:
    """An open release keeps validating its pinned commit; a new run reports it instead."""
    fixture = green(pulls=[pull(41, "release/2026-12-08-bbbbbbb", OLDER)])

    result = resolve(tmp_path, fixture, INPUT_SHA=SHA)

    assert result.process.returncode == 0, result.log
    assert result.outputs["result"] == "existing"
    assert result.outputs["pull-request"] == "41"
    assert result.outputs["branch"] == "release/2026-12-08-bbbbbbb"


def test_supersede_replaces_an_open_release_for_an_older_commit(tmp_path: Path) -> None:
    """Supersede marks the older release for closing and ignores non-release pull requests."""
    fixture = green(
        pulls=[
            pull(41, "release/2026-12-08-bbbbbbb", OLDER),
            pull(42, "tw/feature", OLDEST),
        ]
    )

    result = resolve(tmp_path, fixture, INPUT_SHA=SHA, SUPERSEDE="true")

    assert result.process.returncode == 0, result.log
    assert result.outputs["result"] == "release"
    assert json.loads(result.outputs["superseded"]) == [
        {"number": 41, "ref": "release/2026-12-08-bbbbbbb", "sha": OLDER}
    ]


def test_supersede_keeps_an_open_release_of_the_same_commit(tmp_path: Path) -> None:
    """Supersede never closes a release of the very commit it would open."""
    fixture = green(pulls=[pull(41, "release/2026-12-09-ccccccc", SHA)])

    result = resolve(tmp_path, fixture, INPUT_SHA=SHA, SUPERSEDE="true")

    assert result.outputs["result"] == "existing"
    assert result.outputs["pull-request"] == "41"


def test_a_release_branch_from_a_fork_is_not_treated_as_a_release(
    tmp_path: Path,
) -> None:
    """A fork's release/* head is neither reported nor closed."""
    fixture = green(
        pulls=[pull(41, "release/2026-12-08-bbbbbbb", OLDER, repo="someone/Example")]
    )

    result = resolve(tmp_path, fixture, INPUT_SHA=SHA)

    assert result.outputs["result"] == "release"
    assert result.outputs["superseded"] == "[]"


def test_an_open_staging_pull_request_is_warned_about(tmp_path: Path) -> None:
    """A leftover staging to main pull request draws a warning."""
    fixture = green(pulls=[pull(1018, "staging", SHA)])

    result = resolve(tmp_path, fixture, INPUT_SHA=SHA)

    assert result.outputs["result"] == "release"
    assert "::warning::A staging to main pull request is still open" in result.log


def open_fixture(**extra: object) -> dict[str, object]:
    """Build the responses the open step reads and writes.

    Args:
        **extra: Responses to add, keyed by `METHOD path` prefix.

    Returns:
        The fixture.
    """
    return {
        MATCHING_REFS: [],
        "POST repos/WebbPulse/Example/git/refs": {
            "ref": "refs/heads/release/2026-12-09-ccccccc"
        },
        MAIN_COMPARE.format(sha=SHA): {
            "ahead_by": 2,
            "commits": [
                {"sha": OLDER, "commit": {"message": "STUP-1: Older change\n\nBody"}},
                {"sha": SHA, "commit": {"message": "STUP-2: Newer change"}},
            ],
        },
        "POST repos/WebbPulse/Example/pulls": {
            "number": 50,
            "html_url": "https://github.com/WebbPulse/Example/pull/50",
        },
        "POST repos/WebbPulse/Example/issues/": {},
        "PATCH repos/WebbPulse/Example/pulls/": {},
        "DELETE repos/WebbPulse/Example/git/refs/heads/": {},
        **extra,
    }


def open_release(tmp_path: Path, fixture: dict[str, object], **env: str) -> Result:
    """Run the open step for the commit SHA on a fresh branch.

    Args:
        tmp_path: A scratch directory.
        fixture: The API responses.
        **env: Overrides of the step environment.

    Returns:
        The finished step.
    """
    defaults = {
        "SHA": SHA,
        "BRANCH": "release/2026-12-09-ccccccc",
        "AHEAD": "2",
        "RELEASE_DATE": "2026-12-09",
        "SUPERSEDED": "[]",
        "INPUT_TITLE": "",
        "INPUT_NOTES": "",
        "RUN_URL": "https://github.com/WebbPulse/Example/actions/runs/1",
    }
    return run_step(tmp_path, "open", fixture, **(defaults | env))


def test_open_pins_a_branch_at_the_sha_and_opens_the_pull_request(
    tmp_path: Path,
) -> None:
    """The branch is created at the sha and the pull request lists commits newest first."""
    result = open_release(tmp_path, open_fixture())

    assert result.process.returncode == 0, result.log
    ref = next(
        call
        for call in result.calls
        if call["key"] == "POST repos/WebbPulse/Example/git/refs"
    )
    assert ref["payload"] == {
        "ref": "refs/heads/release/2026-12-09-ccccccc",
        "sha": SHA,
    }
    created = next(
        call
        for call in result.calls
        if call["key"] == "POST repos/WebbPulse/Example/pulls"
    )
    payload = created["payload"]
    assert isinstance(payload, dict)
    assert payload["head"] == "release/2026-12-09-ccccccc"
    assert payload["base"] == "main"
    assert payload["title"] == "Release 2026-12-09 at ccccccc"
    assert payload["body"].index("ccccccc STUP-2: Newer change") < payload[
        "body"
    ].index("bbbbbbb STUP-1: Older change")
    assert "merge commit" in payload["body"]
    assert result.outputs == {
        "result": "opened",
        "branch": "release/2026-12-09-ccccccc",
        "pull-request": "50",
    }


def test_open_uses_the_caller_title(tmp_path: Path) -> None:
    """A caller title replaces the default."""
    result = open_release(
        tmp_path, open_fixture(), INPUT_TITLE="Release 2026-12-09: attachments"
    )

    created = next(
        call
        for call in result.calls
        if call["key"] == "POST repos/WebbPulse/Example/pulls"
    )
    assert created["payload"]["title"] == "Release 2026-12-09: attachments"


def test_open_appends_the_caller_notes(tmp_path: Path) -> None:
    """Caller notes, such as the promotion and left-behind lists, end the body verbatim."""
    notes = (
        "## Left behind (1)\n\n- `ddddddd` STUP-3: Newest: `e2e (staging)` is failure."
    )
    result = open_release(tmp_path, open_fixture(), INPUT_NOTES=notes)

    created = next(
        call
        for call in result.calls
        if call["key"] == "POST repos/WebbPulse/Example/pulls"
    )
    body = created["payload"]["body"]
    assert body.rstrip("\n").endswith(notes)
    assert body.index("## Commits (2)") < body.index("## Left behind (1)")


def test_open_without_notes_adds_nothing(tmp_path: Path) -> None:
    """With no notes the body ends at the commit list."""
    result = open_release(tmp_path, open_fixture())

    created = next(
        call
        for call in result.calls
        if call["key"] == "POST repos/WebbPulse/Example/pulls"
    )
    body = created["payload"]["body"]
    assert body.rstrip("\n").endswith("bbbbbbb STUP-1: Older change")


def test_open_reuses_a_branch_already_at_the_sha(tmp_path: Path) -> None:
    """A rerun reuses a branch that already points at the sha."""
    fixture = open_fixture(
        **{MATCHING_REFS: [{"ref": BRANCH_REF, "object": {"sha": SHA}}]}
    )

    result = open_release(tmp_path, fixture)

    assert result.process.returncode == 0, result.log
    assert "POST repos/WebbPulse/Example/git/refs" not in result.requested()
    assert result.outputs["pull-request"] == "50"


def test_open_refuses_to_move_a_release_branch(tmp_path: Path) -> None:
    """A release branch at another commit is never moved or reused."""
    fixture = open_fixture(
        **{MATCHING_REFS: [{"ref": BRANCH_REF, "object": {"sha": OLDER}}]}
    )

    result = open_release(tmp_path, fixture)

    assert result.process.returncode == 1
    assert "A release branch never moves" in result.log
    assert not any(key.startswith("POST") for key in result.requested())


def test_open_creates_a_branch_the_lookup_reports_missing(tmp_path: Path) -> None:
    """A missing branch is created, never read as one that already exists at `null`.

    gh writes a 404's JSON body to stdout, so parsing a failed single-ref lookup used to
    yield the string `null` and fail every nightly release (PLAT-504).
    """
    result = open_release(tmp_path, open_fixture())

    assert result.process.returncode == 0, result.log
    assert "already exists at null" not in result.log
    assert "POST repos/WebbPulse/Example/git/refs" in result.requested()


def test_open_ignores_a_branch_that_only_shares_the_prefix(tmp_path: Path) -> None:
    """A longer branch name the prefix lookup also returns is not the release branch."""
    fixture = open_fixture(
        **{MATCHING_REFS: [{"ref": BRANCH_REF + "-old", "object": {"sha": OLDER}}]}
    )

    result = open_release(tmp_path, fixture)

    assert result.process.returncode == 0, result.log
    assert "POST repos/WebbPulse/Example/git/refs" in result.requested()


def test_open_fails_when_the_branch_lookup_fails(tmp_path: Path) -> None:
    """A refused lookup stops the step instead of being taken for a missing branch."""
    fixture = open_fixture(
        **{MATCHING_REFS: {"http_error": "Resource not accessible by integration (HTTP 403)"}}
    )

    result = open_release(tmp_path, fixture)

    assert result.process.returncode != 0
    assert not any(key.startswith("POST") for key in result.requested())


REFUSED = {"http_error": "Resource not accessible by integration (HTTP 403)"}
CREATE_REF = "POST repos/WebbPulse/Example/git/refs"
WORKFLOWS_AT = "GET repos/WebbPulse/Example/contents/.github/workflows?ref="


def workflow_listing(**blobs: str) -> list[dict[str, str]]:
    """Build a workflow directory listing as the contents API returns it.

    Args:
        **blobs: Workflow name without its extension mapped to its blob id.

    Returns:
        One entry per file.
    """
    return [{"path": f".github/workflows/{name}.yml", "sha": blob} for name, blob in blobs.items()]


def test_a_refused_cut_names_the_call_and_the_differing_workflow_files(
    tmp_path: Path,
) -> None:
    """A 403 on the branch holds the release and says which files block it."""
    fixture = open_fixture(
        **{
            CREATE_REF: REFUSED,
            WORKFLOWS_AT + SHA: workflow_listing(ci="1", e2e="2"),
            WORKFLOWS_AT + "staging": workflow_listing(ci="1", e2e="3", new="4"),
        }
    )

    result = open_release(tmp_path, fixture)

    assert result.process.returncode == 1
    assert "::error::Release held" in result.log
    assert CREATE_REF in result.log
    assert ".github/workflows/e2e.yml, .github/workflows/new.yml" in result.log
    assert "ci.yml" not in result.log
    assert "POST repos/WebbPulse/Example/pulls" not in result.requested()
    assert result.outputs == {}


def test_a_refused_cut_with_matching_workflows_does_not_blame_them(
    tmp_path: Path,
) -> None:
    """When every workflow file matches the tip, the message points elsewhere."""
    fixture = open_fixture(
        **{
            CREATE_REF: REFUSED,
            WORKFLOWS_AT + SHA: workflow_listing(ci="1"),
            WORKFLOWS_AT + "staging": workflow_listing(ci="1"),
        }
    )

    result = open_release(tmp_path, fixture)

    assert result.process.returncode == 1
    assert "No workflow file differs" in result.log


def test_a_refused_cut_still_names_the_call_when_the_files_cannot_be_read(
    tmp_path: Path,
) -> None:
    """A failed comparison never hides the refused call."""
    result = open_release(tmp_path, open_fixture(**{CREATE_REF: REFUSED}))

    assert result.process.returncode == 1
    assert CREATE_REF in result.log
    assert "could not be read" in result.log


def test_another_failure_to_cut_keeps_githubs_error(tmp_path: Path) -> None:
    """Only a 403 is explained; any other error is shown as GitHub gave it."""
    fixture = open_fixture(**{CREATE_REF: {"http_error": "Reference update failed (HTTP 422)"}})

    result = open_release(tmp_path, fixture)

    assert result.process.returncode == 1
    assert "Reference update failed (HTTP 422)" in result.log
    assert "Release held" not in result.log


def test_open_closes_and_deletes_the_superseded_release(tmp_path: Path) -> None:
    """The superseded release is closed with a pointer and its branch deleted after the new one opens."""
    superseded = json.dumps(
        [{"number": 41, "ref": "release/2026-12-08-bbbbbbb", "sha": OLDER}]
    )

    result = open_release(tmp_path, open_fixture(), SUPERSEDED=superseded)

    assert result.process.returncode == 0, result.log
    keys = result.requested()
    assert keys.index("POST repos/WebbPulse/Example/pulls") < keys.index(
        "PATCH repos/WebbPulse/Example/pulls/41"
    )
    assert "POST repos/WebbPulse/Example/issues/41/comments" in keys
    assert (
        "DELETE repos/WebbPulse/Example/git/refs/heads/release/2026-12-08-bbbbbbb"
        in keys
    )
    closed = next(
        call
        for call in result.calls
        if call["key"] == "PATCH repos/WebbPulse/Example/pulls/41"
    )
    assert closed["payload"] == {"state": "closed"}


def test_the_interface_is_callable_from_a_schedule() -> None:
    """Nothing is required, so a schedule can call it with no sha and no secrets passed."""
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    call = document[True]["workflow_call"]
    required = sorted(
        name for name, spec in call["inputs"].items() if spec.get("required")
    )
    assert required == []
    assert call["inputs"]["sha"]["default"] == ""
    assert call["inputs"]["app-client-id"]["default"] == ""
    assert {name: spec["required"] for name, spec in call["secrets"].items()} == {
        "RELEASE_APP_PRIVATE_KEY": False,
        "app-private-key": False,
    }


def test_the_job_binds_to_the_environment_input() -> None:
    """The job runs in the caller-named Environment, unbound by default."""
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert document[True]["workflow_call"]["inputs"]["environment"]["default"] == ""
    assert document["jobs"]["release"]["environment"] == "${{ inputs.environment }}"


def test_the_environment_key_wins_over_the_caller_passed_one() -> None:
    """The token reads the Environment secret first and falls back to the caller's."""
    token = step("token")
    assert token["with"]["private-key"] == (
        "${{ secrets.RELEASE_APP_PRIVATE_KEY || secrets.app-private-key }}"
    )
    assert token["with"]["client-id"] == "${{ steps.credentials.outputs.client-id }}"
    assert step("credentials")["env"]["CLIENT_ID"] == (
        "${{ inputs.app-client-id || vars.RELEASE_APP_CLIENT_ID }}"
    )


def documented_caller() -> dict[str, object]:
    """Parse the caller example the README gives for release-branch.yml.

    Returns:
        The release job of the first YAML example that calls release-branch.yml.
    """
    blocks = re.findall(r"```yaml\n(.*?)```", README.read_text(encoding="utf-8"), re.S)
    callers = [block for block in blocks if "release-branch.yml@v3" in block]
    assert callers, "README has no release-branch.yml caller example"
    job = yaml.safe_load(callers[0])["jobs"]["release"]
    assert isinstance(job, dict)
    return job


def test_the_documented_caller_inherits_secrets_for_the_environment_key() -> None:
    """The README caller binds the release Environment and passes secrets: inherit.

    GitHub gives a called job its Environment's secrets only when the caller passes
    secrets: inherit, so a caller copied without it can never read the key (PLAT-433).
    """
    job = documented_caller()
    assert job["with"]["environment"] == "release"
    assert job["secrets"] == "inherit"


def test_the_environment_input_documents_secrets_inherit() -> None:
    """The input and secret descriptions tell callers to pass secrets: inherit."""
    call = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]["workflow_call"]
    assert "`secrets: inherit`" in call["inputs"]["environment"]["description"]
    assert "`secrets: inherit`" in call["secrets"]["RELEASE_APP_PRIVATE_KEY"]["description"]


def test_credentials_are_checked_before_any_api_call() -> None:
    """A missing key fails the run first, not after the commit search."""
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    ids = [entry.get("id") for entry in document["jobs"]["release"]["steps"]]
    assert ids.index("credentials") == 0


def test_present_credentials_pass_the_client_id_on(tmp_path: Path) -> None:
    """With a key and a client id the check passes and outputs the id for the token."""
    result = run_step(
        tmp_path,
        "credentials",
        {},
        CLIENT_ID="Iv23example",
        HAS_KEY="true",
        ENVIRONMENT="release",
    )
    assert result.process.returncode == 0, result.log
    assert result.outputs == {"client-id": "Iv23example"}
    assert result.calls == []


def test_a_missing_key_names_the_environment_secret(tmp_path: Path) -> None:
    """With no key from either source the run fails and says where to put it."""
    result = run_step(
        tmp_path,
        "credentials",
        {},
        CLIENT_ID="Iv23example",
        HAS_KEY="false",
        ENVIRONMENT="release",
    )
    assert result.process.returncode == 1
    assert "RELEASE_APP_PRIVATE_KEY secret in the 'release' Environment" in result.log
    assert "'secrets: inherit'" in result.log
    assert "app-private-key" in result.log
    assert "client-id" not in result.outputs


def test_a_missing_key_without_an_environment_points_at_the_input(
    tmp_path: Path,
) -> None:
    """With no environment input the error says one is needed for the secret."""
    result = run_step(
        tmp_path,
        "credentials",
        {},
        CLIENT_ID="Iv23example",
        HAS_KEY="false",
        ENVIRONMENT="",
    )
    assert result.process.returncode == 1
    assert "named by the environment input (none is set)" in result.log


def test_a_missing_client_id_is_reported_with_a_missing_key(tmp_path: Path) -> None:
    """Both missing pieces are reported in one run."""
    result = run_step(
        tmp_path,
        "credentials",
        {},
        CLIENT_ID="",
        HAS_KEY="false",
        ENVIRONMENT="release",
    )
    assert result.process.returncode == 1
    assert "No release App private key" in result.log
    assert "No release App client id" in result.log
    assert "RELEASE_APP_CLIENT_ID variable" in result.log


def test_the_job_reads_with_the_default_token_and_writes_only_with_the_app() -> None:
    """The default token only reads; every write goes through the scoped App token."""
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = document["jobs"]["release"]
    assert job["permissions"] == {
        "contents": "read",
        "checks": "read",
        "pull-requests": "read",
    }
    token = step("token")
    assert re.fullmatch(r"actions/create-github-app-token@[0-9a-f]{40}", token["uses"])
    assert token["with"]["permission-contents"] == "write"
    assert token["with"]["permission-pull-requests"] == "write"
    assert step("open")["env"]["GH_TOKEN"] == "${{ steps.token.outputs.token }}"


def test_the_repository_input_targets_another_repository() -> None:
    """Both API steps and the concurrency group follow the repository input when set."""
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert document[True]["workflow_call"]["inputs"]["repository"]["default"] == ""
    target = "${{ inputs.repository || github.repository }}"
    assert step("resolve")["env"]["REPOSITORY"] == target
    assert step("open")["env"]["REPOSITORY"] == target
    assert "inputs.repository || github.repository" in document["concurrency"]["group"]


@pytest.mark.parametrize("repository", ["Elsewhere/Example", "WebbPulse", "WebbPulse/a b"])
def test_a_repository_outside_the_owner_is_refused_before_any_call(
    tmp_path: Path, repository: str
) -> None:
    """The App is installed in the caller's organisation only, so other owners are refused."""
    result = resolve(tmp_path, green(), INPUT_SHA=SHA, REPOSITORY=repository)

    assert result.process.returncode == 1
    assert "repository must be owner/name in WebbPulse" in result.log
    assert result.calls == []
