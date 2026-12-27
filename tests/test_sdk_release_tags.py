"""Behaviour of sdk-release-tags.yml and the tagger behind it, tools/sdk-release-tags."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "sdk-release-tags.yml"
TOOL = ROOT / "tools" / "sdk-release-tags" / "sdk_release_tags.py"
REPO = "repos/WebbPulse/Flagvane"
MERGE = "1" * 40
FIRST_PARENT = "2" * 40
STAGING_HEAD = "3" * 40
OTHER = "4" * 40


def load_tagger() -> ModuleType:
    """Import the tagger script, whose directory name is not a package name.

    Returns:
        The sdk_release_tags module.
    """
    spec = importlib.util.spec_from_file_location("sdk_release_tags", TOOL)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["sdk_release_tags"] = module
    spec.loader.exec_module(module)
    return module


tagger = load_tagger()


def encoded(text: str) -> dict[str, object]:
    """Shape a file the way the contents API serves it.

    Args:
        text: The file's contents.

    Returns:
        The contents API body.
    """
    return {"encoding": "base64", "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}


class Sequence(list[object]):
    """Bodies served in turn for one path, the last one repeating."""


class FakeGitHub:
    """Serves canned bodies by exact path, 404s the rest, and records writes.

    Attributes:
        bodies: Path mapped to the body served, or a list served one per read.
        writes: Each write as (path, body), in order.
        reads: Each read path, in order.
    """

    def __init__(self, bodies: dict[str, object]) -> None:
        """Keep the canned bodies.

        Args:
            bodies: Path mapped to the body served, or a list of bodies served in turn.
        """
        self.bodies = bodies
        self.writes: list[tuple[str, dict[str, object]]] = []
        self.reads: list[str] = []

    def get(self, path: str) -> object:
        """Serve one canned body.

        Args:
            path: The requested path.

        Returns:
            The canned body.

        Raises:
            ApiError: With status 404 when no body is canned for the path.
        """
        self.reads.append(path)
        if path not in self.bodies:
            message = f"GET {path} returned HTTP 404"
            raise tagger.ApiError(message, status=404)
        body = self.bodies[path]
        if isinstance(body, Sequence):
            return body.pop(0) if len(body) > 1 else body[0]
        return body

    def post(self, path: str, body: dict[str, object]) -> object:
        """Record one write.

        Args:
            path: The requested path.
            body: The JSON body.

        Returns:
            An empty object.
        """
        self.writes.append((path, body))
        return {}


def release(
    *,
    py: str = "0.2.0",
    ts: str = "0.2.0",
    conclusion: str = "success",
    check_app: str = "github-actions",
    head_ref: str = "staging",
    second_parent: str = STAGING_HEAD,
    staging_status: str = "ahead",
) -> dict[str, object]:
    """Build the API state of a staging to main release merge on Flagvane.

    Args:
        py: The Python SDK version in its manifest.
        ts: The TypeScript SDK version in its manifest.
        conclusion: The all-checks-passed conclusion on the staging head.
        check_app: The slug of the App that reported all-checks-passed.
        head_ref: The merged pull request's head branch.
        second_parent: The merge commit's second parent.
        staging_status: How `staging` compares with the pull request's head.

    Returns:
        Path mapped to the body served.
    """
    return {
        f"{REPO}/git/ref/heads/main": {"object": {"sha": MERGE}},
        f"{REPO}/contents/sdks/python/pyproject.toml?ref={MERGE}": encoded(
            f'[project]\nname = "flagvane"\nversion = "{py}"\n'
        ),
        f"{REPO}/contents/sdks/typescript/package.json?ref={MERGE}": encoded(json.dumps({"version": ts})),
        f"{REPO}/git/ref/tags/v-py-0.1.0": {"ref": "refs/tags/v-py-0.1.0"},
        f"{REPO}/git/ref/tags/v-ts-0.1.0": {"ref": "refs/tags/v-ts-0.1.0"},
        f"{REPO}/commits/{MERGE}": {"parents": [{"sha": FIRST_PARENT}, {"sha": second_parent}]},
        f"{REPO}/commits/{MERGE}/pulls": [
            {
                "base": {"ref": "main"},
                "head": {"ref": head_ref, "sha": STAGING_HEAD, "repo": {"full_name": "WebbPulse/Flagvane"}},
                "merged_at": "2026-12-27T06:37:45Z",
                "merge_commit_sha": MERGE,
            }
        ],
        f"{REPO}/compare/{STAGING_HEAD}...staging": {"status": staging_status},
        f"{REPO}/commits/{STAGING_HEAD}/check-runs?check_name=all-checks-passed&filter=latest": {
            "check_runs": [
                {
                    "name": "all-checks-passed",
                    "status": "completed",
                    "conclusion": conclusion,
                    "app": {"slug": check_app},
                }
            ]
        },
    }


def test_a_green_release_merge_gets_each_missing_tag_at_main() -> None:
    """Both untagged SDK versions are created as lightweight tags at main's head."""
    github = FakeGitHub(release())
    result = tagger.create_tags(github, github)
    assert result == tagger.Plan(sha=MERGE, tags=("v-py-0.2.0", "v-ts-0.2.0"))
    assert github.writes == [
        (f"{REPO}/git/refs", {"ref": "refs/tags/v-py-0.2.0", "sha": MERGE}),
        (f"{REPO}/git/refs", {"ref": "refs/tags/v-ts-0.2.0", "sha": MERGE}),
    ]


@pytest.mark.parametrize("staging_status", ["ahead", "identical"])
def test_an_auto_release_snapshot_merge_is_tagged(staging_status: str) -> None:
    """Auto-release merges a dated snapshot branch of staging, not staging itself."""
    github = FakeGitHub(release(head_ref="release/2026-12-27-3333333", staging_status=staging_status))
    assert tagger.create_tags(github, github).tags == ("v-py-0.2.0", "v-ts-0.2.0")


def test_only_the_sdk_whose_version_moved_is_tagged() -> None:
    """An SDK whose version is already tagged is left alone."""
    github = FakeGitHub(release(ts="0.1.0"))
    assert tagger.create_tags(github, github).tags == ("v-py-0.2.0",)
    assert [body["ref"] for _, body in github.writes] == ["refs/tags/v-py-0.2.0"]


def test_nothing_to_tag_needs_no_release_merge() -> None:
    """With every version tagged, main is not judged and nothing is written."""
    state = release(py="0.1.0", ts="0.1.0")
    del state[f"{REPO}/commits/{MERGE}"]
    github = FakeGitHub(state)
    assert tagger.create_tags(github, github) == tagger.Plan(sha=MERGE, tags=())
    assert github.writes == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"conclusion": "failure"}, "did not succeed"),
        ({"check_app": "someone-else"}, "has not run"),
        ({"head_ref": "tw/feature"}, "not the merge commit"),
        ({"head_ref": "release/2026-12-27-4444444"}, "not the merge commit"),
        ({"head_ref": "release/3333333"}, "not the merge commit"),
        ({"head_ref": "release/2026-12-27-3333333/x"}, "not the merge commit"),
        ({"head_ref": "release/2026-12-27-3333333", "staging_status": "diverged"}, "not contained in staging"),
        ({"staging_status": "behind"}, "not contained in staging"),
        ({"second_parent": OTHER}, "not the merge commit"),
    ],
)
def test_main_that_is_not_a_green_release_merge_is_refused(change: dict[str, str], reason: str) -> None:
    """A red check, a check from another App, or a non-staging merge creates nothing."""
    github = FakeGitHub(release(**change))
    with pytest.raises(tagger.RefusalError, match=reason):
        tagger.create_tags(github, github)
    assert github.writes == []


def test_a_squash_or_direct_commit_on_main_is_refused() -> None:
    """A single-parent head of main is not a release merge."""
    state = release()
    state[f"{REPO}/commits/{MERGE}"] = {"parents": [{"sha": FIRST_PARENT}]}
    github = FakeGitHub(state)
    with pytest.raises(tagger.RefusalError, match="1 parents"):
        tagger.create_tags(github, github)
    assert github.writes == []


@pytest.mark.parametrize("version", ["0.2", "v0.2.0", "0.2.0-rc.1", "01.2.0", "0.2.0/../x", "0.2.0 "])
def test_a_version_that_is_not_strict_semver_is_refused(version: str) -> None:
    """Only a plain MAJOR.MINOR.PATCH ever reaches a tag name."""
    github = FakeGitHub(release(py=version))
    with pytest.raises(tagger.RefusalError, match=r"not a MAJOR\.MINOR\.PATCH"):
        tagger.create_tags(github, github)
    assert github.writes == []


def test_main_moving_before_the_tag_is_created_is_refused() -> None:
    """The main branch is reread before each create and must still be the checked commit."""
    state = release()
    state[f"{REPO}/git/ref/heads/main"] = Sequence(
        [{"object": {"sha": MERGE}}, {"object": {"sha": MERGE}}, {"object": {"sha": OTHER}}]
    )
    github = FakeGitHub(state)
    with pytest.raises(tagger.RefusalError, match="moved off"):
        tagger.create_tags(github, github)
    assert github.writes == []


def test_a_failed_tag_lookup_is_not_read_as_missing() -> None:
    """Only a 404 means a tag is absent; any other error stops the run."""

    class Broken(FakeGitHub):
        def get(self, path: str) -> object:
            if "/git/ref/tags/" in path:
                message = f"GET {path} returned HTTP 502"
                raise tagger.ApiError(message, status=502)
            return super().get(path)

    github = Broken(release())
    assert tagger.run("tag", github, github) == 1
    assert github.writes == []


def test_the_tag_stage_without_a_writer_fails() -> None:
    """The tag stage refuses to run without the Release App token."""
    assert tagger.run("tag", FakeGitHub(release()), None) == 1


def test_the_plan_stage_writes_the_tags_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The plan stage reports the missing tags to GITHUB_OUTPUT and writes nothing."""
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    github = FakeGitHub(release())
    assert tagger.run("plan", github, None) == 0
    assert output.read_text(encoding="utf-8") == f"sha={MERGE}\ntags=v-py-0.2.0 v-ts-0.2.0\n"
    assert github.writes == []


def workflow() -> dict[object, object]:
    """Parse sdk-release-tags.yml.

    Returns:
        The workflow document.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_the_workflow_runs_only_on_schedule_and_input_free_dispatch() -> None:
    """No trigger lets a caller choose the repository, the commit or the tags."""
    triggers = workflow()[True]
    assert isinstance(triggers, dict)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["workflow_dispatch"] is None


def test_only_the_tag_job_holds_the_key_and_it_mints_for_flagvane_alone() -> None:
    """The plan job never sees the key; the token is scoped to Flagvane and contents:write."""
    document = workflow()
    assert document["permissions"] == {"contents": "read"}
    jobs = document["jobs"]
    assert isinstance(jobs, dict)
    assert "environment" not in jobs["plan"]
    assert "secrets." not in json.dumps(jobs["plan"])
    tag = jobs["tag"]
    assert tag["environment"] == "release-tag"
    assert tag["permissions"] == {"contents": "read"}
    mint = next(step for step in tag["steps"] if step.get("id") == "token")
    assert mint["with"]["owner"] == "WebbPulse"
    assert mint["with"]["repositories"] == "Flagvane"
    assert {key for key in mint["with"] if key.startswith("permission-")} == {"permission-contents"}
    assert mint["with"]["permission-contents"] == "write"
    assert all("timeout-minutes" in job for job in jobs.values())
    assert set(jobs["plan"]["outputs"]) == {"tags"}
