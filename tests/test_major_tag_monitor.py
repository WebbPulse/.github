"""SEC-77: tools/major-tag-monitor reports a major tag that moved outside a release run."""

from __future__ import annotations

import io
import json
import sys
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "major-tag-monitor"))

import major_tag_monitor  # noqa: E402
from major_tag_monitor import ApiError, RestClient, main  # noqa: E402

if TYPE_CHECKING:
    from major_tag_monitor import Job, WorkflowRun

WORKFLOWS = ROOT / ".github" / "workflows"
REPOSITORY = "WebbPulse/Example"
NEW = "a" * 40
OLD = "b" * 40
ROGUE = "c" * 40
ARGS = ["--repository", REPOSITORY, "--tag", "v3"]


def run(
    run_id: int,
    sha: str,
    subject: str = "PLAT-1: Change a workflow, release 3.2.0 (#12)",
    *,
    event: str = "push",
    branch: str = "main",
) -> WorkflowRun:
    """Build one release workflow run.

    Args:
        run_id: The run id.
        sha: The commit it ran on.
        subject: The commit subject.
        event: The event that started it.
        branch: The branch it ran on.

    Returns:
        The run.
    """
    return {
        "id": run_id,
        "event": event,
        "head_branch": branch,
        "head_sha": sha,
        "head_commit": {"message": f"{subject}\n\nWhy, release 3.9.9"},
        "html_url": f"https://example.test/runs/{run_id}",
    }


def moved(conclusion: str | None = "success") -> list[Job]:
    """Build the jobs of a run that reached the tag moving step.

    Args:
        conclusion: The step's conclusion.

    Returns:
        The jobs.
    """
    return [
        {"name": "Release tag / Detect the release", "steps": []},
        {
            "name": "Release tag / Tag the release",
            "steps": [{"name": "Move the major tag", "conclusion": conclusion}],
        },
    ]


class FakeApi:
    """Answers the reads from fixed data, one tag commit per read."""

    def __init__(
        self,
        tags: list[str | None],
        runs: list[WorkflowRun],
        jobs: dict[int, list[Job]],
    ) -> None:
        """Keep the scripted answers.

        Args:
            tags: The commit answered on each read of the tag; the last one repeats.
            runs: The release runs, newest first.
            jobs: The jobs of each run.
        """
        self.tags = tags
        self.runs = runs
        self.jobs = jobs

    def tag_commit(self, repository: str, tag: str) -> str | None:
        """Answer the next scripted tag commit.

        Args:
            repository: The repository as owner/name.
            tag: The tag name.

        Returns:
            The commit.
        """
        assert (repository, tag) == (REPOSITORY, "v3")
        return self.tags.pop(0) if len(self.tags) > 1 else self.tags[0]

    def release_runs(self, repository: str) -> list[WorkflowRun]:
        """Answer the scripted runs.

        Args:
            repository: The repository as owner/name.

        Returns:
            The runs.
        """
        assert repository == REPOSITORY
        return self.runs

    def run_jobs(self, repository: str, run_id: int) -> list[Job]:
        """Answer the scripted jobs of one run.

        Args:
            repository: The repository as owner/name.
            run_id: The run.

        Returns:
            The jobs, none when the run has no script.
        """
        assert repository == REPOSITORY
        return self.jobs.get(run_id, [])


@pytest.fixture
def summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the step summary at a temporary file.

    Args:
        tmp_path: A temporary directory.
        monkeypatch: Sets the environment variable.

    Returns:
        The summary file.
    """
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    return path


def check(api: FakeApi) -> tuple[int, list[float]]:
    """Run the monitor without really waiting.

    Args:
        api: The scripted reads.

    Returns:
        The exit status and the waits it asked for.
    """
    waits: list[float] = []
    return main(ARGS, api, waits.append), waits


def test_passes_when_the_tag_is_at_the_newest_release_run(summary: Path) -> None:
    """The tag at the newest run that moved it is a pass, with no second read."""
    api = FakeApi([NEW], [run(2, NEW), run(1, OLD)], {2: moved(), 1: moved()})
    assert check(api) == (0, [])
    assert NEW in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("actual", [ROGUE, OLD, None])
def test_fails_when_the_tag_is_anywhere_else(summary: Path, actual: str | None) -> None:
    """An untagged commit, an older release and a deleted tag all fail and say so."""
    api = FakeApi([actual], [run(2, NEW), run(1, OLD)], {2: moved(), 1: moved()})
    status, waits = check(api)
    assert status == 1
    assert len(waits) == major_tag_monitor.ATTEMPTS - 1
    text = summary.read_text(encoding="utf-8")
    assert "v3 moved outside a release run." in text
    assert NEW in text
    assert (actual or "does not exist") in text


def test_a_release_landing_between_the_reads_is_not_reported() -> None:
    """A mismatch that clears on the second read passes."""
    api = FakeApi([OLD, NEW], [run(2, NEW)], {2: moved()})
    status, waits = check(api)
    assert (status, len(waits)) == (0, 1)


@pytest.mark.parametrize(
    "newest",
    [
        run(2, NEW, "PLAT-2: Add a test (#13)"),
        run(2, NEW, "PLAT-2: Try it, release 3.3.0-rc.1 (#13)"),
        run(2, NEW, "PLAT-2: Break it, release 4.0.0 (#13)"),
        run(2, NEW, event="workflow_dispatch"),
        run(2, NEW, branch="tw/branch"),
    ],
)
def test_runs_that_do_not_move_the_tag_are_passed_over(newest: WorkflowRun) -> None:
    """Only a plain release of this major, pushed to main, says where the tag must be."""
    api = FakeApi([OLD], [newest, run(1, OLD)], {2: moved(), 1: moved()})
    assert check(api) == (0, [])


@pytest.mark.parametrize("jobs", [moved("failure"), moved("skipped"), moved(None), []])
def test_a_run_whose_move_step_did_not_succeed_is_passed_over(jobs: list[Job]) -> None:
    """A failed or unfinished release leaves the previous one as the expected commit."""
    api = FakeApi([OLD], [run(2, NEW), run(1, OLD)], {2: jobs, 1: moved()})
    assert check(api) == (0, [])


def test_no_release_run_is_an_unreadable_state(summary: Path) -> None:
    """With nothing to compare against, the monitor fails with its own status."""
    assert check(FakeApi([NEW], [], {})) == (2, [])
    assert "v3 could not be checked." in summary.read_text(encoding="utf-8")


def test_refuses_a_tag_that_is_not_a_major_tag() -> None:
    """A full version is a usage error."""
    with pytest.raises(SystemExit):
        main(["--repository", REPOSITORY, "--tag", "v3.1.0"], FakeApi([NEW], [], {}))


def script_http(monkeypatch: pytest.MonkeyPatch, bodies: dict[str, object]) -> None:
    """Answer urlopen from a map of paths, with a 404 for any other.

    Args:
        monkeypatch: Replaces urlopen.
        bodies: The JSON body for each path under the repository; an int is an HTTP error.
    """

    def urlopen(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        """Answer one request.

        Args:
            request: The request.
            timeout: The timeout it was sent with.

        Returns:
            The response body.

        Raises:
            urllib.error.HTTPError: For an unknown path or a scripted error.
        """
        assert timeout > 0
        assert request.get_method() == "GET"
        path = request.full_url.partition(f"{REPOSITORY}/")[2].partition("?")[0]
        body = bodies.get(path, 404)
        if isinstance(body, int):
            raise urllib.error.HTTPError(
                request.full_url, body, "error", Message(), None
            )
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def test_client_follows_an_annotated_tag_to_its_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit is read through the tag object, not the tag object's own SHA."""
    script_http(
        monkeypatch,
        {
            "git/ref/tags/v3": {"object": {"type": "tag", "sha": ROGUE}},
            f"git/tags/{ROGUE}": {"object": {"type": "commit", "sha": NEW}},
        },
    )
    client = RestClient("token")
    assert client.tag_commit(REPOSITORY, "v3") == NEW
    assert client.tag_commit(REPOSITORY, "v9") is None


@pytest.mark.parametrize(
    "body", [500, [], {"object": {"type": "tree", "sha": NEW}}, {"object": None}]
)
def test_client_refuses_a_tag_it_cannot_resolve(
    monkeypatch: pytest.MonkeyPatch, body: object
) -> None:
    """An API error or a tag on something other than a commit raises."""
    script_http(monkeypatch, {"git/ref/tags/v3": body})
    with pytest.raises(ApiError):
        RestClient("token").tag_commit(REPOSITORY, "v3")


def test_client_reads_runs_and_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Listings are unwrapped, and a body without one raises."""
    script_http(
        monkeypatch,
        {
            "actions/workflows/release.yml/runs": {"workflow_runs": [run(2, NEW)]},
            "actions/runs/2/jobs": {"jobs": moved()},
            "actions/runs/3/jobs": {"message": "odd"},
        },
    )
    client = RestClient("token")
    assert client.release_runs(REPOSITORY) == [run(2, NEW)]
    assert client.run_jobs(REPOSITORY, 2) == moved()
    with pytest.raises(ApiError):
        client.run_jobs(REPOSITORY, 3)


def test_the_names_it_reads_exist_in_the_release_workflows() -> None:
    """Renaming the step or the trigger would blind the monitor, so it fails here."""
    release = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    assert release[True] == {"push": {"branches": [major_tag_monitor.RELEASE_BRANCH]}}
    assert release["jobs"]["release-tag"]["with"]["major-tag"] is True
    tagging = yaml.safe_load(
        (WORKFLOWS / "release-tag.yml").read_text(encoding="utf-8")
    )
    names = [step["name"] for step in tagging["jobs"]["tag"]["steps"]]
    assert major_tag_monitor.MOVE_STEP in names


def test_the_workflow_only_reads() -> None:
    """The monitor runs hourly or by hand, never on a pull request, with read scopes."""
    path = WORKFLOWS / "major-tag-monitor.yml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(workflow[True]) == {"schedule", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["monitor"]
    assert job["permissions"] == {"actions": "read", "contents": "read"}
    assert "environment" not in job
