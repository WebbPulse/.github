"""Test output uploads go through the scan, and CodeArtifact tokens stay in the install step (PLAT-1023)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import playwright_report_diff

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
UPLOAD_ACTION = "actions/upload-artifact"
SCANNED_SUFFIX = "/actions/scanned-upload"
CREDENTIAL_TO_ENV = re.compile(r"(?i)(?:password|token|secret)[a-z0-9_]*\}?=.*(?<!\\)\$\{?GITHUB_ENV\b")


def load(path: Path) -> dict[str, object]:
    """Load one workflow or action file.

    Args:
        path: The file.

    Returns:
        The parsed document.
    """
    return cast("dict[str, object]", yaml.safe_load(path.read_text(encoding="utf-8")))


def job_steps(workflow: str, job: str) -> list[dict[str, object]]:
    """Return the steps of one job.

    Args:
        workflow: The workflow file name.
        job: The job id.

    Returns:
        The job's steps.
    """
    jobs = cast("dict[str, dict[str, object]]", load(WORKFLOWS / workflow)["jobs"])
    return cast("list[dict[str, object]]", jobs[job]["steps"])


def named(steps: list[dict[str, object]], name: str) -> dict[str, object]:
    """Return the one step with the given name.

    Args:
        steps: The steps to search.
        name: The step name.

    Returns:
        The step.
    """
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, name
    return matches[0]


def inputs(step: dict[str, object]) -> dict[str, object]:
    """Return a step's `with` mapping.

    Args:
        step: The step.

    Returns:
        Its inputs, empty when it has none.
    """
    return cast("dict[str, object]", step.get("with") or {})


RAW_UPLOAD_ALLOWLIST: dict[tuple[str, str, str], str] = {}


@pytest.mark.parametrize("workflow", ["e2e.yml", "e2e-local.yml", "python-ci.yml", "typescript-ci.yml"])
def test_no_test_output_is_uploaded_directly(workflow: str) -> None:
    """Every upload in the shared test workflows goes through the scan.

    A raw upload is allowed only for pure JSON metadata the workflow writes itself, and only as an
    entry in RAW_UPLOAD_ALLOWLIST keyed by workflow, job and step name, whose value says why.
    """
    jobs = cast("dict[str, dict[str, object]]", load(WORKFLOWS / workflow)["jobs"])
    direct = [
        f"{job}: {step.get('name')}"
        for job, body in jobs.items()
        for step in cast("list[dict[str, object]]", body.get("steps") or [])
        if str(step.get("uses", "")).startswith(UPLOAD_ACTION)
        and (workflow, job, str(step.get("name"))) not in RAW_UPLOAD_ALLOWLIST
    ]
    assert direct == []
    assert all(reason.strip() for reason in RAW_UPLOAD_ALLOWLIST.values())


@pytest.mark.parametrize(
    ("workflow", "setup"),
    [
        ("python-ci.yml", "./.python-ci-tooling/actions/python-ci-setup"),
        ("typescript-ci.yml", "./.typescript-ci-tooling/actions/typescript-ci-setup"),
    ],
)
def test_ci_uploads_scan_for_the_setup_credentials(workflow: str, setup: str) -> None:
    """In a job that reaches CodeArtifact, each upload scans for the token and the role's keys by value."""
    jobs = cast("dict[str, dict[str, object]]", load(WORKFLOWS / workflow)["jobs"])
    wired = 0
    for body in jobs.values():
        steps = cast("list[dict[str, object]]", body.get("steps") or [])
        setups = [step for step in steps if step.get("uses") == setup]
        uploads = [step for step in steps if str(step.get("uses", "")).endswith(SCANNED_SUFFIX)]
        if not setups or not uploads:
            continue
        assert setups[0]["id"] == "ci-setup"
        for step in uploads:
            environment = cast("dict[str, str]", step["env"])
            known = str(inputs(step)["known-secret-env"])
            for name, output in (
                ("SCAN_CODEARTIFACT_TOKEN", "codeartifact-token"),
                ("SCAN_AWS_ACCESS_KEY_ID", "aws-access-key-id"),
                ("SCAN_AWS_SECRET_ACCESS_KEY", "aws-secret-access-key"),
                ("SCAN_AWS_SESSION_TOKEN", "aws-session-token"),
            ):
                assert environment[name] == f"${{{{ steps.ci-setup.outputs.{output} }}}}"
                assert f"'{name}'" in known
            wired += 1
    assert wired > 0


@pytest.mark.parametrize("path", ["actions/python-ci-setup/action.yml", "actions/typescript-ci-setup/action.yml"])
def test_the_setup_actions_expose_their_credentials_for_the_scan(path: str) -> None:
    """Each setup action outputs the masked token and the role's keys so the caller's uploads can scan for them."""
    outputs = cast("dict[str, dict[str, str]]", load(ROOT / path)["outputs"])
    assert set(outputs) == {"codeartifact-token", "aws-access-key-id", "aws-secret-access-key", "aws-session-token"}
    for name in ("aws-access-key-id", "aws-secret-access-key", "aws-session-token"):
        assert outputs[name]["value"] == f"${{{{ steps.codeartifact-aws.outputs.{name} }}}}"
    step = outputs["codeartifact-token"]["value"].split(".")[1]
    producer = next(item for item in action_steps(path) if item.get("id") == step)
    run = str(producer["run"])
    assert run.index('echo "::add-mask::$TOKEN"') < run.index('echo "codeartifact-token=$TOKEN" >> "$GITHUB_OUTPUT"')


def test_e2e_local_clears_the_npm_token_after_the_frontend_install() -> None:
    """The npm token stays for the frontend install, is gone before the build and suite, and is scanned for."""
    steps = job_steps("e2e-local.yml", "e2e-local")
    login = named(steps, "Log in to CodeArtifact for npm")
    assert login["id"] == "codeartifact-npm"
    assert str(login["run"]).index('echo "::add-mask::$TOKEN"') < str(login["run"]).index('echo "token=$TOKEN"')
    order = [str(step.get("name")) for step in steps]
    assert ":_authToken=/d" in str(named(steps, "Remove the npm login")["run"])
    assert order.index("Remove the npm login") == order.index("Install the frontend dependencies") + 1
    assert order.index("Remove the npm login") < order.index("Build the SPA") < order.index("Run the suite")
    for name in (
        "Upload the affected test report",
        "Upload the browser artifacts",
        "Upload the junit report",
        "Upload the stack logs",
    ):
        step = named(steps, name)
        assert cast("dict[str, str]", step["env"])["SCAN_CODEARTIFACT_NPM_TOKEN"] == (
            "${{ steps.codeartifact-npm.outputs.token }}"
        )
        assert "'SCAN_CODEARTIFACT_NPM_TOKEN'" in str(inputs(step)["known-secret-env"])


@pytest.mark.parametrize(
    ("workflow", "job", "name"),
    [
        ("python-ci.yml", "discover", "Share the planned durations with the shards"),
        ("python-ci.yml", "domain-tests", "Upload the coverage report"),
        ("python-ci.yml", "shared-tests", "Upload the coverage report"),
        ("typescript-ci.yml", "vitest-plan", "Upload the shard plan"),
        ("typescript-ci.yml", "vitest-shards", "Upload the shard report"),
        ("typescript-ci.yml", "playwright", "Upload the shard blob report"),
    ],
)
def test_an_artifact_a_later_job_needs_fails_closed(workflow: str, job: str, name: str) -> None:
    """A withheld coverage or shard artifact fails its job, so the gate downstream never passes on it."""
    step = named(job_steps(workflow, job), name)
    assert str(step["uses"]).endswith(SCANNED_SUFFIX)
    assert inputs(step)["enforce"] == "true"
    assert "scanned-upload-tooling" not in str(step.get("if", ""))


@pytest.mark.parametrize("job", ["domain-tests", "shared-tests"])
def test_the_junit_report_cannot_withhold_the_coverage_data(job: str) -> None:
    """A test ID that quotes a fake credential withholds the report only, and warns."""
    steps = job_steps("python-ci.yml", job)
    coverage = inputs(named(steps, "Upload the coverage report"))
    report = inputs(named(steps, "Upload the test report"))
    assert "pytest-" not in str(coverage["path"])
    assert report["path"] == "${{ inputs.working-directory }}/pytest-${{ matrix.label }}.xml"
    assert not str(report["name"]).startswith("coverage-")
    assert "enforce" not in report


@pytest.mark.parametrize(
    ("workflow", "job", "names"),
    [
        ("e2e.yml", "e2e", ["Upload the browser artifacts", "Upload the junit report"]),
        (
            "e2e-local.yml",
            "e2e-local",
            [
                "Upload the affected test report",
                "Upload the browser artifacts",
                "Upload the junit report",
                "Upload the stack logs",
            ],
        ),
    ],
)
def test_e2e_uploads_scan_for_the_codeartifact_token(workflow: str, job: str, names: list[str]) -> None:
    """The install step hands its token to the uploads only, which scan for it by value."""
    steps = job_steps(workflow, job)
    install = named(steps, "Install the e2e dependency group")
    assert install["id"] == "e2e-install"
    assert 'echo "codeartifact-token=$TOKEN" >> "$GITHUB_OUTPUT"' in str(install["run"])
    for name in names:
        step = named(steps, name)
        environment = cast("dict[str, str]", step["env"])
        assert environment["SCAN_CODEARTIFACT_TOKEN"] == "${{ steps.e2e-install.outputs.codeartifact-token }}"
        known = str(inputs(step)["known-secret-env"])
        assert "'SCAN_CODEARTIFACT_TOKEN'" in known
        prefix = "SCAN_" if workflow == "e2e-local.yml" else ""
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
            assert f"'{prefix}{name}'" in known


@pytest.mark.parametrize(
    ("job", "name"),
    [
        ("e2e", "Upload the browser artifacts"),
        ("e2e", "Upload the junit report"),
        ("zap-baseline", "Upload the ZAP reports"),
    ],
)
def test_e2e_uploads_still_scan_for_the_environment_role(job: str, name: str) -> None:
    """The deployed suite keeps its AWS credentials, so each upload names them."""
    known = str(inputs(named(job_steps("e2e.yml", job), name))["known-secret-env"])
    assert "'AWS_ACCESS_KEY_ID'" in known
    assert "'AWS_SECRET_ACCESS_KEY'" in known
    assert "'AWS_SESSION_TOKEN'" in known


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/e2e.yml",
        ".github/workflows/e2e-local.yml",
        ".github/workflows/mutation.yml",
        ".github/workflows/container-image.yml",
        "actions/python-ci-setup/action.yml",
        "actions/typescript-ci-setup/action.yml",
    ],
)
def test_no_credential_is_written_to_the_job_environment(path: str) -> None:
    """No script hands a password or token to every later step through `$GITHUB_ENV`."""
    lines = (ROOT / path).read_text(encoding="utf-8").splitlines()
    assert [line.strip() for line in lines if CREDENTIAL_TO_ENV.search(line)] == []


def codeartifact_configure(steps: list[dict[str, object]]) -> dict[str, object]:
    """Return the step that assumes the CodeArtifact role.

    Args:
        steps: The steps to search.

    Returns:
        The step with id `codeartifact-aws`.
    """
    matches = [step for step in steps if step.get("id") == "codeartifact-aws"]
    assert len(matches) == 1
    return matches[0]


def action_steps(path: str) -> list[dict[str, object]]:
    """Return the steps of one composite action.

    Args:
        path: The action file, relative to the repository root.

    Returns:
        The action's steps.
    """
    runs = cast("dict[str, object]", load(ROOT / path)["runs"])
    return cast("list[dict[str, object]]", runs["steps"])


def codeartifact_steps(source: str) -> list[dict[str, object]]:
    """Return the steps that sign in to CodeArtifact, from an action or a workflow's job.

    Args:
        source: An action's path from the repository root, or a workflow file name.

    Returns:
        The steps of the action, or of the first job that assumes the CodeArtifact role.
    """
    if source.startswith("actions/"):
        return action_steps(source)
    jobs = cast("dict[str, dict[str, object]]", load(WORKFLOWS / source)["jobs"])
    candidates = [cast("list[dict[str, object]]", body.get("steps") or []) for body in jobs.values()]
    return next(steps for steps in candidates if any(step.get("id") == "codeartifact-aws" for step in steps))


@pytest.mark.parametrize(
    ("source", "consumers"),
    [
        ("e2e-local.yml", ["Log in to CodeArtifact for npm", "Install the e2e dependency group"]),
        ("mutation.yml", ["Log in to CodeArtifact for npm", "Install the project"]),
        ("actions/python-ci-setup/action.yml", ["Install dependencies"]),
        ("actions/typescript-ci-setup/action.yml", ["Log in to CodeArtifact for npm"]),
    ],
)
def test_the_codeartifact_role_reaches_only_its_consumers(source: str, consumers: list[str]) -> None:
    """The role's credentials are step outputs passed to the login and install steps, not job env."""
    steps = codeartifact_steps(source)
    configure = inputs(codeartifact_configure(steps))
    assert configure["output-credentials"] is True
    assert configure["output-env-credentials"] is False
    for name in consumers:
        environment = cast("dict[str, str]", named(steps, name)["env"])
        assert environment["AWS_SESSION_TOKEN"] == "${{ steps.codeartifact-aws.outputs.aws-session-token }}"


@pytest.mark.parametrize(
    ("workflow", "job", "suite"),
    [
        ("typescript-ci.yml", "typescript-ci", "Unit tests"),
        ("typescript-ci.yml", "playwright", "Run Playwright tests"),
        ("typescript-ci.yml", "playwright-report", "Merge the Playwright reports"),
        ("typescript-ci.yml", "property-tests", "Run the property tests"),
        ("typescript-ci.yml", "vitest-shards", "Unit tests"),
        ("typescript-ci.yml", "vitest-report", "Merge the unit test reports"),
        ("mutation.yml", "mutation", "Run Stryker"),
    ],
)
def test_the_npm_login_is_gone_before_the_tests_run(workflow: str, job: str, suite: str) -> None:
    """The npm token leaves the npm config between the install and the first test step."""
    order = [str(step.get("name")) for step in job_steps(workflow, job)]
    assert ":_authToken=/d" in str(named(job_steps(workflow, job), "Remove the npm login")["run"])
    install = "Install the project" if workflow == "mutation.yml" else "Set up Node.js and install dependencies"
    assert order.index(install) < order.index("Remove the npm login") < order.index(suite)


FAKE_COOKIE_LINE = "+Cookie: session=" + "Zk3vQ9xLm2Rt7Wp5" * 3
PLAYWRIGHT_STUB = """
import json, os, pathlib, zipfile
event = os.environ.get("GITHUB_EVENT_PATH")
metadata = {"gitCommit": {"hash": "abc"}}
if event:
    metadata["gitDiff"] = os.environ["FAKE_DIFF"]
line = json.dumps({"method": "onConfigure", "params": {"config": {"metadata": metadata}}})
with zipfile.ZipFile(pathlib.Path(os.environ["BLOBS"], "report-2.zip"), "w") as archive:
    archive.writestr("report.jsonl", line)
"""


def run_shell(script: str, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run a workflow step's script the way the runner does.

    Args:
        script: The step's `run` text.
        environment: Variables added to a bare environment.

    Returns:
        The finished process.
    """
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        env={"PATH": os.environ["PATH"], **environment},
        capture_output=True,
        text=True,
        check=False,
    )


def scan(directory: Path, tmp_path: Path, enforce: str) -> subprocess.CompletedProcess[str]:
    """Run the real upload scan on a directory.

    Args:
        directory: The directory to scan.
        tmp_path: Where the runner files go.
        enforce: The action's enforce input.

    Returns:
        The finished scan.
    """
    runner = tmp_path / "runner"
    runner.mkdir()
    return subprocess.run(
        [sys.executable, "-I", str(ROOT / "actions" / "scanned-upload" / "scan.py")],
        env={
            "PATH": os.environ["PATH"],
            "SCAN_PATHS": str(directory),
            "SCAN_KNOWN_SECRET_ENV": "",
            "SCAN_ENFORCE": enforce,
            "RUNNER_TEMP": str(runner),
            "GITHUB_WORKSPACE": str(tmp_path),
            "GITHUB_OUTPUT": str(runner / "output"),
            "GITHUB_STEP_SUMMARY": str(runner / "summary"),
        },
        capture_output=True,
        text=True,
        check=False,
    )


def write_shard_report(tmp_path: Path, *, keep_event: bool) -> Path:
    """Run the workflow's Playwright step with a stub that captures the diff as Playwright does.

    Args:
        tmp_path: The test's directory.
        keep_event: Whether to run the stub without the workflow's own step script.

    Returns:
        The directory holding the shard's blob report.
    """
    blobs = tmp_path / "blobs"
    blobs.mkdir()
    stub = tmp_path / "stub.py"
    stub.write_text(PLAYWRIGHT_STUB, encoding="utf-8")
    step = named(job_steps("typescript-ci.yml", "playwright"), "Run Playwright tests")
    script = 'eval "$PLAYWRIGHT_COMMAND"' if keep_event else str(step["run"])
    done = run_shell(
        script,
        {
            "PLAYWRIGHT_COMMAND": f"'{sys.executable}' '{stub}'",
            "GITHUB_EVENT_PATH": str(tmp_path / "event.json"),
            "FAKE_DIFF": FAKE_COOKIE_LINE,
            "BLOBS": str(blobs),
        },
    )
    assert done.returncode == 0, done.stderr
    return blobs


def test_a_diff_with_a_fake_credential_does_not_reach_the_scan(tmp_path: Path) -> None:
    """The workflow's step keeps the diff out of the report, so the report is clean and has no gitDiff."""
    blobs = write_shard_report(tmp_path, keep_event=False)
    assert playwright_report_diff.main([str(blobs)]) == 0
    done = scan(blobs, tmp_path, "true")
    assert done.returncode == 0, done.stdout


def test_a_withheld_shard_report_fails_its_job_and_names_the_rule(tmp_path: Path) -> None:
    """A report the scan withholds fails the shard with an error naming the shard's file and the rule."""
    blobs = write_shard_report(tmp_path, keep_event=True)
    assert playwright_report_diff.main([str(blobs)]) == 1
    done = scan(blobs, tmp_path, "true")
    assert done.returncode == 1
    errors = [line for line in done.stdout.splitlines() if line.startswith("::error")]
    assert any("report-2.zip" in line and "cookie" in line for line in errors), done.stdout
    assert "Zk3vQ9xLm2Rt7Wp5" not in done.stdout + done.stderr


@pytest.mark.parametrize("name", ["Upload the Playwright JSON report", "Upload the Playwright report"])
def test_every_sharded_playwright_upload_reports_a_withheld_file_as_an_error(name: str) -> None:
    """With shards a withheld report is an error; without them the mode is unchanged."""
    step = named(job_steps("typescript-ci.yml", "playwright"), name)
    assert inputs(step)["enforce"] == "${{ inputs.playwright-shards != 1 }}"


def test_the_report_diff_check_needs_a_report(tmp_path: Path) -> None:
    """An empty download is a failure, not a pass."""
    assert playwright_report_diff.main([str(tmp_path)]) == 1


def test_the_report_diff_check_reads_json_reports(tmp_path: Path) -> None:
    """A diff nested in a JSON report is found."""
    (tmp_path / "results-1.json").write_text(json.dumps({"config": {"metadata": {"gitDiff": ""}}}), encoding="utf-8")
    assert playwright_report_diff.main([str(tmp_path)]) == 1


@pytest.mark.parametrize(
    ("reports", "shards", "code", "found", "annotation"),
    [
        ([], "success", 0, "false", "::notice::"),
        ([], "failure", 1, "false", "::error::"),
        (["report-1.zip"], "success", 0, "true", ""),
        (["report-1.zip"], "failure", 0, "true", ""),
    ],
)
def test_the_merge_skips_only_when_no_shard_wrote_a_report(
    tmp_path: Path, reports: list[str], shards: str, code: int, found: str, annotation: str
) -> None:
    """Nothing to merge is clean only when every shard passed, so a withheld report never ends green."""
    if reports:
        (tmp_path / "playwright-blobs").mkdir()
    for name in reports:
        (tmp_path / "playwright-blobs" / name).write_bytes(b"")
    output = tmp_path / "output"
    step = named(job_steps("typescript-ci.yml", "playwright-report"), "Look for shard reports")
    assert step["env"] == {"SHARDS_RESULT": "${{ needs.playwright.result }}"}
    done = run_shell(
        str(step["run"]), {"RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output), "SHARDS_RESULT": shards}
    )
    assert done.returncode == code
    assert output.read_text(encoding="utf-8") == f"found={found}\n"
    assert done.stdout.startswith(annotation)
    assert bool(done.stdout) is bool(annotation)


def test_the_merge_and_its_upload_run_only_on_found_reports() -> None:
    """Both steps after the guard depend on it."""
    steps = job_steps("typescript-ci.yml", "playwright-report")
    for name in ("Merge the Playwright reports", "Upload the Playwright report"):
        assert "steps.blobs.outputs.found == 'true'" in str(named(steps, name)["if"])


@pytest.mark.parametrize(
    "source",
    ["e2e-local.yml", "mutation.yml", "actions/python-ci-setup/action.yml", "actions/typescript-ci-setup/action.yml"],
)
def test_the_later_steps_keep_the_region_without_the_credentials(source: str, tmp_path: Path) -> None:
    """Tests that build an AWS client without a region still find the one the role step used to export."""
    steps = codeartifact_steps(source)
    step = named(steps, "Keep the region for the later steps")
    assert step["if"] == codeartifact_configure(steps)["if"]
    assert step["env"] == {"REGION": inputs(codeartifact_configure(steps))["aws-region"]}
    written = tmp_path / "env"
    done = run_shell(str(step["run"]), {"REGION": "us-west-2", "GITHUB_ENV": str(written)})
    assert done.returncode == 0, done.stderr
    assert written.read_text(encoding="utf-8") == "AWS_REGION=us-west-2\nAWS_DEFAULT_REGION=us-west-2\n"


def test_the_backend_starts_from_the_installed_environment() -> None:
    """The index password is gone by then, so the default command must not resolve again."""
    triggers = cast("dict[object, dict[str, dict[str, dict[str, dict[str, str]]]]]", load(WORKFLOWS / "e2e-local.yml"))
    default = triggers[True]["workflow_call"]["inputs"]["backend-start-command"]["default"]
    assert default.startswith("uv run --no-sync ")


def test_repo_ci_checks_the_fixture_reports_for_a_diff() -> None:
    """CI reads the real reports the sharded fixture call uploaded, and the gate waits for it."""
    jobs = cast("dict[str, dict[str, object]]", load(WORKFLOWS / "ci.yml")["jobs"])
    assert jobs["playwright-report-diff"]["needs"] == ["typescript-ci-shards"]
    assert "playwright-report-diff" in cast("list[str]", jobs["all-checks-passed"]["needs"])
