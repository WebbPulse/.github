"""Behaviour of release-tag.yml: spotting a release commit and tagging it as the App."""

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
WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "release-tag.yml"
CALLER = WORKFLOWS / "release.yml"
README = WORKFLOWS / "README.md"
REPO = "WebbPulse/Example"
SHA = "c" * 40
OLDER = "b" * 40
OTHER = "d" * 40
TAG_OBJECT = "e" * 40
NEW_OBJECT = "f" * 40
RELEASE_SUBJECT = "PLAT-457: Version packages, release 0.51.0 (#157)"

GH_STUB = """\
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["GH_FIXTURE"], encoding="utf-8") as handle:
    fixture = json.load(handle)
with open(os.environ["GH_STATE"], encoding="utf-8") as handle:
    state = json.load(handle)
if args[0] == "release":
    key = "release " + args[1] + " " + args[2]
    payload = args[3:]
else:
    url = args[1]
    method = "GET"
    payload = None
    if "--method" in args:
        method = args[args.index("--method") + 1]
    if "--input" in args:
        with open(args[args.index("--input") + 1], encoding="utf-8") as handle:
            payload = json.load(handle)
    key = method + " " + url
state["calls"].append({"key": key, "payload": payload})
with open(os.environ["GH_STATE"], "w", encoding="utf-8") as handle:
    json.dump(state, handle)
if key not in fixture:
    sys.stdout.write(json.dumps({"message": "Not Found", "status": "404"}))
    sys.stderr.write("gh: Not Found (HTTP 404)\\n")
    sys.exit(1)
response = fixture[key]
if isinstance(response, dict) and "__error__" in response:
    sys.stdout.write(json.dumps(response["__error__"]))
    sys.stderr.write("gh: request failed\\n")
    sys.exit(1)
sys.stdout.write(json.dumps(response))
"""


def workflow() -> dict[object, object]:
    """Parse release-tag.yml.

    Returns:
        The workflow document.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def step(job: str, step_id: str) -> dict[str, object]:
    """Return one step of a job in release-tag.yml.

    Args:
        job: The job id.
        step_id: The step's id.

    Returns:
        The step mapping.
    """
    steps = workflow()["jobs"][job]["steps"]
    return next(entry for entry in steps if entry.get("id") == step_id)


@dataclass
class Result:
    """A finished step script and what it did.

    Attributes:
        process: The finished bash process.
        outputs: The step outputs it wrote.
        calls: Each gh call as `METHOD path` or `release VERB TAG`, with its payload.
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
        """Return the gh calls in order.

        Returns:
            One key per call.
        """
        return [str(call["key"]) for call in self.calls]

    def payload(self, key: str) -> object:
        """Return the payload of the first call with a key.

        Args:
            key: The call key.

        Returns:
            Its JSON payload or release arguments.
        """
        return next(call["payload"] for call in self.calls if call["key"] == key)


def run_step(
    tmp_path: Path, job: str, step_id: str, fixture: dict[str, object], **env: str
) -> Result:
    """Run one step's script with a stubbed gh.

    Args:
        tmp_path: A scratch directory.
        job: The job holding the step.
        step_id: Which step to run.
        fixture: Exact gh call keys mapped to the body served; any other call is a 404.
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
    summary = tmp_path / "summary"
    summary.write_text("", encoding="utf-8")

    run = step(job, step_id)["run"]
    assert isinstance(run, str)
    environment = {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "GH_FIXTURE": str(fixture_path),
        "GH_STATE": str(state_path),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        "REPOSITORY": REPO,
        "SHA": SHA,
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


def gate(tmp_path: Path, event: str, ref: str, default: str = "main") -> Result:
    """Run the default branch gate.

    Args:
        tmp_path: A scratch directory.
        event: The triggering event name.
        ref: The run's ref.
        default: The repository's default branch.

    Returns:
        The finished step.
    """
    return run_step(
        tmp_path,
        "detect",
        "gate",
        {},
        EVENT_NAME=event,
        REF=ref,
        DEFAULT_BRANCH=default,
    )


def detect(
    tmp_path: Path, fixture: dict[str, object], message: str = RELEASE_SUBJECT
) -> Result:
    """Run the detect step.

    Args:
        tmp_path: A scratch directory.
        fixture: The API responses.
        message: The pushed head commit message, empty when the event carries none.

    Returns:
        The finished step.
    """
    return run_step(tmp_path, "detect", "detect", fixture, HEAD_MESSAGE=message)


def ref(name: str, object_type: str, sha: str) -> dict[str, object]:
    """Build a tag ref as the git refs API returns it.

    Args:
        name: The tag name.
        object_type: `commit` for a lightweight tag, `tag` for an annotated one.
        sha: The object the ref points at.

    Returns:
        The ref body.
    """
    return {"ref": f"refs/tags/{name}", "object": {"type": object_type, "sha": sha}}


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_the_default_branch_passes_the_gate(tmp_path: Path, event: str) -> None:
    """A push or dispatch on the default branch may cut a tag."""
    result = gate(tmp_path, event, "refs/heads/main")

    assert result.process.returncode == 0, result.log


def test_another_branch_is_refused(tmp_path: Path) -> None:
    """A run on any branch but the default one fails before reading anything."""
    result = gate(tmp_path, "push", "refs/heads/staging")

    assert result.process.returncode == 1
    assert "only on the default branch 'main', not 'refs/heads/staging'" in result.log


def test_a_pull_request_event_is_refused(tmp_path: Path) -> None:
    """A pull_request run never cuts a tag, even with a ref that looks right."""
    result = gate(tmp_path, "pull_request", "refs/heads/main")

    assert result.process.returncode == 1
    assert "not a 'pull_request' event" in result.log


def test_a_missing_default_branch_is_refused(tmp_path: Path) -> None:
    """With no default branch in the event, nothing can match it."""
    result = gate(tmp_path, "push", "refs/heads/", default="")

    assert result.process.returncode == 1


@pytest.mark.parametrize(
    ("message", "tag", "prerelease"),
    [
        (RELEASE_SUBJECT, "v0.51.0", "false"),
        (
            (
                "PLAT-416: Report Standards preset findings relative to the repo root,"
                " release 3.69.0 (#121)\n\nBody, release 9.9.9"
            ),
            "v3.69.0",
            "false",
        ),
        ("PLAT-141: Add release-tag.yml, release 3.70.0", "v3.70.0", "false"),
        ("TF-300: Something, release 0.2.0-rc.8 (#50)", "v0.2.0-rc.8", "true"),
        ("PLAT-519: Cut prereleases, release 1.2.0-rc.1", "v1.2.0-rc.1", "true"),
        ("PLAT-519: Try it, release 2.0.0-beta (#7)", "v2.0.0-beta", "true"),
        ("PLAT-519: Try it, release 2.0.0-0.3.7 (#7)", "v2.0.0-0.3.7", "true"),
        ("PLAT-519: Try it, release 2.0.0-x-y.1 (#7)", "v2.0.0-x-y.1", "true"),
    ],
)
def test_a_release_subject_yields_its_tag(
    tmp_path: Path, message: str, tag: str, prerelease: str
) -> None:
    """The subject's trailing version, prerelease part included, names the tag."""
    result = detect(tmp_path, {}, message)

    assert result.process.returncode == 0, result.log
    assert result.outputs["result"] == "release"
    assert result.outputs["tag"] == tag
    assert result.outputs["prerelease"] == prerelease
    assert result.outputs["repository-name"] == "Example"
    assert result.requested() == [f"GET repos/{REPO}/git/ref/tags/{tag}"]


@pytest.mark.parametrize(
    "message",
    [
        "PLAT-500: Fix the release notes",
        "PLAT-500: Prepare release 1.2.3 (#9)",
        "PLAT-500: Bump, release 1.2 (#9)",
        "PLAT-500: Bump, release 1.2.3 (#9) and more",
        "PLAT-500: Bump, release 1.2.3- (#9)",
        "PLAT-500: Bump, release 1.2.3-rc..1 (#9)",
        "PLAT-500: Bump, release 1.2.3-rc. (#9)",
        "PLAT-500: Bump, release 1.2.3-rc_1 (#9)",
        "PLAT-500: Bump, release 1.2.3+build.5 (#9)",
        "PLAT-500: Fix a bug\n\nPLAT-457: Version packages, release 0.51.0 (#157)",
    ],
)
def test_other_subjects_are_not_releases(tmp_path: Path, message: str) -> None:
    """A subject that does not end in `, release X.Y.Z` tags nothing and reads no tags."""
    result = detect(tmp_path, {}, message)

    assert result.process.returncode == 0, result.log
    assert result.outputs["result"] == "not-a-release"
    assert "tag" not in result.outputs
    assert result.calls == []


def test_a_dispatch_reads_the_subject_from_the_api(tmp_path: Path) -> None:
    """Without a head commit in the event, the commit message comes from the API."""
    fixture = {
        f"GET repos/{REPO}/commits/{SHA}": {
            "commit": {"message": RELEASE_SUBJECT + "\n\nBody"}
        }
    }

    result = detect(tmp_path, fixture, "")

    assert result.process.returncode == 0, result.log
    assert result.outputs["tag"] == "v0.51.0"
    assert result.requested()[0] == f"GET repos/{REPO}/commits/{SHA}"


def test_an_annotated_tag_at_the_commit_is_already_tagged(tmp_path: Path) -> None:
    """A tag object that peels to the release commit means the tag is already cut."""
    fixture = {
        f"GET repos/{REPO}/git/ref/tags/v0.51.0": ref("v0.51.0", "tag", TAG_OBJECT),
        f"GET repos/{REPO}/git/tags/{TAG_OBJECT}": {
            "object": {"type": "commit", "sha": SHA}
        },
    }

    result = detect(tmp_path, fixture)

    assert result.process.returncode == 0, result.log
    assert result.outputs["result"] == "already-tagged"
    assert result.outputs["tag"] == "v0.51.0"


def test_a_lightweight_tag_at_the_commit_is_already_tagged(tmp_path: Path) -> None:
    """A lightweight tag on the release commit also counts as already cut."""
    fixture = {f"GET repos/{REPO}/git/ref/tags/v0.51.0": ref("v0.51.0", "commit", SHA)}

    result = detect(tmp_path, fixture)

    assert result.process.returncode == 0, result.log
    assert result.outputs["result"] == "already-tagged"


def test_a_failed_tag_lookup_fails_rather_than_reading_as_a_tag(tmp_path: Path) -> None:
    """A lookup error other than a 404 stops the run instead of naming a phantom tag."""
    error = {"message": "Server Error", "status": "502"}
    result = detect(
        tmp_path,
        {f"GET repos/{REPO}/git/ref/tags/v0.51.0": {"__error__": error}},
        RELEASE_SUBJECT,
    )

    assert result.process.returncode != 0
    assert "Could not read refs/tags/v0.51.0" in result.log
    assert "already exists" not in result.log


def test_a_tag_on_another_commit_fails(tmp_path: Path) -> None:
    """A version tag that exists elsewhere is never moved."""
    fixture = {
        f"GET repos/{REPO}/git/ref/tags/v0.51.0": ref("v0.51.0", "tag", TAG_OBJECT),
        f"GET repos/{REPO}/git/tags/{TAG_OBJECT}": {
            "object": {"type": "commit", "sha": OTHER}
        },
    }

    result = detect(tmp_path, fixture)

    assert result.process.returncode == 1
    assert f"v0.51.0 already exists at {OTHER}, not {SHA}" in result.log
    assert "result" not in result.outputs


def test_create_makes_an_annotated_tag_then_the_ref(tmp_path: Path) -> None:
    """The version tag is an annotated tag object for the commit, then its ref."""
    fixture = {
        f"POST repos/{REPO}/git/tags": {"sha": NEW_OBJECT},
        f"POST repos/{REPO}/git/refs": {"ref": "refs/tags/v0.51.0"},
    }

    result = run_step(tmp_path, "tag", "tag", fixture, TAG="v0.51.0")

    assert result.process.returncode == 0, result.log
    assert result.outputs == {"result": "tagged"}
    assert result.requested() == [
        f"POST repos/{REPO}/git/tags",
        f"POST repos/{REPO}/git/refs",
    ]
    assert result.payload(f"POST repos/{REPO}/git/tags") == {
        "tag": "v0.51.0",
        "message": "v0.51.0",
        "object": SHA,
        "type": "commit",
    }
    assert result.payload(f"POST repos/{REPO}/git/refs") == {
        "ref": "refs/tags/v0.51.0",
        "sha": NEW_OBJECT,
    }


def test_a_failed_ref_create_fails_the_step(tmp_path: Path) -> None:
    """When the ruleset refuses the ref, the run fails rather than reporting tagged."""
    fixture = {f"POST repos/{REPO}/git/tags": {"sha": NEW_OBJECT}}

    result = run_step(tmp_path, "tag", "tag", fixture, TAG="v0.51.0")

    assert result.process.returncode != 0
    assert "result" not in result.outputs


def major(
    tmp_path: Path,
    fixture: dict[str, object],
    tag: str = "v3.70.0",
    prerelease: str = "false",
) -> Result:
    """Run the major tag step.

    Args:
        tmp_path: A scratch directory.
        fixture: The API responses.
        tag: The release tag.
        prerelease: The detect job's prerelease output.

    Returns:
        The finished step.
    """
    base = {f"POST repos/{REPO}/git/tags": {"sha": NEW_OBJECT}}
    return run_step(
        tmp_path, "tag", "major", base | fixture, TAG=tag, PRERELEASE=prerelease
    )


def test_a_missing_major_tag_is_created(tmp_path: Path) -> None:
    """With no v3 yet, an annotated v3 is created at the release commit."""
    result = major(tmp_path, {f"POST repos/{REPO}/git/refs": {}})

    assert result.process.returncode == 0, result.log
    assert result.outputs == {"moved": "true"}
    tag = result.payload(f"POST repos/{REPO}/git/tags")
    assert isinstance(tag, dict)
    assert tag["tag"] == "v3"
    assert tag["object"] == SHA
    assert tag["type"] == "commit"
    assert result.payload(f"POST repos/{REPO}/git/refs") == {
        "ref": "refs/tags/v3",
        "sha": NEW_OBJECT,
    }


def test_an_older_major_tag_is_force_moved(tmp_path: Path) -> None:
    """A v3 behind the release commit is force-updated to a new annotated tag."""
    fixture = {
        f"GET repos/{REPO}/git/ref/tags/v3": ref("v3", "tag", TAG_OBJECT),
        f"GET repos/{REPO}/git/tags/{TAG_OBJECT}": {
            "object": {"type": "commit", "sha": OLDER}
        },
        f"GET repos/{REPO}/compare/{OLDER}...{SHA}": {"status": "ahead"},
        f"PATCH repos/{REPO}/git/refs/tags/v3": {},
    }

    result = major(tmp_path, fixture)

    assert result.process.returncode == 0, result.log
    assert result.outputs == {"moved": "true"}
    assert result.payload(f"PATCH repos/{REPO}/git/refs/tags/v3") == {
        "sha": NEW_OBJECT,
        "force": True,
    }
    assert f"POST repos/{REPO}/git/refs" not in result.requested()


def test_a_major_tag_already_at_the_commit_is_left(tmp_path: Path) -> None:
    """A v3 already on the release commit is not rewritten."""
    fixture = {f"GET repos/{REPO}/git/ref/tags/v3": ref("v3", "commit", SHA)}

    result = major(tmp_path, fixture)

    assert result.process.returncode == 0, result.log
    assert result.outputs == {"moved": "false"}
    assert result.requested() == [f"GET repos/{REPO}/git/ref/tags/v3"]


@pytest.mark.parametrize("status", ["behind", "diverged"])
def test_a_major_tag_never_moves_backwards(tmp_path: Path, status: str) -> None:
    """A rerun of an older release leaves a v3 that is already further along."""
    fixture = {
        f"GET repos/{REPO}/git/ref/tags/v3": ref("v3", "commit", OTHER),
        f"GET repos/{REPO}/compare/{OTHER}...{SHA}": {"status": status},
    }

    result = major(tmp_path, fixture)

    assert result.process.returncode == 0, result.log
    assert result.outputs == {"moved": "false"}
    assert "only moves forward" in result.log
    assert not any(key.startswith(("POST", "PATCH")) for key in result.requested())


@pytest.mark.parametrize(
    "fixture",
    [
        {},
        {
            f"GET repos/{REPO}/git/ref/tags/v3": ref("v3", "commit", OLDER),
            f"GET repos/{REPO}/compare/{OLDER}...{SHA}": {"status": "ahead"},
            f"POST repos/{REPO}/git/refs": {},
            f"PATCH repos/{REPO}/git/refs/tags/v3": {},
        },
    ],
)
def test_a_prerelease_never_moves_the_major_tag(
    tmp_path: Path, fixture: dict[str, object]
) -> None:
    """A prerelease leaves v3 alone, whether or not v3 exists, and writes nothing."""
    result = major(tmp_path, fixture, tag="v3.106.0-rc.1", prerelease="true")

    assert result.process.returncode == 0, result.log
    assert result.outputs == {"moved": "false"}
    assert "v3.106.0-rc.1 is a prerelease" in result.log
    assert result.calls == []


def release(
    tmp_path: Path, fixture: dict[str, object], tag: str, prerelease: str
) -> Result:
    """Run the GitHub release step.

    Args:
        tmp_path: A scratch directory.
        fixture: The gh responses.
        tag: The release tag.
        prerelease: The detect job's prerelease output.

    Returns:
        The finished step.
    """
    return run_step(tmp_path, "tag", "release", fixture, TAG=tag, PRERELEASE=prerelease)


def test_the_release_is_created_from_the_existing_tag(tmp_path: Path) -> None:
    """With no release yet, one is created for the verified tag with generated notes."""
    fixture = {"release create v0.51.0": ""}

    result = release(tmp_path, fixture, "v0.51.0", "false")

    assert result.process.returncode == 0, result.log
    assert result.outputs == {"created": "true"}
    arguments = result.payload("release create v0.51.0")
    assert isinstance(arguments, list)
    assert "--verify-tag" in arguments
    assert "--generate-notes" in arguments
    assert "--prerelease" not in arguments
    assert "--latest=false" not in arguments
    assert arguments[arguments.index("--title") + 1] == "v0.51.0"


def test_a_prerelease_release_is_marked_and_not_latest(tmp_path: Path) -> None:
    """A prerelease tag gets a GitHub release marked prerelease and never the latest."""
    fixture = {"release create v0.2.0-rc.8": ""}

    result = release(tmp_path, fixture, "v0.2.0-rc.8", "true")

    assert result.process.returncode == 0, result.log
    assert result.outputs == {"created": "true"}
    arguments = result.payload("release create v0.2.0-rc.8")
    assert isinstance(arguments, list)
    assert "--prerelease" in arguments
    assert "--latest=false" in arguments
    assert "--verify-tag" in arguments
    assert arguments[arguments.index("--title") + 1] == "v0.2.0-rc.8"


def test_an_existing_release_is_left_alone(tmp_path: Path) -> None:
    """A release that already exists is not created twice."""
    fixture = {"release view v0.51.0": {}}

    result = release(tmp_path, fixture, "v0.51.0", "false")

    assert result.process.returncode == 0, result.log
    assert result.outputs == {"created": "false"}
    assert result.requested() == ["release view v0.51.0"]


def credentials(tmp_path: Path, **env: str) -> Result:
    """Run the credential check.

    Args:
        tmp_path: A scratch directory.
        **env: CLIENT_ID, HAS_KEY and ENVIRONMENT.

    Returns:
        The finished step.
    """
    return run_step(tmp_path, "tag", "credentials", {}, **env)


def test_present_credentials_pass_the_client_id_on(tmp_path: Path) -> None:
    """With a key and a client id the check outputs the id for the token."""
    result = credentials(
        tmp_path, CLIENT_ID="Iv23example", HAS_KEY="true", ENVIRONMENT="release-tag"
    )

    assert result.process.returncode == 0, result.log
    assert result.outputs == {"client-id": "Iv23example"}


def test_missing_credentials_name_the_environment(tmp_path: Path) -> None:
    """Both missing pieces are reported in one run, naming where to set them."""
    result = credentials(tmp_path, CLIENT_ID="", HAS_KEY="false", ENVIRONMENT="release-tag")

    assert result.process.returncode == 1
    assert (
        "RELEASE_TAG_APP_PRIVATE_KEY secret in the 'release-tag' Environment" in result.log
    )
    assert "'secrets: inherit'" in result.log
    assert "RELEASE_TAG_APP_CLIENT_ID variable" in result.log
    assert "client-id" not in result.outputs


def test_the_interface_defaults() -> None:
    """Nothing is required, and the defaults tag only the version and create a release."""
    call = workflow()[True]["workflow_call"]
    inputs = call["inputs"]
    assert [name for name, spec in inputs.items() if spec.get("required")] == []
    assert inputs["environment"]["default"] == "release-tag"
    assert inputs["app-client-id"]["default"] == ""
    assert inputs["major-tag"]["default"] is False
    assert inputs["create-release"]["default"] is True
    assert call["secrets"] == {
        "RELEASE_TAG_APP_PRIVATE_KEY": call["secrets"]["RELEASE_TAG_APP_PRIVATE_KEY"]
    }
    assert call["secrets"]["RELEASE_TAG_APP_PRIVATE_KEY"]["required"] is False
    assert set(call["outputs"]) == {"result", "tag", "prerelease"}
    assert (
        call["outputs"]["prerelease"]["value"]
        == "${{ jobs.detect.outputs.prerelease }}"
    )


def test_the_tagging_steps_read_the_prerelease_flag() -> None:
    """The major tag and release steps both see whether the tag is a prerelease."""
    assert workflow()["jobs"]["detect"]["outputs"]["prerelease"] == (
        "${{ steps.detect.outputs.prerelease }}"
    )
    for step_id in ("major", "release"):
        assert step("tag", step_id)["env"]["PRERELEASE"] == (
            "${{ needs.detect.outputs.prerelease }}"
        )


def test_only_the_tagging_job_binds_the_environment() -> None:
    """Detection runs outside the Environment; the key is reachable only on a release."""
    jobs = workflow()["jobs"]
    assert "environment" not in jobs["detect"]
    assert jobs["tag"]["environment"] == "${{ inputs.environment }}"
    assert "'release'" in jobs["tag"]["if"]
    assert "'already-tagged'" in jobs["tag"]["if"]
    assert "not-a-release" not in jobs["tag"]["if"]


def test_writes_use_only_the_app_token() -> None:
    """The default token only reads; every tag and release write uses the App token."""
    document = workflow()
    assert document["permissions"] == {"contents": "read"}
    for job in document["jobs"].values():
        assert job["permissions"] == {"contents": "read"}
    token = step("tag", "token")
    assert re.fullmatch(r"actions/create-github-app-token@[0-9a-f]{40}", token["uses"])
    assert token["with"]["permission-contents"] == "write"
    assert token["with"]["private-key"] == "${{ secrets.RELEASE_TAG_APP_PRIVATE_KEY }}"
    assert token["with"]["client-id"] == "${{ steps.credentials.outputs.client-id }}"
    for step_id in ("tag", "major", "release"):
        assert step("tag", step_id)["env"]["GH_TOKEN"] == "${{ steps.token.outputs.token }}"
    assert step("detect", "detect")["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert step("tag", "head")["env"]["GH_TOKEN"] == "${{ github.token }}"


def tag_group() -> str:
    """Return the concurrency group of the tagging job.

    Returns:
        The group expression.
    """
    group = workflow()["jobs"]["tag"]["concurrency"]["group"]
    assert isinstance(group, str)
    return group


def test_runs_queue_instead_of_cancelling() -> None:
    """Two release pushes in a row both tag, one after the other, per repository."""
    document = workflow()
    concurrency = document["jobs"]["tag"]["concurrency"]
    assert concurrency["cancel-in-progress"] is False
    assert concurrency["group"] == "${{ format('release-tag-{0}', github.repository) }}"
    assert "concurrency" not in document
    assert "concurrency" not in document["jobs"]["detect"]


def test_the_tag_group_never_matches_a_caller_group() -> None:
    """No caller holds the tagging job's group, so the queued job cannot deadlock."""
    blocks = re.findall(r"```yaml\n(.*?)```", README.read_text(encoding="utf-8"), re.DOTALL)
    callers = [
        yaml.safe_load(CALLER.read_text(encoding="utf-8")),
        yaml.safe_load((WORKFLOWS / "auto-release.yml").read_text(encoding="utf-8")),
        *(yaml.safe_load(block) for block in blocks if "release-tag.yml@v3" in block),
    ]
    for document in callers:
        assert document["concurrency"]["group"] != tag_group()
        assert "release-tag-" not in document["concurrency"]["group"]


def head(tmp_path: Path, branch_sha: str) -> Result:
    """Run the default branch head check with main at a given commit.

    Args:
        tmp_path: A scratch directory.
        branch_sha: The commit main points at.

    Returns:
        The finished step.
    """
    fixture = {
        f"GET repos/{REPO}/git/ref/heads/main": {
            "ref": "refs/heads/main",
            "object": {"type": "commit", "sha": branch_sha},
        }
    }
    return run_step(
        tmp_path, "tag", "head", fixture, TAG="v0.51.0", DEFAULT_BRANCH="main"
    )


def test_a_release_still_at_the_head_of_main_is_tagged(tmp_path: Path) -> None:
    """The check passes when main still points at the release commit."""
    result = head(tmp_path, SHA)

    assert result.process.returncode == 0, result.log
    assert result.requested() == [f"GET repos/{REPO}/git/ref/heads/main"]
    assert "::error::" not in result.log


def test_a_release_main_has_moved_past_fails_clearly(tmp_path: Path) -> None:
    """When main moved on, the run fails naming PLAT-781 and writes nothing."""
    result = head(tmp_path, OTHER)

    assert result.process.returncode == 1
    assert "::error::PLAT-781: main moved past " + SHA in result.log
    assert "Cut the release again" in result.log
    assert "deliberately skipped" in result.log
    assert all(key.startswith("GET ") for key in result.requested())


def test_the_head_check_runs_first_and_only_for_a_new_tag() -> None:
    """The check precedes the token, and an already-tagged rerun skips it."""
    steps = workflow()["jobs"]["tag"]["steps"]
    ids = [entry.get("id") for entry in steps]
    assert ids.index("head") == 0
    assert ids.index("head") < ids.index("token") < ids.index("tag")
    check = step("tag", "head")
    assert check["if"] == "needs.detect.outputs.result == 'release'"
    assert check["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert check["env"]["DEFAULT_BRANCH"] == "${{ github.event.repository.default_branch }}"


def test_this_repository_tags_its_own_releases_and_moves_v3() -> None:
    """release.yml calls the local workflow on pushes to main with the major tag on."""
    document = yaml.safe_load(CALLER.read_text(encoding="utf-8"))
    assert document[True] == {"push": {"branches": ["main"]}}
    assert document["permissions"] == {"contents": "read"}
    assert document["concurrency"]["group"] != tag_group()
    job = document["jobs"]["release-tag"]
    assert job["uses"] == "./.github/workflows/release-tag.yml"
    assert job["with"] == {"major-tag": True}
    assert job["secrets"] == "inherit"
    assert job["permissions"] == {"contents": "read"}


def test_the_documented_caller_inherits_secrets() -> None:
    """The README caller runs on pushes to main and passes secrets: inherit."""
    blocks = re.findall(r"```yaml\n(.*?)```", README.read_text(encoding="utf-8"), re.S)
    callers = [block for block in blocks if "release-tag.yml@v3" in block]
    assert callers, "README has no release-tag.yml caller example"
    document = yaml.safe_load(callers[0])
    assert document[True] == {"push": {"branches": ["main"]}}
    job = document["jobs"]["release-tag"]
    assert job["secrets"] == "inherit"
    assert job["permissions"] == {"contents": "read"}
