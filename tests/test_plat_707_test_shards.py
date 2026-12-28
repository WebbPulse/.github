"""PLAT-707: sharded Vitest and Playwright jobs in typescript-ci.yml, and tools/test-shards."""

from __future__ import annotations

import json
import re
import sys
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "shards-caller"
sys.path.insert(0, str(ROOT / "tools" / "test-shards"))

import test_shards  # noqa: E402

LOOKUP = re.compile(r"fromJSON\('(\{.*?\})'\)\[format\('\{0\}', inputs\.(\w[\w-]*)\)\] \|\| fromJSON\('\[0\]'\)")


def load(name: str) -> dict[str, object]:
    """Load a workflow file.

    Args:
        name: The file name under .github/workflows.

    Returns:
        The parsed workflow.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def jobs() -> dict[str, dict[str, object]]:
    """Return the jobs of typescript-ci.yml.

    Returns:
        The jobs by id.
    """
    found = load("typescript-ci.yml")["jobs"]
    assert isinstance(found, dict)
    return found


def inputs() -> dict[str, dict[str, object]]:
    """Return the workflow_call inputs of typescript-ci.yml.

    Returns:
        The inputs by name.
    """
    document = load("typescript-ci.yml")
    trigger = document.get("on", document.get(True))
    assert isinstance(trigger, dict)
    return trigger["workflow_call"]["inputs"]


def steps(job: str) -> list[dict[str, object]]:
    """Return the steps of a typescript-ci.yml job.

    Args:
        job: The job id.

    Returns:
        The job's steps.
    """
    return jobs()[job]["steps"]


def step(job: str, name: str) -> dict[str, object]:
    """Return one named step of a typescript-ci.yml job.

    Args:
        job: The job id.
        name: The step name.

    Returns:
        The step.
    """
    matches = [entry for entry in steps(job) if entry.get("name") == name]
    assert len(matches) == 1, f"{job} has {len(matches)} steps named {name!r}"
    return matches[0]


def names(job: str) -> list[str]:
    """Return the step names of a typescript-ci.yml job, in order.

    Args:
        job: The job id.

    Returns:
        The step names.
    """
    return [str(entry.get("name")) for entry in steps(job)]


def matrix_lookup(job: str) -> tuple[dict[str, list[int]], str]:
    """Parse a shard job's matrix lookup table out of its expression.

    Args:
        job: The job id.

    Returns:
        The table and the input it is keyed by.
    """
    expression = jobs()[job]["strategy"]["matrix"]["shard"]
    match = LOOKUP.search(expression)
    assert match, expression
    return json.loads(match.group(1)), match.group(2)


@pytest.mark.parametrize("raw", ["1", "3", "8", " 2 "])
def test_parse_count_accepts_whole_numbers_from_one_to_eight(raw: str) -> None:
    """Counts from 1 to 8 are read as numbers."""
    assert test_shards.parse_count(raw) == int(raw)


@pytest.mark.parametrize("raw", ["0", "9", "-1", "2.5", "three", ""])
def test_parse_count_rejects_anything_else(raw: str) -> None:
    """Counts outside 1 to 8, or not whole numbers, fail with the input name."""
    with pytest.raises(test_shards.ShardError, match="vitest-shards"):
        test_shards.parse_count(raw)
    with pytest.raises(test_shards.ShardError, match="playwright-shards"):
        test_shards.parse_count(raw, "playwright")


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("npm run test:run", "npm run test:run --"),
        ("npm run test:run -- --coverage", "npm run test:run -- --coverage"),
        ("npm test", "npm test --"),
        ("pnpm test", "pnpm test"),
        ("npx vitest run", "npx vitest run"),
        ("  npx playwright test  ", "npx playwright test"),
    ],
)
def test_forwards_arguments_adds_the_npm_separator_only_when_missing(command: str, expected: str) -> None:
    """An npm command gets a -- so appended flags reach the runner; other commands do not."""
    assert test_shards.forwards_arguments(command) == expected


@pytest.mark.parametrize("command", ["", "   ", "npm run 'unclosed"])
def test_forwards_arguments_rejects_empty_or_invalid_commands(command: str) -> None:
    """An empty or unparsable command fails instead of running nothing."""
    with pytest.raises(test_shards.ShardError, match="playwright-command"):
        test_shards.forwards_arguments(command, "playwright")


def test_vitest_shard_runs_one_shard_with_a_blob_and_no_thresholds() -> None:
    """A Vitest shard selects its slice, writes a blob and zeroes the global thresholds."""
    plan = test_shards.plan_vitest_shard("npm run test:run -- --coverage", 2, 3, "/tmp/blobs/", "frontend")
    assert plan.command == (
        "npm run test:run -- --coverage --shard=2/3 --reporter=default --reporter=blob"
        " --outputFile.blob=/tmp/blobs/blob-2-3.json --coverage.thresholds.lines=0"
        " --coverage.thresholds.functions=0 --coverage.thresholds.branches=0"
        " --coverage.thresholds.statements=0"
    )
    assert plan.artifact == "vitest-blob-frontend-shard-2"


def test_vitest_shard_adds_the_separator_for_npm() -> None:
    """A bare npm script still passes the shard flags to Vitest."""
    plan = test_shards.plan_vitest_shard("npm run test:run", 1, 2, "/b", "")
    assert plan.command.startswith("npm run test:run -- --shard=1/2 ")
    assert plan.artifact == "vitest-blob-shard-1"


def test_playwright_shard_runs_one_shard_with_the_list_and_blob_reporters() -> None:
    """A Playwright shard selects its slice and writes a blob beside the list output."""
    plan = test_shards.plan_playwright_shard("npx playwright test", 3, 3, "apps/web")
    assert plan.command == "npx playwright test --shard=3/3 --reporter=list,blob"
    assert plan.artifact == "playwright-blob-apps-web-shard-3"
    npm = test_shards.plan_playwright_shard("npm run e2e", 1, 2, "")
    assert npm.command == "npm run e2e -- --shard=1/2 --reporter=list,blob"


@pytest.mark.parametrize(("index", "count"), [(0, 3), (4, 3), (1, 1), (1, 9)])
def test_shard_plans_reject_an_index_or_count_out_of_range(index: int, count: int) -> None:
    """Shard jobs only run with 2 to 8 shards and an index inside the count."""
    with pytest.raises(test_shards.ShardError):
        test_shards.plan_vitest_shard("npx vitest run", index, count, "/b", "")
    with pytest.raises(test_shards.ShardError):
        test_shards.plan_playwright_shard("npx playwright test", index, count, "")


@pytest.mark.parametrize(
    ("directory", "expected"),
    [
        ("", "vitest-blob"),
        (".", "vitest-blob"),
        ("./frontend", "vitest-blob-frontend"),
        ("apps/web app/", "vitest-blob-apps-web-app"),
        ("packages/@scope/ui", "vitest-blob-packages-scope-ui"),
    ],
)
def test_artifact_prefix_matches_the_playwright_report_naming(directory: str, expected: str) -> None:
    """Artifacts are named after the working directory the way the Playwright report is."""
    assert test_shards.artifact_prefix(directory) == expected
    assert test_shards.artifact_prefix(directory, "playwright") == expected.replace("vitest", "playwright", 1)


def test_merge_patterns_match_their_own_shards_only() -> None:
    """A report job downloads its own shards and not another working directory's."""
    vitest = test_shards.plan_vitest_merge("npx vitest run", "/b", "web", Path("/x/vitest"))
    playwright = test_shards.plan_playwright_merge("/b", "web", Path("/x/playwright"))
    for plan, runner in ((vitest, "vitest"), (playwright, "playwright")):
        own = [test_shards.artifact_prefix("web", runner) + f"-shard-{index}" for index in (1, 2, 3)]
        assert all(fnmatch(name, plan.pattern) for name in own)
        assert not fnmatch(test_shards.artifact_prefix("web-admin", runner) + "-shard-1", plan.pattern)
        other = "playwright" if runner == "vitest" else "vitest"
        assert not fnmatch(test_shards.artifact_prefix("web", other) + "-shard-1", plan.pattern)


def test_vitest_merge_repeats_the_callers_coverage_flags() -> None:
    """The merged run writes the coverage the caller asked for and keeps its thresholds."""
    plan = test_shards.plan_vitest_merge(
        "npm run test:run -- --coverage --coverage.reporter=json-summary --silent",
        "/tmp/blobs",
        "",
        Path("/w/node_modules/.bin/vitest"),
    )
    assert plan.command == "/w/node_modules/.bin/vitest --merge-reports=/tmp/blobs --coverage --coverage.reporter=json-summary"
    assert "thresholds" not in plan.command


def test_vitest_merge_without_coverage_only_merges() -> None:
    """A caller without coverage gets a merge without coverage."""
    plan = test_shards.plan_vitest_merge("pnpm vitest run", "/b", "", Path("/v"))
    assert plan.command == "/v --merge-reports=/b"


def test_playwright_merge_writes_one_html_report() -> None:
    """The Playwright report job merges every blob into the html reporter."""
    plan = test_shards.plan_playwright_merge("/tmp/pw", "", Path("/w/node_modules/.bin/playwright"))
    assert plan.command == "/w/node_modules/.bin/playwright merge-reports --reporter=html /tmp/pw"
    assert plan.pattern == "playwright-blob-shard-*"


@pytest.mark.parametrize("binary", ["vitest", "playwright"])
def test_find_binary_walks_up_to_a_hoisted_node_modules(tmp_path: Path, binary: str) -> None:
    """A workspaces monorepo's hoisted binary is found from a package directory."""
    hoisted = tmp_path / "node_modules" / ".bin" / binary
    hoisted.parent.mkdir(parents=True)
    hoisted.touch()
    package = tmp_path / "packages" / "app"
    package.mkdir(parents=True)
    assert test_shards.find_binary(binary, package, tmp_path) == hoisted.resolve()


def test_find_binary_stops_at_the_workspace(tmp_path: Path) -> None:
    """A binary above the workspace is not used, and the error names the input to turn off."""
    above = tmp_path / "node_modules" / ".bin" / "playwright"
    above.parent.mkdir(parents=True)
    above.touch()
    workspace = tmp_path / "repo"
    package = workspace / "web"
    package.mkdir(parents=True)
    with pytest.raises(test_shards.ShardError, match="set playwright-shards to 1"):
        test_shards.find_binary("playwright", package, workspace)


def test_cli_writes_the_shard_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both shard subcommands write command and artifact to GITHUB_OUTPUT."""
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert test_shards.main(["vitest-shard", "--test-command", "npx vitest run", "--index", "1", "--count", "2", "--blob-dir", "/b"]) == 0
    assert test_shards.main(["playwright-shard", "--playwright-command", "npx playwright test", "--index", "2", "--count", "2"]) == 0
    lines = output.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "command=npx vitest run --shard=1/2 --reporter=default --reporter=blob --outputFile.blob=/b/blob-1-2.json"
        " --coverage.thresholds.lines=0 --coverage.thresholds.functions=0 --coverage.thresholds.branches=0"
        " --coverage.thresholds.statements=0",
        "artifact=vitest-blob-shard-1",
        "command=npx playwright test --shard=2/2 --reporter=list,blob",
        "artifact=playwright-blob-shard-2",
    ]


def test_cli_writes_the_merge_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both merge subcommands find the binary from the working directory."""
    for binary in ("vitest", "playwright"):
        path = tmp_path / "node_modules" / ".bin" / binary
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.chdir(tmp_path)
    assert test_shards.main(["vitest-merge", "--test-command", "npx vitest run --coverage", "--blob-dir", "/b", "--workspace", str(tmp_path)]) == 0
    assert test_shards.main(["playwright-merge", "--blob-dir", "/p", "--working-directory", "web", "--workspace", str(tmp_path)]) == 0
    bin_dir = (tmp_path / "node_modules" / ".bin").resolve()
    assert output.read_text(encoding="utf-8").splitlines() == [
        f"command={bin_dir / 'vitest'} --merge-reports=/b --coverage",
        "pattern=vitest-blob-shard-*",
        f"command={bin_dir / 'playwright'} merge-reports --reporter=html /p",
        "pattern=playwright-blob-web-shard-*",
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["vitest-shard", "--test-command", "npx vitest run", "--index", "0", "--count", "12", "--blob-dir", "/b"],
        ["playwright-shard", "--playwright-command", "npx playwright test", "--index", "x", "--count", "3"],
    ],
)
def test_cli_fails_on_a_fallback_matrix_entry(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    """The [0] fallback matrix entry, or a count out of range, fails the job with an error annotation."""
    assert test_shards.main(argv) == 1
    assert capsys.readouterr().out.startswith("::error::")


@pytest.mark.parametrize("name", ["vitest-shards", "playwright-shards"])
def test_shard_inputs_default_to_one(name: str) -> None:
    """Callers who do not opt in keep a single test job."""
    spec = inputs()[name]
    assert spec["type"] == "number"
    assert spec["default"] == 1
    assert spec.get("required", False) is False


def test_the_main_job_runs_unit_tests_only_without_shards() -> None:
    """The main job keeps its check name and every static check, and hands tests to shards when asked."""
    main = jobs()["typescript-ci"]
    assert main["name"] == "Lint, type check, test and build"
    assert "inputs.vitest-shards == 1" in step("typescript-ci", "Unit tests")["if"]
    assert "inputs.vitest-shards == 1" in step("typescript-ci", "Gate the unit test coverage")["if"]
    for entry in steps("typescript-ci"):
        if entry.get("name") not in ("Unit tests", "Gate the unit test coverage"):
            assert "vitest-shards" not in str(entry.get("if", ""))
    assert "needs" not in main


@pytest.mark.parametrize(("job", "smallest"), [("vitest-shards", 2), ("playwright", 1)])
def test_shard_matrices_list_one_entry_per_shard(job: str, smallest: int) -> None:
    """The lookup table maps each count to shards 1 to n and anything else to the failing [0]."""
    table, key = matrix_lookup(job)
    assert key == ("vitest-shards" if job == "vitest-shards" else "playwright-shards")
    assert table == {str(count): list(range(1, count + 1)) for count in range(smallest, test_shards.MAX_SHARDS + 1)}
    assert jobs()[job]["strategy"]["fail-fast"] is False


def test_vitest_shard_job() -> None:
    """Vitest shards run beside the main job and upload one blob each."""
    job = jobs()["vitest-shards"]
    assert job["name"] == (
        "Unit tests (shard ${{ matrix.shard }} of "
        "${{ inputs.vitest-shard-target-seconds == '' && inputs.vitest-shards || needs.vitest-plan.outputs.count }})"
    )
    assert "inputs.vitest-shard-target-seconds == '' && inputs.vitest-shards != 1" in job["if"]
    assert job["needs"] == ["vitest-plan"]
    order = names("vitest-shards")
    assert order.index("Plan the shard") < order.index("Unit tests") < order.index("Upload the shard report")
    assert "vitest-shard" in step("vitest-shards", "Plan the shard")["run"]
    upload = step("vitest-shards", "Upload the shard report")["with"]
    assert upload["name"] == "${{ steps.plan.outputs.artifact }}"
    assert upload["if-no-files-found"] == "error"


def test_vitest_report_job() -> None:
    """The report job merges every shard and gates coverage on the whole suite."""
    job = jobs()["vitest-report"]
    assert job["name"] == "Unit test report"
    assert job["needs"] == ["vitest-plan", "vitest-shards"]
    assert job["if"] == "!cancelled() && needs.vitest-shards.result == 'success'"
    order = names("vitest-report")
    sequence = ["Plan the merge", "Download the shard reports", "Merge the unit test reports", "Gate the unit test coverage"]
    assert [name for name in order if name in sequence] == sequence
    assert "vitest-merge" in step("vitest-report", "Plan the merge")["run"]
    download = step("vitest-report", "Download the shard reports")["with"]
    assert download["pattern"] == "${{ steps.plan.outputs.pattern }}"
    assert download["merge-multiple"] is True


def test_playwright_job_keeps_its_name_without_shards() -> None:
    """One Playwright job keeps the existing check name; shards get numbered names."""
    name = jobs()["playwright"]["name"]
    assert name == (
        "${{ inputs.playwright-shards == 1 && 'Playwright end to end tests' || "
        "format('Playwright end to end tests (shard {0} of {1})', matrix.shard, inputs.playwright-shards) }}"
    )
    assert jobs()["playwright"]["if"] == "inputs.run-playwright"


def test_playwright_job_runs_the_plain_command_without_shards() -> None:
    """Without shards the command, report and artifact name are what they were before."""
    plan = step("playwright", "Plan the shard")
    assert plan["if"] == "inputs.playwright-shards != 1"
    assert "playwright-shard" in plan["run"]
    run = step("playwright", "Run Playwright tests")
    assert run["env"]["PLAYWRIGHT_COMMAND"] == (
        "${{ steps.affected-playwright.outputs.command || "
        "(inputs.playwright-shards == 1 && inputs.playwright-command || steps.plan.outputs.command) }}"
    )
    assert run["env"]["PLAYWRIGHT_BLOB_OUTPUT_DIR"] == (
        "${{ inputs.playwright-shards != 1 && format('{0}/playwright-blobs', runner.temp) || '' }}"
    )
    report = step("playwright", "Upload the Playwright report")
    assert report["if"] == "always() && steps.scanned-upload-tooling.outcome == 'success'"
    assert report["with"]["name"] == (
        "${{ inputs.playwright-shards == 1 && steps.report-name.outputs.name || "
        "format('{0}-shard-{1}', steps.report-name.outputs.name, matrix.shard) }}"
    )
    for tooling in ("Resolve the tooling ref", "Check out the CI tooling", "Move the shard tooling out of the workspace"):
        assert "if" not in step("playwright", tooling)


def test_playwright_shards_upload_their_blobs() -> None:
    """Each shard uploads its blob even when its tests fail, so the merged report shows the failures."""
    upload = step("playwright", "Upload the shard blob report")
    assert upload["if"] == (
        "always() && inputs.playwright-shards != 1 && steps.plan.outcome == 'success'"
        " && steps.scanned-upload-tooling.outcome == 'success'"
    )
    assert upload["with"]["name"] == "${{ steps.plan.outputs.artifact }}"
    assert upload["with"]["path"] == "${{ runner.temp }}/playwright-blobs/"


def test_playwright_report_job() -> None:
    """The report job merges the shards into one HTML report under the usual name."""
    job = jobs()["playwright-report"]
    assert job["name"] == "Playwright report"
    assert job["needs"] == ["playwright"]
    assert "inputs.playwright-shards != 1" in job["if"]
    assert "always()" in job["if"]
    sequence = ["Name the Playwright report", "Plan the merge", "Download the shard reports", "Merge the Playwright reports", "Upload the Playwright report"]
    assert [name for name in names("playwright-report") if name in sequence] == sequence
    assert "playwright-merge" in step("playwright-report", "Plan the merge")["run"]
    upload = step("playwright-report", "Upload the Playwright report")["with"]
    assert upload["name"] == "${{ steps.report-name.outputs.name }}"
    assert step("playwright-report", "Name the Playwright report")["run"] == step("playwright", "Name the Playwright report")["run"]


def test_all_checks_passed_waits_for_every_shard_job() -> None:
    """The required check covers the shard and report jobs."""
    final = jobs()["all-checks-passed"]
    assert final["needs"] == ["typescript-ci", "vitest-plan", "vitest-shards", "vitest-report", "playwright", "playwright-report", "property-tests"]


@pytest.mark.parametrize("job", ["vitest-shards", "vitest-report", "playwright-report"])
def test_new_jobs_set_up_like_the_main_job(job: str) -> None:
    """The shard and report jobs install the project exactly as the main job does."""
    shared = ["Check out the repository", "Resolve the tooling ref", "Check out the CI tooling", "Set up Node.js and install dependencies"]
    for name in shared:
        expected = step("typescript-ci", name)
        if name == "Check out the repository":
            options = {key: value for key, value in expected["with"].items() if key != "fetch-depth"}
            expected = {**expected, "with": options}
        assert step(job, name) == expected or name == "Check out the CI tooling"
    assert [name for name in names(job) if name in shared] == shared


def test_repo_ci_runs_the_sharded_fixture() -> None:
    """The repo's own CI shards both runners on a real fixture."""
    ci = load("ci.yml")["jobs"]
    caller = ci["typescript-ci-shards"]
    assert caller["uses"] == "./.github/workflows/typescript-ci.yml"
    assert caller["with"]["vitest-shards"] == 3
    assert caller["with"]["playwright-shards"] == 3
    assert caller["with"]["run-playwright"] is True
    assert caller["with"]["working-directory"] == "tests/fixtures/shards-caller"
    assert "typescript-ci-shards" in ci["all-checks-passed"]["needs"]
    assert "thresholds" in (FIXTURE / "vitest.config.js").read_text(encoding="utf-8")
    assert len(list((FIXTURE / "test").glob("*.test.js"))) >= 3
    assert len(list((FIXTURE / "e2e").glob("*.spec.js"))) >= 3
