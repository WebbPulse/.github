"""PLAT-876: report-only selection of the affected unit and end to end tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "typescript-ci.yml"
sys.path.insert(0, str(ROOT / "tools" / "affected-tests"))

import affected_tests  # noqa: E402

CHECKOUT_PIN = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
UPLOAD_PIN = "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
SCANNED_UPLOAD = "./.scanned-upload-tooling/actions/scanned-upload"
DOWNLOAD_PIN = "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"
FAKE_VITEST = """#!/usr/bin/env python3
import json, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
(here / "arguments.json").write_text(json.dumps(sys.argv[1:]))
listed = json.loads((here / "listed.json").read_text())
target = next(argument.split("=", 1)[1] for argument in sys.argv if argument.startswith("--json="))
pathlib.Path(target).write_text(json.dumps([{"file": str(pathlib.Path.cwd() / path)} for path in listed]))
"""


def workflow() -> dict[str, object]:
    """Load typescript-ci.yml.

    Returns:
        The parsed workflow.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def jobs() -> dict[str, dict[str, object]]:
    """Return the jobs of typescript-ci.yml.

    Returns:
        The jobs by id.
    """
    found = workflow()["jobs"]
    assert isinstance(found, dict)
    return found


def inputs() -> dict[str, dict[str, object]]:
    """Return the workflow_call inputs of typescript-ci.yml.

    Returns:
        The inputs by name.
    """
    document = workflow()
    trigger = document.get("on", document.get(True))
    assert isinstance(trigger, dict)
    return trigger["workflow_call"]["inputs"]


def steps(job: str) -> list[dict[str, object]]:
    """Return the steps of one job.

    Args:
        job: The job id.

    Returns:
        The steps, in order.
    """
    found = jobs()[job]["steps"]
    assert isinstance(found, list)
    return found


def step(job: str, name: str) -> dict[str, object]:
    """Find one step of a job by name.

    Args:
        job: The job id.
        name: The step name.

    Returns:
        The step.
    """
    return next(entry for entry in steps(job) if entry.get("name") == name)


def suite(status: affected_tests.SuiteStatus, tests: list[str] | None = None) -> affected_tests.SuiteDocument:
    """Build a suite selection.

    Args:
        status: The selection status.
        tests: The selected tests.

    Returns:
        The suite.
    """
    return {"status": status, "reason": "test", "tests": tests or []}


def outcome(files: set[str], failing: set[str], unattributed: int = 0, reports: int = 1) -> affected_tests.Outcome:
    """Build a full run outcome.

    Args:
        files: Every test file the run listed.
        failing: The failing files.
        unattributed: Errors pinned to no file.
        reports: How many reports were read.

    Returns:
        The outcome.
    """
    return affected_tests.Outcome(
        files=frozenset(files), failing=frozenset(failing), unattributed=unattributed, reports=reports
    )


def blob(root: Path, states: dict[str, str], errors: int = 0) -> bytes:
    """Build a flatted Vitest blob report in which every string is a reference.

    Args:
        root: The absolute working directory.
        states: The final state per relative test path.
        errors: How many unhandled errors the report carries.

    Returns:
        The encoded blob.
    """
    table: list[object] = [["1", "2", "3", None, 0, "4"], "5.1.2", [], [], {}]
    files: list[str] = []
    for path, state in states.items():
        base = len(table)
        table.extend(
            [{"filepath": str(base + 1), "result": str(base + 2)}, str(root / path), {"state": str(base + 3)}, state]
        )
        files.append(str(base))
    table[2] = files
    error_references: list[str] = []
    for _ in range(errors):
        error_references.append(str(len(table)))
        table.append({"message": str(len(table) + 1)})
        table.append("boom")
    table[3] = error_references
    return json.dumps(table).encode("utf-8")


def git(repository: Path, *arguments: str) -> str:
    """Run git in a test repository.

    Args:
        repository: The repository.
        *arguments: The git arguments.

    Returns:
        The output.
    """
    environment = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(
        ["git", *arguments], cwd=repository, env=environment, check=True, capture_output=True, text=True
    ).stdout


def write(repository: Path, files: dict[str, str]) -> None:
    """Write files into a repository.

    Args:
        repository: The repository.
        files: The contents by relative path.
    """
    for path, content in files.items():
        target = repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def merge_repository(tmp_path: Path, change: dict[str, str], delete: tuple[str, ...] = ()) -> Path:
    """Build a repository whose HEAD is a pull request merge commit.

    Args:
        tmp_path: A scratch directory.
        change: Files the pull request writes.
        delete: Files the pull request deletes.

    Returns:
        The repository, checked out at the merge commit.
    """
    repository = tmp_path / "repo"
    repository.mkdir(parents=True)
    git(repository, "init", "-q", "-b", "main")
    write(repository, {"frontend/src/a.ts": "a\n", "frontend/src/b.ts": "b\n", "frontend/e2e/home.spec.ts": "h\n"})
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "base")
    git(repository, "checkout", "-q", "-b", "feature")
    write(repository, change)
    for path in delete:
        git(repository, "rm", "-q", path)
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "change")
    git(repository, "checkout", "-q", "main")
    write(repository, {"README": "base moved\n"})
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "base moved")
    git(repository, "merge", "-q", "--no-ff", "-m", "merge", "feature")
    return repository


def install_vitest(directory: Path, listed: list[str]) -> Path:
    """Install a fake vitest binary that lists fixed test files.

    Args:
        directory: The working directory.
        listed: The files it lists, relative to the working directory.

    Returns:
        The node_modules/.bin directory.
    """
    binaries = directory / "node_modules" / ".bin"
    binaries.mkdir(parents=True)
    vitest = binaries / "vitest"
    vitest.write_text(FAKE_VITEST, encoding="utf-8")
    vitest.chmod(0o755)
    (binaries / "listed.json").write_text(json.dumps(listed), encoding="utf-8")
    return binaries


def select_arguments(tmp_path: Path, repository: Path, **overrides: str) -> list[str]:
    """Build a select command line.

    Args:
        tmp_path: A scratch directory.
        repository: The repository root.
        **overrides: Flag values by flag name without dashes, underscores for dashes.

    Returns:
        The arguments.
    """
    values = {
        "event_name": "pull_request",
        "working_directory": "frontend",
        "unit": "true",
        "e2e_map": "",
        "e2e_smoke": "",
        "run_all_paths": "",
        **overrides,
    }
    arguments = ["select"]
    for key, value in values.items():
        arguments.extend([f"--{key.replace('_', '-')}", value])
    arguments.extend(
        [
            "--workspace",
            str(repository),
            "--vitest-output",
            str(tmp_path / "work" / "list.json"),
            "--output",
            str(tmp_path / "out" / "selection.json"),
        ]
    )
    return arguments


def run_select(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: Path, **overrides: str
) -> affected_tests.SelectionDocument:
    """Run select in a repository's frontend directory and read the selection.

    Args:
        tmp_path: A scratch directory.
        monkeypatch: The pytest monkeypatch fixture.
        repository: The repository root.
        **overrides: Flag values passed to select.

    Returns:
        The selection document.
    """
    monkeypatch.chdir(repository / "frontend")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert affected_tests.main(select_arguments(tmp_path, repository, **overrides)) == 0
    document = affected_tests.read_selection(tmp_path / "out" / "selection.json")
    assert document is not None
    return document


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("**/package.json", "package.json", True),
        ("**/package.json", "frontend/package.json", True),
        ("**/package.json", "frontend/package.json.bak", False),
        ("frontend/src/*.ts", "frontend/src/a.ts", True),
        ("frontend/src/*.ts", "frontend/src/nested/a.ts", False),
        ("frontend/src/**", "frontend/src/nested/a.ts", True),
        ("frontend/src/**", "frontend/srcs/a.ts", False),
        ("e2e/home?.spec.ts", "e2e/home1.spec.ts", True),
        ("**/tsconfig*.json", "frontend/tsconfig.app.json", True),
        (".github/workflows/**", ".github/workflows/ci.yml", True),
        ("a+b/[x].ts", "a+b/[x].ts", True),
    ],
)
def test_globs_cross_directories_only_with_two_stars(pattern: str, path: str, matches: bool) -> None:  # noqa: FBT001
    """** crosses directories, * and ? stay inside one, and everything else is literal."""
    assert bool(affected_tests.glob_regex(pattern).fullmatch(path)) is matches


def test_the_map_accepts_lists_strings_and_empty_lists() -> None:
    """Map values may be one path, a list of paths, or an empty list for paths with no tests."""
    mapping = affected_tests.parse_map('{"src/billing/**": ["./e2e/billing.spec.ts"], "docs/**": [], "x": "e2e/x.ts"}')
    assert mapping == {"src/billing/**": ("e2e/billing.spec.ts",), "docs/**": (), "x": ("e2e/x.ts",)}
    assert affected_tests.parse_map("  ") == {}


@pytest.mark.parametrize("raw", ["[1]", "{", '{"a": 3}', '{"a": [""]}', '{"a": [1]}'])
def test_a_malformed_map_is_an_error(raw: str) -> None:
    """A map that is not an object of test paths cannot select anything."""
    with pytest.raises(affected_tests.SelectionError):
        affected_tests.parse_map(raw)


def test_name_status_pairs_each_status_with_its_path() -> None:
    """Git's NUL-separated name-status output becomes changes, and a dangling status is an error."""
    changes = affected_tests.parse_name_status("M\0a b.ts\0D\0c.ts\0A\0d.ts\0")
    assert changes == [
        affected_tests.Change("M", "a b.ts"),
        affected_tests.Change("D", "c.ts"),
        affected_tests.Change("A", "d.ts"),
    ]
    with pytest.raises(affected_tests.SelectionError):
        affected_tests.parse_name_status("M\0")


@pytest.mark.parametrize(
    "path",
    [
        "frontend/package.json",
        "package-lock.json",
        "frontend/pnpm-lock.yaml",
        "frontend/vitest.config.ts",
        "frontend/vite.config.mts",
        "frontend/tsconfig.node.json",
        "frontend/src/setupTests.ts",
        "frontend/playwright.config.ts",
        "frontend/.env.test",
        ".github/workflows/ci.yml",
    ],
)
def test_config_lockfile_setup_and_workflow_changes_select_everything(path: str) -> None:
    """A built-in run-all path selects every unit and end to end test."""
    changes = [affected_tests.Change("M", path)]
    unit = affected_tests.select_unit(changes, "frontend", affected_tests.RUN_ALL_PATTERNS, [])
    e2e = affected_tests.select_e2e(changes, affected_tests.RUN_ALL_PATTERNS, {"**": ["e2e/a.spec.ts"]}, ())
    assert unit["status"] == "all"
    assert e2e["status"] == "all"
    assert path in unit["reason"]


def test_a_source_change_selects_what_vitest_lists() -> None:
    """Outside the run-all paths, the unit selection is the import graph Vitest walked."""
    changes = [affected_tests.Change("M", "frontend/src/a.ts"), affected_tests.Change("M", "shared/lib.ts")]
    unit = affected_tests.select_unit(changes, "frontend", affected_tests.RUN_ALL_PATTERNS, ["src/a.test.ts"])
    assert unit == {"status": "selected", "reason": unit["reason"], "tests": ["src/a.test.ts"]}


def test_a_deletion_inside_the_working_directory_selects_every_unit_test() -> None:
    """A deleted module is in no import graph, so nothing can say which tests imported it."""
    changes = [affected_tests.Change("D", "frontend/src/gone.ts")]
    unit = affected_tests.select_unit(changes, "frontend", affected_tests.RUN_ALL_PATTERNS, [])
    assert unit["status"] == "all"
    outside = affected_tests.select_unit([affected_tests.Change("D", "docs/x.md")], "frontend", (), [])
    assert outside["status"] == "selected"


def test_a_vitest_failure_leaves_the_unit_selection_unavailable() -> None:
    """When vitest list cannot run, there is no unit selection rather than a wrong one."""
    changes = [affected_tests.Change("M", "frontend/src/a.ts")]
    error = affected_tests.SelectionError("vitest list exited 1")
    unit = affected_tests.select_unit(changes, "frontend", (), error)
    assert unit == {"status": "unavailable", "reason": "vitest list exited 1", "tests": []}


def test_end_to_end_selection_is_the_smoke_set_and_every_mapped_test() -> None:
    """Mapped changes select their tests on top of the smoke set, and an empty list adds nothing."""
    mapping = {"frontend/src/billing/**": ("e2e/billing.spec.ts",), "docs/**": (), "frontend/src/**": ("e2e/app/*.ts",)}
    changes = [affected_tests.Change("M", "frontend/src/billing/pay.ts"), affected_tests.Change("M", "docs/a.md")]
    e2e = affected_tests.select_e2e(changes, (), mapping, ("e2e/smoke.spec.ts",))
    assert e2e["status"] == "selected"
    assert e2e["tests"] == ["e2e/smoke.spec.ts", "e2e/billing.spec.ts", "e2e/app/*.ts"]
    only_docs = affected_tests.select_e2e(
        [affected_tests.Change("M", "docs/a.md")], (), mapping, ("e2e/smoke.spec.ts",)
    )
    assert only_docs["tests"] == ["e2e/smoke.spec.ts"]


def test_an_unmapped_change_selects_every_end_to_end_test() -> None:
    """A changed path the map does not name could affect any route, so every test runs."""
    e2e = affected_tests.select_e2e([affected_tests.Change("M", "backend/app.py")], (), {"frontend/**": ()}, ())
    assert e2e["status"] == "all"
    assert "backend/app.py" in e2e["reason"]


def test_select_asks_vitest_for_the_changes_since_the_merge_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a pull request the diff is against the merge commit's first parent and Vitest lists the tests."""
    repository = merge_repository(tmp_path, {"frontend/src/a.ts": "changed\n"})
    binaries = install_vitest(repository / "frontend", ["src/a.test.ts"])
    base = git(repository, "rev-parse", "HEAD^1").strip()
    document = run_select(
        tmp_path,
        monkeypatch,
        repository,
        e2e_map='{"frontend/src/a.ts": ["e2e/a.spec.ts"]}',
        e2e_smoke="e2e/home.spec.ts",
    )
    assert document["base"] == base
    assert document["changed"] == ["frontend/src/a.ts"]
    assert document["unit"]["tests"] == ["src/a.test.ts"]
    assert document["e2e"]["tests"] == ["e2e/home.spec.ts", "e2e/a.spec.ts"]
    arguments = json.loads((binaries / "arguments.json").read_text(encoding="utf-8"))
    assert arguments[:4] == ["list", "--changed", base, "--filesOnly"]


def test_select_skips_vitest_when_a_run_all_path_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A lockfile change selects everything without starting Vitest."""
    repository = merge_repository(tmp_path, {"frontend/package-lock.json": "{}\n"})
    binaries = install_vitest(repository / "frontend", ["src/a.test.ts"])
    document = run_select(tmp_path, monkeypatch, repository)
    assert document["unit"]["status"] == "all"
    assert document["e2e"]["status"] == "off"
    assert not (binaries / "arguments.json").exists()


def test_select_reports_deletions_and_caller_run_all_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Renames count as deletions, and the caller's run-all globs widen the selection."""
    repository = merge_repository(tmp_path, {"frontend/src/c.ts": "b\n"}, delete=("frontend/src/b.ts",))
    install_vitest(repository / "frontend", [])
    deleted = run_select(tmp_path, monkeypatch, repository)
    assert deleted["unit"]["status"] == "all"
    assert "frontend/src/b.ts" in deleted["unit"]["reason"]
    widened = run_select(
        tmp_path, monkeypatch, repository, unit="false", e2e_smoke="e2e/home.spec.ts", run_all_paths="frontend/src/c.ts"
    )
    assert widened["unit"]["status"] == "off"
    assert widened["e2e"]["status"] == "all"


def test_select_runs_the_full_suite_by_policy_off_pull_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pushes, schedules and dispatches select nothing and never touch git or Vitest."""
    repository = tmp_path / "not-a-repo"
    (repository / "frontend").mkdir(parents=True)
    document = run_select(tmp_path, monkeypatch, repository, event_name="push", e2e_smoke="e2e/home.spec.ts")
    assert document["unit"]["status"] == "policy"
    assert document["e2e"]["status"] == "policy"


def test_select_without_a_merge_commit_or_vitest_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shallow or non-merge checkout and a missing vitest each leave no selection, and still exit 0."""
    repository = tmp_path / "repo"
    (repository / "frontend").mkdir(parents=True)
    git(repository, "init", "-q", "-b", "main")
    write(repository, {"frontend/a.ts": "a\n"})
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "one")
    single = run_select(tmp_path, monkeypatch, repository, e2e_smoke="e2e/home.spec.ts")
    assert single["unit"]["status"] == "unavailable"
    assert "merge commit" in single["unit"]["reason"]
    merged = merge_repository(tmp_path / "second", {"frontend/src/a.ts": "changed\n"})
    missing = run_select(tmp_path, monkeypatch, merged)
    assert missing["unit"]["status"] == "unavailable"
    assert "node_modules/.bin/vitest" in missing["unit"]["reason"]


def test_an_explicit_base_replaces_the_merge_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """affected-tests-base names the commit the diff starts from."""
    repository = merge_repository(tmp_path, {"frontend/src/a.ts": "changed\n"})
    install_vitest(repository / "frontend", [])
    first = git(repository, "rev-list", "--max-parents=0", "HEAD").strip()
    document = run_select(tmp_path, monkeypatch, repository, base=first)
    assert document["base"] == first
    assert "README" in document["changed"]


def test_the_unit_command_adds_the_blob_reporter_after_npm_separator() -> None:
    """The single-job command keeps the default reporter and writes one blob for the report."""
    command, artifact = affected_tests.unit_command("npm run test:run", "/runner/blobs/", "frontend")
    assert command == (
        "npm run test:run -- --reporter=default --reporter=blob --outputFile.blob=/runner/blobs/blob-1-1.json"
    )
    assert artifact == "vitest-blob-frontend-shard-1"
    with pytest.raises(affected_tests.SelectionError):
        affected_tests.unit_command("  ", "/runner", "frontend")


def test_the_playwright_command_keeps_each_jobs_reporters_and_adds_json() -> None:
    """A shard keeps its blob reporter and a single job its HTML report, each with json added."""
    assert affected_tests.playwright_command("npm run e2e", sharded=False) == "npm run e2e -- --reporter=list,html,json"
    sharded = affected_tests.playwright_command("npx playwright test --shard=1/2 --reporter=list,blob", sharded=True)
    assert sharded.endswith("--reporter=list,blob --reporter=list,blob,json")


def test_artifact_names_follow_the_shard_artifacts() -> None:
    """The report finds the single-job blob and the shard blobs under one pattern."""
    names = affected_tests.artifact_names("./apps/web")
    assert names["vitest-pattern"] == "vitest-blob-apps-web-shard-*"
    assert names["selection-artifact"] == "affected-tests-selection-apps-web"
    assert names["playwright-pattern"] == f"{names['playwright-prefix']}*"
    assert names["e2e-local-report-artifact"] == "affected-e2e-local-report-apps-web"


def test_blob_reports_give_the_files_and_failures(tmp_path: Path) -> None:
    """Every file in every shard's blob is listed, with its failures and unhandled errors."""
    root = tmp_path / "frontend"
    blobs = {
        "blob-1-2.json": blob(root, {"src/a.test.ts": "pass", "src/b.test.ts": "fail"}),
        "blob-2-2.json": blob(root, {"src/c.test.ts": "pass"}, errors=1),
        "broken.json": b"not json",
    }
    result = affected_tests.blob_outcome(blobs, root)
    assert result.files == {"src/a.test.ts", "src/b.test.ts", "src/c.test.ts"}
    assert result.failing == {"src/b.test.ts"}
    assert result.unattributed == 2
    assert result.reports == 3


def test_playwright_reports_give_the_specs_and_failures(tmp_path: Path) -> None:
    """Spec paths are relative to the working directory, flaky tests pass, and global errors are unattributed."""
    root = tmp_path / "frontend"
    report = {
        "config": {"rootDir": str(root / "e2e")},
        "errors": [{"message": "webServer failed"}],
        "suites": [
            {
                "file": "home.spec.ts",
                "specs": [{"tests": [{"status": "expected"}]}],
                "suites": [{"specs": [{"file": "home.spec.ts", "tests": [{"status": "flaky"}]}]}],
            },
            {"file": "billing/pay.spec.ts", "specs": [{"tests": [{"status": "unexpected"}]}]},
        ],
    }
    result = affected_tests.playwright_outcome({"results-1.json": json.dumps(report).encode()}, root)
    assert result.files == {"e2e/home.spec.ts", "e2e/billing/pay.spec.ts"}
    assert result.failing == {"e2e/billing/pay.spec.ts"}
    assert result.unattributed == 1


@pytest.mark.parametrize(
    ("selection", "run", "result", "verdict"),
    [
        (suite("selected", ["a"]), outcome({"a", "b"}, {"a"}), "failure", "caught"),
        (suite("selected", ["a"]), outcome({"a", "b"}, {"b"}), "failure", "missed"),
        (suite("all"), outcome({"a", "b"}, {"b"}), "failure", "caught"),
        (suite("all"), outcome({"a"}, set(), unattributed=1), "failure", "caught"),
        (suite("selected", ["a"]), outcome({"a", "b"}, set()), "success", "no-failures"),
        (suite("selected", []), outcome({"a"}, set()), "success", "no-failures"),
        (suite("selected", ["a"]), outcome({"a"}, set()), "failure", "unknown"),
        (suite("selected", ["a"]), outcome({"a"}, {"a"}, unattributed=1), "failure", "unknown"),
        (suite("selected", ["a"]), outcome(set(), set(), reports=0), "failure", "unknown"),
        (suite("selected", ["a"]), outcome({"a"}, set()), "cancelled", "unknown"),
        (suite("selected", ["a"]), outcome(set(), set(), reports=0), "skipped", "not-run"),
        (suite("unavailable"), outcome({"a"}, {"a"}), "failure", "no-selection"),
        (suite("policy"), outcome({"a"}, set()), "success", "no-selection"),
    ],
)
def test_the_verdict_trusts_a_narrow_selection_only_with_every_failure_pinned(
    selection: affected_tests.SuiteDocument, run: affected_tests.Outcome, result: str, verdict: str
) -> None:
    """A narrow selection is caught only when every failure is a file it selects; anything vaguer is unknown."""
    assert affected_tests.judge(selection, run, result, globs=False).verdict == verdict


def test_end_to_end_selections_match_failures_by_glob() -> None:
    """Map values may be globs, so the end to end comparison matches failing specs against them."""
    selection = suite("selected", ["e2e/billing/**"])
    judgement = affected_tests.judge(
        selection,
        outcome({"e2e/billing/pay.spec.ts", "e2e/home.spec.ts"}, {"e2e/billing/pay.spec.ts"}),
        "failure",
        globs=True,
    )
    assert judgement.verdict == "caught"
    assert (judgement.selected, judgement.total) == (1, 2)


def test_report_writes_the_summary_and_never_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The report compares both suites, warns on a miss, and exits 0."""
    root = tmp_path / "frontend"
    selection = {
        "version": 1,
        "event": "pull_request",
        "base": "a" * 40,
        "working_directory": "frontend",
        "changed": ["frontend/src/a.ts"],
        "unit": suite("selected", ["src/a.test.ts"]),
        "e2e": suite("selected", ["e2e/home.spec.ts"]),
    }
    (tmp_path / "selection.json").write_text(json.dumps(selection), encoding="utf-8")
    (tmp_path / "blobs").mkdir()
    (tmp_path / "blobs" / "blob-1-1.json").write_bytes(blob(root, {"src/a.test.ts": "pass", "src/b.test.ts": "fail"}))
    summary = tmp_path / "summary.md"
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    status = affected_tests.main(
        [
            "report",
            "--selection",
            str(tmp_path / "selection.json"),
            "--vitest-blobs",
            str(tmp_path / "blobs"),
            "--playwright-reports",
            str(tmp_path / "missing"),
            "--unit-result",
            "failure",
            "--e2e-result",
            "skipped",
            "--root",
            str(root),
            "--output",
            str(tmp_path / "out" / "report.json"),
        ]
    )
    assert status == 0
    report = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    assert report["unit"]["verdict"] == "missed"
    assert report["unit"]["missed"] == ["src/b.test.ts"]
    assert report["e2e"]["verdict"] == "not-run"
    text = summary.read_text(encoding="utf-8")
    assert "MISSED a failure" in text
    assert "`src/b.test.ts`" in text
    assert "unit-verdict=missed" in outputs.read_text(encoding="utf-8")


def test_report_without_a_selection_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing selection file still yields a summary and a zero exit."""
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    status = affected_tests.main(
        [
            "report",
            "--selection",
            str(tmp_path / "none.json"),
            "--vitest-blobs",
            str(tmp_path / "none"),
            "--playwright-reports",
            str(tmp_path / "none"),
            "--root",
            str(tmp_path),
            "--output",
            str(tmp_path / "report.json"),
        ]
    )
    assert status == 0
    assert "no selection file" in summary.read_text(encoding="utf-8")


def test_every_new_input_defaults_off() -> None:
    """Moving v3 changes nothing for a caller that sets none of the new inputs."""
    found = inputs()
    assert found["affected-tests"]["default"] == "off"
    for name in ("affected-tests-base", "affected-run-all-paths", "e2e-test-map", "e2e-smoke-tests"):
        assert found[name]["default"] == "", name
        assert found[name]["required"] is False, name


def test_off_callers_run_the_same_commands() -> None:
    """With affected-tests off every new step is skipped and each command falls back to the input."""
    main = jobs()["typescript-ci"]
    for name in (
        "Name the affected test artifacts",
        "Select the affected tests",
        "Add the blob reporter to the unit tests",
    ):
        assert "inputs.affected-tests == 'report'" in str(step("typescript-ci", name)["if"]), name
    assert step("typescript-ci", "Unit tests")["env"]["TEST_COMMAND"] == (
        "${{ steps.unit-command.outputs.command || inputs.test-command }}"
    )
    assert main["steps"][0]["with"]["fetch-depth"] == "${{ inputs.affected-tests == 'report' && 2 || 1 }}"
    shard_upload = step("vitest-shards", "Upload the shard report")
    assert str(shard_upload["if"]).startswith("success() || (inputs.affected-tests == 'report' && ")
    assert "inputs.affected-tests == 'report'" in str(
        step("playwright", "Add the JSON reporter to the Playwright tests")["if"]
    )


def test_the_report_job_is_report_only_and_least_privilege() -> None:
    """The report job reads only, never gates, and stays out of all-checks-passed."""
    job = jobs()["affected-tests-report"]
    assert job["name"] == "Affected test report"
    assert job["permissions"] == {"contents": "read"}
    assert job["needs"] == ["typescript-ci", "vitest-shards", "playwright"]
    assert job["if"] == "!cancelled() && inputs.affected-tests == 'report'"
    assert all(entry.get("continue-on-error") is True for entry in steps("affected-tests-report"))
    assert "affected-tests-report" not in jobs()["all-checks-passed"]["needs"]


def test_every_new_step_is_best_effort_and_pinned() -> None:
    """New steps in the gating jobs cannot fail them, and every action keeps the file's pins."""
    pins = {CHECKOUT_PIN, SCANNED_UPLOAD, DOWNLOAD_PIN}
    new = {
        "typescript-ci": [
            "Name the affected test artifacts",
            "Select the affected tests",
            "Upload the affected test selection",
            "Add the blob reporter to the unit tests",
            "Upload the unit test blob report",
        ],
        "playwright": ["Add the JSON reporter to the Playwright tests", "Upload the Playwright JSON report"],
    }
    for job, names in new.items():
        for name in names:
            entry = step(job, name)
            assert entry.get("continue-on-error") is True, name
            uses = entry.get("uses")
            assert uses is None or str(uses).split(" ")[0] in pins, name
    for entry in steps("affected-tests-report"):
        uses = entry.get("uses")
        assert uses is None or str(uses) in pins, entry["name"]


def test_this_repository_dogfoods_the_report_on_its_shard_fixture() -> None:
    """The org repository's own CI runs the fixture caller in report mode with a valid map."""
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    caller = ci["typescript-ci-shards"]["with"]
    assert caller["affected-tests"] == "report"
    mapping = affected_tests.parse_map(caller["e2e-test-map"])
    fixture = ROOT / "tests" / "fixtures" / "shards-caller"
    for key, tests in mapping.items():
        assert (ROOT / key).exists() or key.endswith("/**"), key
        assert all((fixture / test).is_file() for test in tests), key
    assert (fixture / caller["e2e-smoke-tests"]).is_file()


E2E_LOCAL = ROOT / ".github" / "workflows" / "e2e-local.yml"
E2E_LOCAL_NEW_STEPS = (
    "Resolve the tooling ref",
    "Check out the affected test tooling",
    "Move the affected test tooling out of the workspace",
    "Name the affected test artifacts",
    "Select the affected tests",
    "Compare the selection with the full run",
    "Upload the affected test report",
)
JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="6" failures="2" errors="1" skipped="0">
{cases}
</testsuite></testsuites>
"""


def e2e_local() -> dict[str, object]:
    """Load e2e-local.yml.

    Returns:
        The parsed workflow.
    """
    document = yaml.safe_load(E2E_LOCAL.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def e2e_local_inputs() -> dict[str, dict[str, object]]:
    """Return the workflow_call inputs of e2e-local.yml.

    Returns:
        The inputs by name.
    """
    document = e2e_local()
    trigger = document.get("on", document.get(True))
    assert isinstance(trigger, dict)
    return trigger["workflow_call"]["inputs"]


def e2e_local_job() -> dict[str, object]:
    """Return e2e-local.yml's one job.

    Returns:
        The job.
    """
    found = e2e_local()["jobs"]
    assert isinstance(found, dict)
    assert list(found) == ["e2e-local"]
    return found["e2e-local"]


def e2e_local_step(name: str) -> dict[str, object]:
    """Find one step of e2e-local.yml's job by name.

    Args:
        name: The step name.

    Returns:
        The step.
    """
    found = e2e_local_job()["steps"]
    assert isinstance(found, list)
    return next(entry for entry in found if entry.get("name") == name)


def case(classname: str, name: str, result: str = "", file: str = "") -> str:
    """Build one JUnit testcase element.

    Args:
        classname: The classname attribute.
        name: The name attribute.
        result: failure, error, skipped or empty for a pass.
        file: The file attribute pytest's xunit1 family adds, or empty.

    Returns:
        The element.
    """
    attributes = f'classname="{classname}" name="{name}"' + (f' file="{file}"' if file else "")
    body = f'<{result} message="boom">trace</{result}>' if result else ""
    return f'<testcase {attributes} time="0.1">{body}</testcase>'


def e2e_tree(root: Path, files: tuple[str, ...]) -> Path:
    """Write empty Python test files under a working directory.

    Args:
        root: The working directory.
        files: The files, relative to it.

    Returns:
        The working directory.
    """
    write(root, dict.fromkeys(files, ""))
    return root


def test_junit_cases_are_pinned_to_their_test_files(tmp_path: Path) -> None:
    """xunit2 class names, collection errors and xunit1 file attributes each find their file."""
    root = e2e_tree(
        tmp_path / "backend",
        ("e2e/test_home.py", "e2e/billing/test_pay.py", "e2e/test_broken.py", "e2e/conftest.py", "e2e/test_x.py"),
    )
    cases = "\n".join(
        [
            case("e2e.test_home", "test_loads"),
            case("e2e.billing.test_pay.TestPay", "test_card[visa.debit]", "failure"),
            case("", "e2e.test_broken", "error"),
            case("ignored", "test_skip", "skipped", file="e2e/test_x.py"),
        ]
    )
    found = affected_tests.junit_outcome({"e2e-results.xml": JUNIT.format(cases=cases).encode()}, root, "e2e")
    assert found.files == {"e2e/test_home.py", "e2e/billing/test_pay.py", "e2e/test_broken.py", "e2e/test_x.py"}
    assert found.failing == {"e2e/billing/test_pay.py", "e2e/test_broken.py"}
    assert (found.unattributed, found.reports) == (0, 1)


def test_junit_cases_resolve_from_a_rootdir_above_or_below(tmp_path: Path) -> None:
    """A rootdir above the working directory prefixes the path; one below drops its head."""
    root = e2e_tree(tmp_path / "backend", ("e2e/test_home.py", "e2e/test_pay.py"))
    cases = "\n".join(
        [case("backend.e2e.test_home", "test_loads", "failure"), case("test_pay.TestPay", "test_card", "failure")]
    )
    found = affected_tests.junit_outcome({"r.xml": JUNIT.format(cases=cases).encode()}, root, "e2e")
    assert found.failing == {"e2e/test_home.py", "e2e/test_pay.py"}
    assert found.unattributed == 0


def test_unpinned_failures_and_unreadable_reports_are_unattributed(tmp_path: Path) -> None:
    """A failure no single file holds, or a report that is not XML, leaves the verdict unsure."""
    root = e2e_tree(tmp_path / "backend", ("e2e/a/test_same.py", "e2e/b/test_same.py"))
    cases = "\n".join(
        [case("test_same", "test_one", "failure"), case("elsewhere.test_z", "test_two", "error"), case("x", "y")]
    )
    found = affected_tests.junit_outcome(
        {"r.xml": JUNIT.format(cases=cases).encode(), "s.xml": b"<testsuite"}, root, "e2e"
    )
    assert found.files == frozenset()
    assert found.unattributed == 3
    assert found.reports == 2


def test_pytest_runner_widens_the_run_all_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A conftest.py change selects every pytest end to end test, but not for Playwright."""
    repository = merge_repository(tmp_path, {"frontend/e2e/conftest.py": "x\n"})
    mapping = '{"frontend/e2e/**": ["e2e/test_home.py"]}'
    pytest_selection = run_select(tmp_path, monkeypatch, repository, unit="false", e2e_map=mapping, e2e_runner="pytest")
    assert pytest_selection["unit"]["status"] == "off"
    assert pytest_selection["e2e"]["status"] == "all"
    assert "**/conftest.py" in pytest_selection["e2e"]["reason"]
    playwright_selection = run_select(tmp_path, monkeypatch, repository, unit="false", e2e_map=mapping)
    assert playwright_selection["e2e"] == {
        "status": "selected",
        "reason": "1 changed file(s) mapped",
        "tests": ["e2e/test_home.py"],
    }


def test_select_without_vitest_output_leaves_unit_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--vitest-output is optional, and a unit selection without it says why it has none."""
    repository = merge_repository(tmp_path, {"frontend/src/a.ts": "changed\n"})
    monkeypatch.chdir(repository / "frontend")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    output = tmp_path / "out" / "selection.json"
    arguments = ["select", "--event-name", "pull_request", "--working-directory", "frontend", "--unit", "true"]
    assert affected_tests.main([*arguments, "--output", str(output)]) == 0
    document = affected_tests.read_selection(output)
    assert document is not None
    assert document["unit"]["status"] == "unavailable"
    assert "--vitest-output" in document["unit"]["reason"]


def run_pytest_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, e2e: affected_tests.SuiteDocument, cases: str
) -> tuple[dict[str, object], str, str]:
    """Run pytest-report on a selection and a JUnit report.

    Args:
        tmp_path: A scratch directory.
        monkeypatch: The pytest monkeypatch fixture.
        e2e: The end to end selection.
        cases: The testcase elements of the JUnit report.

    Returns:
        The report file, the job summary and the step outputs.
    """
    root = e2e_tree(tmp_path / "backend", ("e2e/test_home.py", "e2e/test_billing.py"))
    (root / "e2e-results.xml").write_text(JUNIT.format(cases=cases), encoding="utf-8")
    selection = {
        "version": 1,
        "event": "pull_request",
        "base": "b" * 40,
        "working_directory": "backend",
        "changed": ["backend/app/home.py"],
        "unit": suite("off"),
        "e2e": e2e,
    }
    (tmp_path / "selection.json").write_text(json.dumps(selection), encoding="utf-8")
    summary = tmp_path / "summary.md"
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    status = affected_tests.main(
        [
            "pytest-report",
            "--selection",
            str(tmp_path / "selection.json"),
            "--junit",
            str(root / "e2e-results.xml"),
            "--e2e-directory",
            "e2e",
            "--e2e-result",
            "failure",
            "--root",
            str(root),
            "--output",
            str(tmp_path / "out" / "report.json"),
        ]
    )
    assert status == 0
    report = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    return report, summary.read_text(encoding="utf-8"), outputs.read_text(encoding="utf-8")


def test_pytest_report_warns_on_a_miss_and_never_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing test file outside the selection is a miss, a warning and still exit 0."""
    cases = "\n".join([case("e2e.test_home", "test_loads"), case("e2e.test_billing", "test_pay", "failure")])
    report, summary, outputs = run_pytest_report(tmp_path, monkeypatch, suite("selected", ["e2e/test_home.py"]), cases)
    e2e = report["e2e"]
    assert isinstance(e2e, dict)
    assert (e2e["verdict"], e2e["missed"], e2e["selected"], e2e["total"]) == ("missed", ["e2e/test_billing.py"], 1, 2)
    assert "### Affected local end to end test selection (report-only)" in summary
    assert "MISSED a failure" in summary
    assert "| Unit tests |" not in summary
    assert "e2e-verdict=missed" in outputs
    assert (
        "::warning::The affected end to end test selection would have skipped failing files: e2e/test_billing.py"
        in (capsys.readouterr().out)
    )


def test_pytest_report_catches_failures_inside_the_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every failure pinned to a selected glob is caught, with no warning."""
    cases = "\n".join([case("e2e.test_home", "test_loads"), case("e2e.test_billing", "test_pay", "failure")])
    report, summary, _ = run_pytest_report(tmp_path, monkeypatch, suite("selected", ["e2e/test_bill*.py"]), cases)
    e2e = report["e2e"]
    assert isinstance(e2e, dict)
    assert e2e["verdict"] == "caught"
    assert "caught every failure" in summary
    assert "::warning::" not in capsys.readouterr().out


def test_pytest_report_without_a_junit_report_cannot_tell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed suite that left no JUnit XML gives cannot tell rather than a false catch."""
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    status = affected_tests.main(
        [
            "pytest-report",
            "--selection",
            str(tmp_path / "none.json"),
            "--junit",
            str(tmp_path / "none.xml"),
            "--e2e-directory",
            "e2e",
            "--e2e-result",
            "failure",
            "--root",
            str(tmp_path),
            "--output",
            str(tmp_path / "report.json"),
        ]
    )
    assert status == 0
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["e2e"]["verdict"] == "no-selection"
    assert report["e2e"]["reports"] == 0
    assert "no selection file" in (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_e2e_local_new_inputs_default_off() -> None:
    """A caller that sets none of the new inputs runs e2e-local exactly as before."""
    found = e2e_local_inputs()
    assert found["affected-tests"]["default"] == "off"
    for name in ("affected-tests-base", "affected-run-all-paths", "e2e-test-map", "e2e-smoke-tests", "tooling-ref"):
        assert found[name]["default"] == "", name
        assert found[name]["required"] is False, name
    assert found["check-name"]["default"] == "e2e (local)"


def test_e2e_local_keeps_its_job_suite_and_permissions() -> None:
    """The job name, permissions, gating suite command and check-name do not move."""
    job = e2e_local_job()
    assert job["name"] == "e2e (local)"
    assert job["permissions"] == {"contents": "read", "id-token": "write", "checks": "write"}
    assert e2e_local()["permissions"] == {"contents": "read"}
    suite_step = e2e_local_step("Run the suite")
    assert suite_step["continue-on-error"] is True
    assert "--junitxml=e2e-results.xml" in str(suite_step["run"])
    assert "affected" not in str(suite_step)
    assert e2e_local_step("Check out the repository")["with"]["fetch-depth"] == (
        "${{ inputs.affected-tests == 'report' && 2 || 1 }}"
    )
    for name in ("Publish the check run", "Report the suite outcome"):
        assert "affected" not in str(e2e_local_step(name)), name


def test_e2e_local_report_steps_are_best_effort_pinned_and_gated_on_report() -> None:
    """Every new step is skipped when off, cannot fail the job, and reuses the file's pins."""
    found = e2e_local_job()["steps"]
    assert isinstance(found, list)
    names = [entry.get("name") for entry in found]
    assert names.index("Select the affected tests") < names.index("Run the suite")
    assert names.index("Run the suite") < names.index("Compare the selection with the full run")
    assert e2e_local_step("Resolve the tooling ref")["if"] == "inputs.affected-tests == 'report'"
    for name in E2E_LOCAL_NEW_STEPS:
        entry = e2e_local_step(name)
        assert entry.get("continue-on-error") is True, name
        assert entry.get("if"), name
        uses = entry.get("uses")
        assert uses is None or str(uses) in {CHECKOUT_PIN, SCANNED_UPLOAD}, name
        assert "${{" not in str(entry.get("run", "")), name
        assert "cache" not in str(uses or ""), name
    tooling = e2e_local_step("Check out the affected test tooling")["with"]
    assert tooling["repository"] == "WebbPulse/.github"
    assert tooling["persist-credentials"] is False
    select = e2e_local_step("Select the affected tests")["run"]
    assert "--e2e-runner pytest" in str(select)
    assert "--unit false" in str(select)
    check = e2e_local_step("Check the affected-tests input")
    assert check["if"] == "inputs.affected-tests != 'off' && inputs.affected-tests != 'report'"
    assert "${{" not in str(check["run"])


def test_e2e_local_report_reads_the_suite_outcome_not_the_page_budget() -> None:
    """The comparison judges the pytest run itself, which already writes the JUnit XML it reads."""
    report = e2e_local_step("Compare the selection with the full run")
    assert report["env"]["E2E_RESULT"] == "${{ steps.suite.outcome }}"
    assert "--junit e2e-results.xml" in str(report["run"])
    assert str(report["if"]).startswith("!cancelled() && ")
    upload = e2e_local_step("Upload the affected test report")
    assert upload["with"]["name"] == "${{ steps.affected-names.outputs.e2e-local-report-artifact }}"
