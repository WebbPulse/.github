"""Tests for tools/e2e-artifact-scrub/scrub.py and the e2e.yml step that runs it before the uploads."""

from __future__ import annotations

import gzip
import io
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from test_e2e import GATE_KEY_ID_AWS, publish_check, suite_job, suite_step
from test_plat752_signed_in_read_only import evaluate

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "e2e-artifact-scrub" / "scrub.py"
sys.path.insert(0, str(TOOL.parent))

import scrub  # noqa: E402

STEP = "Scrub the access gate value from the artifacts"
UPLOADS = ("Upload the browser artifacts", "Upload the junit report")
PARAMETER = "/example/staging/access-gate/origin-verify"
VALUE = "synthetic0123456789abcdefORIGINverify"


def zipped(entries: dict[str, bytes]) -> bytes:
    """A deflated zip of the entries, so no value in it is readable without opening it."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def entries_of(data: bytes) -> dict[str, bytes]:
    """The content of every entry in a zip."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
        return {name: archive.read(name) for name in archive.namelist()}


def write_junit(workspace: Path) -> Path:
    """Write a junit report whose failure text holds the value twice."""
    junit = workspace / "e2e-results.xml"
    junit.write_text(
        f'<testsuite tests="1"><testcase name="t"><failure message="{VALUE}">'
        f"{{'x-origin-verify': '{VALUE}'}}</failure></testcase></testsuite>",
        encoding="utf-8",
    )
    return junit


def write_trace(workspace: Path) -> Path:
    """Write a trace.zip with the value in its network, trace and nested zip entries."""
    trace = workspace / "e2e-browser-artifacts" / "test-login" / "trace.zip"
    trace.parent.mkdir(parents=True)
    trace.write_bytes(
        zipped(
            {
                "trace.network": f'{{"name":"x-origin-verify","value":"{VALUE}"}}\n'.encode() * 50,
                "trace.trace": f'{{"params":{{"headers":"{VALUE}"}}}}\n'.encode(),
                "resources/inner.zip": zipped({"deep.trace": VALUE.encode()}),
                "resources/page.png": b"\x89PNG untouched",
            }
        )
    )
    return trace


def run_step(workspace: Path, ssm_answer: str = VALUE, parameter: str = PARAMETER) -> subprocess.CompletedProcess[str]:
    """Run the scrub step's script as the runner does, with aws stubbed.

    Args:
        workspace: The job's workspace. The aws calls are logged to `aws.log` beside it.
        ssm_answer: What the stubbed get-parameter prints, or ``<denied>`` for a refused call.
        parameter: The gate parameter name the job carries.

    Returns:
        The finished process.
    """
    tools = workspace.parent / "bin"
    tools.mkdir()
    stub = workspace.parent / "aws.py"
    stub.write_text(GATE_KEY_ID_AWS, encoding="utf-8")
    for name, command in {"aws": f'"{sys.executable}" "{stub}"', "python3": f'"{sys.executable}"'}.items():
        wrapper = tools / name
        wrapper.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    (workspace.parent / "aws.log").write_text("", encoding="utf-8")
    tooling = workspace / ".live-alias-tooling" / "tools" / "e2e-artifact-scrub"
    tooling.mkdir(parents=True)
    shutil.copy(TOOL, tooling)
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(  # noqa: S603
        [bash, "-c", str(suite_step(STEP)["run"])],
        cwd=workspace,
        env={
            "PATH": f"{tools}:/usr/bin:/bin",
            "AWS_LOG": str(workspace.parent / "aws.log"),
            "SSM_ANSWER": ssm_answer,
            "E2E_GATE_SSM_PARAMETER": parameter,
            "JUNIT_PATH": "./e2e-results.xml",
            "BROWSER_ARTIFACTS": "./e2e-browser-artifacts",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """An empty job workspace."""
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def test_the_junit_report_and_nested_trace_are_scrubbed(workspace: Path) -> None:
    """Every occurrence becomes ***, other content survives, and only counts are printed."""
    junit = write_junit(workspace)
    trace = write_trace(workspace)
    result = run_step(workspace)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "Artifact scrub: 54 occurrence(s) replaced in 2 of 2 file(s).\n"
    assert VALUE not in result.stderr
    assert junit.read_text(encoding="utf-8").count("***") == 2
    assert VALUE not in junit.read_text(encoding="utf-8")
    entries = entries_of(trace.read_bytes())
    assert entries["trace.network"] == b'{"name":"x-origin-verify","value":"***"}\n' * 50
    assert entries["trace.trace"] == b'{"params":{"headers":"***"}}\n'
    assert entries_of(entries["resources/inner.zip"]) == {"deep.trace": b"***"}
    assert entries["resources/page.png"] == b"\x89PNG untouched"
    assert not [path for path in workspace.rglob("*") if path.is_file() and VALUE.encode() in path.read_bytes()]


def test_a_failure_partway_through_fails_the_step(workspace: Path) -> None:
    """A damaged trace stops the step after the files before it were scrubbed."""
    write_junit(workspace)
    trace = write_trace(workspace)
    damaged = trace.parent.parent / "z-broken.zip"
    damaged.write_bytes(b"PK\x03\x04 truncated")
    result = run_step(workspace)
    assert result.returncode == 1
    assert entries_of(trace.read_bytes())["trace.trace"] == b'{"params":{"headers":"***"}}\n'
    assert "::error::Artifact scrub failed" in result.stdout
    assert "z-broken.zip (BadZipFile)" in result.stdout
    assert VALUE not in result.stdout + result.stderr


@pytest.mark.parametrize("answer", ["<denied>", ""])
def test_an_unreadable_value_fails_the_step(workspace: Path, answer: str) -> None:
    """Artifacts that cannot be checked are not safe to upload."""
    write_junit(workspace)
    result = run_step(workspace, ssm_answer=answer)
    assert result.returncode != 0
    assert "::error::Artifact scrub failed" in result.stdout


def test_a_run_without_a_gate_changes_nothing(workspace: Path) -> None:
    """Production has no gate value, so the step passes, reads no parameter and edits no file."""
    junit = write_junit(workspace)
    before = junit.read_bytes()
    result = run_step(workspace, parameter="")
    assert result.returncode == 0, result.stderr
    assert junit.read_bytes() == before
    assert (workspace.parent / "aws.log").read_text(encoding="utf-8") == ""


def test_a_run_that_wrote_no_artifacts_passes(workspace: Path) -> None:
    """A job that failed before the suite, perhaps before its role, has nothing to scrub."""
    result = run_step(workspace, ssm_answer="<denied>")
    assert result.returncode == 0, result.stderr
    assert (workspace.parent / "aws.log").read_text(encoding="utf-8") == ""


def test_a_value_left_after_the_scrub_fails(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second scan reads the files itself rather than trusting the replacement."""
    junit = write_junit(workspace)
    monkeypatch.setattr(scrub, "scrub_bytes", lambda _name, data, _secrets: (data, 0))
    with pytest.raises(scrub.ScrubError, match=r"^1 file\(s\) still hold a value"):
        scrub.scrub([junit], scrub.needles([VALUE]))


@pytest.mark.parametrize("suffix", [".zip", ".txt"])
def test_a_value_in_a_file_name_fails_without_printing_it(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], suffix: str
) -> None:
    """Names are published with the artifact but are not rewritten, so one holding a value blocks it."""
    (workspace / f"{VALUE}{suffix}").write_bytes(b"not a zip")
    monkeypatch.setattr(sys, "stdin", io.StringIO(VALUE))
    assert scrub.main([str(workspace)]) == 1
    assert VALUE not in capsys.readouterr().out


def test_escaped_and_gzipped_values_are_scrubbed(workspace: Path) -> None:
    """XML, JSON and URL spellings of a value count as the value."""
    secret = 'a&b"c<d/e'
    body = b'a&amp;b"c&lt;d/e a&amp;b&quot;c&lt;d/e a&b\\"c<d/e a%26b%22c%3Cd%2Fe'
    (workspace / "body.gz").write_bytes(gzip.compress(body))
    result = scrub.scrub([workspace], scrub.needles([secret]))
    assert result == scrub.Result(files=1, changed=1, replaced=4)
    assert gzip.decompress((workspace / "body.gz").read_bytes()) == b"*** *** *** ***"


def test_a_symlink_fails(workspace: Path) -> None:
    """The upload follows links, so what one points at would be published unscrubbed."""
    (workspace / "link").symlink_to(TOOL.parent)
    with pytest.raises(scrub.ScrubError, match="symlink"):
        scrub.scrub([workspace], scrub.needles([VALUE]))


@pytest.mark.parametrize("name", UPLOADS)
@pytest.mark.parametrize(
    ("outcome", "uploads"), [("success", True), ("failure", False), ("cancelled", False), ("", False)]
)
def test_only_a_successful_scrub_allows_an_upload(name: str, outcome: str, *, uploads: bool) -> None:
    """A scrub that failed, was cancelled or never ran blocks both uploads."""
    context = {
        "steps.tooling.outcome": "success",
        "steps.scrub.outcome": outcome,
        "steps.deploy-recheck.outputs.yield": "",
        "needs.gate.outputs.read-only": "false",
        "needs.gate.outputs.read-only-signed-in": "",
    }
    assert bool(evaluate(str(suite_step(name)["if"]), context)) is uploads


def test_the_scrub_runs_after_the_suite_and_before_every_upload() -> None:
    """The scrub covers a failed suite, its own failure fails the job, and no upload precedes it."""
    steps = suite_job()["steps"]
    assert isinstance(steps, list)
    names = [step.get("name") for step in steps]
    uploads = [index for index, step in enumerate(steps) if "upload" in str(step.get("uses", ""))]
    assert [names[index] for index in uploads] == list(UPLOADS)
    assert {steps[index]["uses"] for index in uploads} == {"./.live-alias-tooling/actions/scanned-upload"}
    assert names.index("Run the suite") < names.index(STEP) < min(uploads)
    step = suite_step(STEP)
    assert str(step["if"]).startswith("always() && ")
    assert "continue-on-error" not in step
    assert "${{" not in str(step["run"])
    checkout = suite_step("Check out the live alias and artifact scrub tools")["with"]
    assert isinstance(checkout, dict)
    assert {"tools/e2e-artifact-scrub", "actions/scanned-upload"} <= set(str(checkout["sparse-checkout"]).split())


@pytest.mark.parametrize("name", UPLOADS)
@pytest.mark.parametrize("outcome", ["failure", "skipped", "cancelled", ""])
def test_nothing_uploads_without_the_scanner(name: str, outcome: str) -> None:
    """When the tools were never checked out there is no scan, so there is no upload."""
    context = {
        "steps.tooling.outcome": outcome,
        "steps.scrub.outcome": "success",
        "steps.deploy-recheck.outputs.yield": "",
        "needs.gate.outputs.read-only": "false",
        "needs.gate.outputs.read-only-signed-in": "",
    }
    assert not evaluate(str(suite_step(name)["if"]), context)


@pytest.mark.parametrize("name", UPLOADS)
def test_the_scan_is_given_names_and_never_values(name: str) -> None:
    """The scan's input can only ever hold variable names, and it starts report-only."""
    options = suite_step(name)["with"]
    assert isinstance(options, dict)
    assert "secrets." not in str(options)
    assert "enforce" not in options
    for variable in ("E2E_USER_PASSWORD", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        assert f"env.{variable} != '' && '{variable}' || ''" in str(options["known-secret-env"])


def test_a_failed_scrub_is_explained_without_naming_tests(tmp_path: Path) -> None:
    """The public check says why there are no artifacts and repeats nothing from the unscrubbed report."""
    junit = tmp_path / "e2e-results.xml"
    junit.write_text(
        '<testsuite tests="1" failures="1" errors="0" skipped="0">'
        f'<testcase classname="c" name="t[{VALUE}]"><failure message="m">x</failure></testcase></testsuite>',
        encoding="utf-8",
    )
    check = publish_check(tmp_path, JUNIT_PATH=str(junit), SCRUB_OUTCOME="failure")
    assert check["conclusion"] == "failure"
    output = check["output"]
    assert isinstance(output, dict)
    assert "The artifact scrub failed" in output["summary"]
    assert VALUE not in output["summary"]


@pytest.mark.parametrize(("clean", "named"), [("true", True), ("", False)])
def test_failed_tests_are_named_only_after_a_clean_scan(tmp_path: Path, clean: str, *, named: bool) -> None:
    """A report the scan withheld is not quoted in the public check, which says so."""
    junit = tmp_path / "e2e-results.xml"
    junit.write_text(
        '<testsuite tests="1" failures="1" errors="0" skipped="0">'
        '<testcase classname="c" name="some-id"><failure message="m">x</failure></testcase></testsuite>',
        encoding="utf-8",
    )
    check = publish_check(tmp_path, JUNIT_PATH=str(junit), SCRUB_OUTCOME="success", JUNIT_SCAN_CLEAN=clean)
    output = check["output"]
    assert isinstance(output, dict)
    assert ("some-id" in output["summary"]) is named
    assert ("credential scan withheld" in output["summary"]) is not named
