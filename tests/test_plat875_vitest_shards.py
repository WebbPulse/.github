"""PLAT-875: Vitest shards sized and balanced from recorded durations."""

from __future__ import annotations

import gzip
import json
import shlex
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "typescript-ci.yml"
sys.path.insert(0, str(ROOT / "tools" / "test-shards"))

import test_shards  # noqa: E402

CACHE_PIN = "55cc8345863c7cc4c66a329aec7e433d2d1c52a9"
SAVE_EVENTS = "contains(fromJSON('[\"push\",\"schedule\",\"workflow_dispatch\"]'), github.event_name)"


def jobs() -> dict[str, dict[str, object]]:
    """Return the jobs of typescript-ci.yml.

    Returns:
        The jobs by id.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document["jobs"]


def inputs() -> dict[str, dict[str, object]]:
    """Return the workflow_call inputs of typescript-ci.yml.

    Returns:
        The inputs by name.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    trigger = document.get("on", document.get(True))
    return trigger["workflow_call"]["inputs"]


def step(job: str, name: str) -> dict[str, object]:
    """Return one named step of a typescript-ci.yml job.

    Args:
        job: The job id.
        name: The step name.

    Returns:
        The step.
    """
    matches = [entry for entry in jobs()[job]["steps"] if entry.get("name") == name]
    assert len(matches) == 1, f"{job} has {len(matches)} steps named {name!r}"
    return matches[0]


def unescape(pattern: str) -> str:
    """Undo glob_escape.

    Args:
        pattern: An escaped glob.

    Returns:
        The literal path.
    """
    out: list[str] = []
    escaped = False
    for character in pattern:
        if escaped or character != "\\":
            out.append(character)
            escaped = False
        else:
            escaped = True
    return "".join(out)


def vitest_selects(arguments: list[str], files: list[str], root: Path) -> set[str]:
    """Model which files Vitest 5 runs for a shard's arguments.

    Filters are case-insensitive substrings of the relative path, or prefixes of the
    absolute path when absolute; an escaped --exclude glob matches its one path.

    Args:
        arguments: The arguments selection() returned.
        files: Every test file on disk, relative to root.
        root: The working directory.

    Returns:
        The files that run.
    """
    if any(argument.startswith("--shard=") for argument in arguments):
        index, count = (int(part) for part in arguments[0].removeprefix("--shard=").split("/"))
        return {path for number, path in enumerate(sorted(files)) if number % count == index - 1}
    excludes = {unescape(argument.removeprefix("--exclude=")) for argument in arguments if argument.startswith("--exclude=")}
    filters = [argument for argument in arguments if not argument.startswith("--")]
    selected: set[str] = set()
    for path in files:
        absolute = str(root / path)
        if absolute in excludes:
            continue
        if not filters:
            selected.add(path)
            continue
        relative = path.lower()
        for item in filters:
            if (item.startswith("/") and absolute.startswith(item)) or item.lower() in relative or str(Path(item).relative_to(root)).lower() in relative:
                selected.add(path)
    return selected


def run_all(plan: test_shards.PlanDocument, files: list[str], root: Path) -> dict[str, list[int]]:
    """Run every shard of a plan through the Vitest model.

    Args:
        plan: The plan document.
        files: Every test file on disk.
        root: The working directory.

    Returns:
        The shards each file ran in.
    """
    runs: dict[str, list[int]] = {path: [] for path in files}
    for index in range(1, plan["count"] + 1):
        for path in vitest_selects(test_shards.selection(plan, index, root), files, root):
            runs[path].append(index)
    return runs


def document(durations: dict[str, float], target: float = 10.0, max_shards: int = 8, fallback: int = 2) -> test_shards.PlanDocument:
    """Plan and serialise in one step.

    Args:
        durations: The recorded seconds per file.
        target: The target seconds.
        max_shards: The shard cap.
        fallback: The fallback count.

    Returns:
        The plan document.
    """
    plan = test_shards.plan_vitest_shards(durations, target, max_shards, fallback)
    return test_shards.plan_document(plan, durations, target, "web")


def blob(root: Path, files: dict[str, tuple[float, float]]) -> bytes:
    """Build a flatted Vitest blob report.

    Args:
        root: The absolute working directory.
        files: Collect and run milliseconds per relative path.

    Returns:
        The encoded blob.
    """
    table: list[object] = [["1", "2", "3", None, 0, "4"], "5.1.2", [], [], {}]
    references: list[str] = []
    for path, (collect, run) in files.items():
        base = len(table)
        table.append({"filepath": str(base + 1), "name": path, "environmentLoad": 1, "prepareDuration": 2, "collectDuration": collect, "setupDuration": 3, "result": str(base + 2)})
        table.append(str(root / path))
        table.append({"state": "pass", "startTime": 0, "duration": run})
        references.append(str(base))
    table[2] = references
    return json.dumps(table).encode("utf-8")


def test_an_unrecorded_file_runs_exactly_once_in_shard_one(tmp_path: Path) -> None:
    """A file the durations do not know runs in shard 1 only, every planned file in its own shard."""
    durations = {f"src/f{number}.test.ts": float(number) for number in range(1, 9)}
    plan = document(durations, target=9.0)
    files = [*durations, "src/new.test.ts", "src/nested/fresh.spec.tsx"]
    runs = run_all(plan, files, tmp_path)
    assert all(len(shards) == 1 for shards in runs.values()), runs
    assert runs["src/new.test.ts"] == [1]
    assert runs["src/nested/fresh.spec.tsx"] == [1]
    for number, assigned in enumerate(plan["shards"], start=1):
        assert all(runs[path] == [number] for path in assigned)


def test_a_longer_planned_path_its_filter_matches_stays_in_its_own_shard(tmp_path: Path) -> None:
    """Another shard's file that a filter also matches is excluded there."""
    durations = {"src/a.test.ts": 5.0, "src/a.test.ts.test.ts": 5.0, "src/b.test.ts": 5.0}
    plan = document(durations, target=5.0)
    assert plan["count"] == 3
    runs = run_all(plan, list(durations), tmp_path)
    assert all(len(shards) == 1 for shards in runs.values()), runs


def test_a_deleted_planned_file_leaves_its_shard_passing_with_no_tests(tmp_path: Path) -> None:
    """A recorded file gone from disk makes its shard select nothing, which --passWithNoTests allows."""
    plan = document({"src/a.test.ts": 5.0, "src/gone.test.ts": 5.0}, target=5.0)
    gone = next(index for index, files in enumerate(plan["shards"], start=1) if "src/gone.test.ts" in files)
    arguments = test_shards.selection(plan, gone, tmp_path)
    if gone > 1:
        assert "--passWithNoTests" in arguments
    assert vitest_selects(arguments, ["src/a.test.ts"], tmp_path) <= ({"src/a.test.ts"} if gone == 1 else set())


def test_glob_named_files_are_pinned_to_shard_one(tmp_path: Path) -> None:
    """Route files like [id].test.ts never become filters, which npm's shell would expand."""
    durations = {"src/[id].test.ts": 20.0, "src/{a,b}.test.ts": 20.0, "src/plain.test.ts": 1.0, "src/other.test.ts": 1.0}
    plan = document(durations, target=5.0)
    assert plan["count"] == 3
    assert set(plan["shards"][0]) >= {"src/[id].test.ts", "src/{a,b}.test.ts"}
    for index in range(2, plan["count"] + 1):
        filters = [argument for argument in test_shards.selection(plan, index, tmp_path) if not argument.startswith("--")]
        assert filters
        assert not any(character in argument for argument in filters for character in "[]{}*?")
    runs = run_all(plan, [*durations, "src/i.test.ts"], tmp_path)
    assert all(len(shards) == 1 for shards in runs.values()), runs


def test_only_glob_named_files_plan_one_shard() -> None:
    """With every file pinned there is only one shard to fill."""
    plan = test_shards.plan_vitest_shards({"src/[a].test.ts": 50.0, "src/[b].test.ts": 50.0}, 1.0, 8, 3)
    assert plan.count == 1


def test_selection_refuses_an_empty_later_shard(tmp_path: Path) -> None:
    """An empty filter list would run the whole suite again, so it is an error."""
    plan = document({"src/a.test.ts": 5.0, "src/b.test.ts": 5.0}, target=5.0)
    plan["shards"][1] = []
    with pytest.raises(test_shards.ShardError, match="Shard 2"):
        test_shards.selection(plan, 2, tmp_path)


def test_without_durations_the_count_falls_back_to_vitest_shards(tmp_path: Path) -> None:
    """No recorded data plans vitest-shards shards with Vitest's own split."""
    plan = test_shards.plan_vitest_shards({}, 30.0, 8, 3)
    assert (plan.mode, plan.count, plan.shards) == ("count", 3, ())
    serialised = test_shards.plan_document(plan, {}, 30.0, "web")
    assert test_shards.selection(serialised, 2, tmp_path) == ["--shard=2/3"]
    single = test_shards.plan_document(test_shards.plan_vitest_shards({}, 30.0, 8, 1), {}, 30.0, "web")
    assert test_shards.selection(single, 1, tmp_path) == []


@pytest.mark.parametrize(
    ("durations", "target", "max_shards", "expected"),
    [
        ({"a.test.ts": 100.0, "b.test.ts": 100.0, "c.test.ts": 100.0}, 10.0, 8, 3),
        ({f"f{number}.test.ts": 100.0 for number in range(20)}, 10.0, 8, 8),
        ({f"f{number}.test.ts": 100.0 for number in range(20)}, 10.0, 4, 4),
        ({"a.test.ts": 1.0, "b.test.ts": 1.0}, 60.0, 8, 1),
        ({"a.test.ts": 0.0, "b.test.ts": 0.0}, 60.0, 8, 1),
        ({f"f{number}.test.ts": 10.0 for number in range(10)}, 25.0, 8, 4),
    ],
)
def test_count_is_clamped(durations: dict[str, float], target: float, max_shards: int, expected: int) -> None:
    """The count is ceil(total / target), at least 1, at most max_shards and the file count."""
    plan = test_shards.plan_vitest_shards(durations, target, max_shards, 2)
    assert plan.count == expected
    assert len(plan.shards) == expected
    assert all(plan.shards)
    assert sorted(path for files in plan.shards for path in files) == sorted(durations)


def test_packing_is_deterministic_and_balanced() -> None:
    """The same durations in any order give the same plan, lightest shard first."""
    durations = {f"src/f{number:02}.test.ts": float((number * 7) % 13 + 1) for number in range(30)}
    first = test_shards.plan_vitest_shards(durations, 30.0, 8, 2)
    second = test_shards.plan_vitest_shards(dict(reversed(list(durations.items()))), 30.0, 8, 2)
    assert first == second
    assert list(first.loads) == sorted(first.loads)
    assert max(first.loads) - min(first.loads) <= max(durations.values())


def test_every_shard_gets_a_file_even_when_one_file_dominates() -> None:
    """Zero-second files still spread so no later shard is empty."""
    durations = {"big.test.ts": 100.0, "a.test.ts": 0.0, "b.test.ts": 0.0}
    plan = test_shards.plan_vitest_shards(durations, 10.0, 8, 2)
    assert plan.count == 3
    assert all(plan.shards)
    assert plan.oversized == ("big.test.ts",)


@pytest.mark.parametrize(
    ("path", "expected"),
    [("src/[id].test.ts", "src/\\[id\\].test.ts"), ("a/(g)/b{1,2}?.ts", "a/\\(g\\)/b\\{1,2\\}\\?.ts"), ("plain/a.test.ts", "plain/a.test.ts")],
)
def test_glob_escape(path: str, expected: str) -> None:
    """Every glob metacharacter is escaped."""
    assert test_shards.glob_escape(path) == expected
    assert unescape(expected) == path


@pytest.mark.parametrize("path", ["", "/abs.test.ts", "a/../b.test.ts", "./a.test.ts", "a\\b.test.ts", "a:1.test.ts", "a\nb.test.ts", "a" * 1100])
def test_is_test_path_rejects_unsafe_paths(path: str) -> None:
    """Absolute, traversing, line-filter and control-character paths are never planned."""
    assert not test_shards.is_test_path(path)


def test_scope_is_safe_and_keeps_working_directories_apart() -> None:
    """Scopes use only safe characters and never prefix one another."""
    scopes = [test_shards.durations_scope(directory) for directory in ["", ".", "web", "web-app", "web/app", "apps/web app/"]]
    assert scopes[0] == scopes[1]
    assert scopes[0].startswith("root-")
    assert all(set(scope) <= set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-") for scope in scopes)
    distinct = scopes[1:]
    assert len(set(distinct)) == len(distinct)
    assert not any(a != b and b.startswith(a + "-") for a in distinct for b in distinct)


def test_durations_from_another_directory_are_ignored(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A cached file for another working directory, or a corrupt one, plans as if nothing were recorded."""
    path = tmp_path / "durations.json"
    path.write_text(json.dumps(test_shards.durations_document({"a.test.ts": 1.0}, "other")), encoding="utf-8")
    assert test_shards.load_durations(path, "web") == {}
    path.write_text("{", encoding="utf-8")
    assert test_shards.load_durations(path, "web") == {}
    assert test_shards.load_durations(tmp_path / "missing.json", "web") == {}
    assert "::notice::" in capsys.readouterr().out


def test_read_plan_round_trips_and_rejects_tampering(tmp_path: Path) -> None:
    """The plan file reads back as written and refuses one that is not a plan."""
    plan = document({"src/a.test.ts": 5.0, "src/b.test.ts": 5.0}, target=5.0)
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    assert test_shards.read_plan(path) == plan
    for broken in ({**plan, "version": 9}, {**plan, "count": 3}, {**plan, "shards": [["/etc/passwd"], ["src/b.test.ts"]]}):
        path.write_text(json.dumps(broken), encoding="utf-8")
        with pytest.raises(test_shards.ShardError):
            test_shards.read_plan(path)


def test_shards_refuse_a_matrix_that_disagrees_with_the_plan() -> None:
    """A shard job whose count or working directory differs from the plan fails."""
    plan = document({"src/a.test.ts": 5.0, "src/b.test.ts": 5.0}, target=5.0)
    test_shards.check_plan(plan, 2, "web")
    with pytest.raises(test_shards.ShardError):
        test_shards.check_plan(plan, 3, "web")
    with pytest.raises(test_shards.ShardError):
        test_shards.check_plan(plan, 2, "api")


def test_planned_shard_command_keeps_the_blob_and_zeroed_thresholds(tmp_path: Path) -> None:
    """A planned shard adds its selection before the usual reporter and threshold flags."""
    plan = document({"src/a.test.ts": 5.0, "src/b.test.ts": 5.0}, target=5.0)
    shard = test_shards.plan_planned_vitest_shard("npm run test:run -- --coverage", 2, plan, "/b", tmp_path)
    words = shlex.split(shard.command)
    assert words[:4] == ["npm", "run", "test:run", "--"]
    assert words[-7:] == [
        "--reporter=default",
        "--reporter=blob",
        "--outputFile.blob=/b/blob-2-2.json",
        *(f"--coverage.thresholds.{name}=0" for name in ("lines", "functions", "branches", "statements")),
    ]
    assert shard.artifact == "vitest-blob-web-shard-2"


def test_blob_seconds_reads_plain_and_gzipped_reports(tmp_path: Path) -> None:
    """Every phase of a file's cost is summed, in seconds, relative to the root."""
    content = blob(tmp_path, {"src/a.test.ts": (100.0, 894.0)})
    assert test_shards.blob_seconds(content, tmp_path) == {"src/a.test.ts": 1.0}
    assert test_shards.blob_seconds(gzip.compress(content), tmp_path) == {"src/a.test.ts": 1.0}
    with pytest.raises(ValueError, match="blob"):
        test_shards.blob_seconds(b"[]", tmp_path)


def test_record_merges_prunes_and_flags_double_runs(tmp_path: Path) -> None:
    """Measured times replace recorded ones, deleted files drop out, and double runs are reported."""
    for path in ("src/a.test.ts", "src/b.test.ts", "src/new.test.ts"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("", encoding="utf-8")
    plan = document({"src/a.test.ts": 9.0, "src/b.test.ts": 9.0, "src/gone.test.ts": 9.0}, target=10.0)
    owner_a = next(index for index, files in enumerate(plan["shards"], start=1) if "src/a.test.ts" in files)
    blobs = {
        f"blob-{owner_a}-{plan['count']}.json": blob(tmp_path, {"src/a.test.ts": (0.0, 1994.0)}),
        f"blob-9-{plan['count']}.json": blob(tmp_path, {"src/new.test.ts": (0.0, 994.0), "src/a.test.ts": (0.0, 994.0)}),
        "blob-x.json": b"not json",
    }
    recording = test_shards.record_durations(plan, blobs, tmp_path)
    assert recording.durations == {"src/a.test.ts": 2.0, "src/b.test.ts": 9.0, "src/new.test.ts": 1.0}
    assert recording.unreadable == ("blob-x.json",)
    assert set(recording.duplicates) == {"src/a.test.ts"}
    assert recording.unplanned_runs == ("src/a.test.ts",)


def test_cli_plans_records_and_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """vitest-plan writes the plan, outputs and summary; a file over the target is warned about."""
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    durations = tmp_path / "cache" / "durations.json"
    durations.parent.mkdir()
    durations.write_text(json.dumps(test_shards.durations_document({"src/slow.test.ts": 50.0, "src/a.test.ts": 5.0}, "web")), encoding="utf-8")
    plan_file = tmp_path / "plan" / "plan.json"
    argv = ["vitest-plan", "--durations", str(durations), "--target", "20", "--max-shards", "8", "--fallback-count", "1", "--working-directory", "web", "--output", str(plan_file)]
    assert test_shards.main(argv) == 0
    assert "count=2" in output.read_text(encoding="utf-8").splitlines()
    assert "matrix=[1,2]" in output.read_text(encoding="utf-8").splitlines()
    assert "::warning::" in capsys.readouterr().out
    assert "src/slow.test.ts" in summary.read_text(encoding="utf-8")
    assert test_shards.read_plan(plan_file)["count"] == 2


def test_cli_scope_names_the_cache_and_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scope outputs carry the scope into the cache prefix and plan artifact name."""
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert test_shards.main(["vitest-scope", "--working-directory", "frontend"]) == 0
    scope = test_shards.durations_scope("frontend")
    lines = output.read_text(encoding="utf-8").splitlines()
    assert f"plan-artifact=vitest-plan-{scope}" in lines
    assert f"cache-prefix=vitest-durations-{scope}-" in lines


def test_new_inputs_default_to_off() -> None:
    """Target mode is off by default and the shard cap defaults to 8."""
    found = inputs()
    assert found["vitest-shard-target-seconds"]["type"] == "string"
    assert found["vitest-shard-target-seconds"]["default"] == ""
    assert found["vitest-max-shards"]["type"] == "string"
    assert found["vitest-max-shards"]["default"] == "8"
    assert found["vitest-shards"]["default"] == 1


def test_plan_job_restores_and_uploads_the_scoped_plan() -> None:
    """The plan job restores by scoped prefix, read-only, and uploads the plan it made."""
    job = jobs()["vitest-plan"]
    assert job["permissions"] == {"contents": "read"}
    assert job["if"] == "inputs.test-command != '' && inputs.vitest-shard-target-seconds != ''"
    restore = step("vitest-plan", "Restore the test durations")
    assert restore["uses"] == f"actions/cache/restore@{CACHE_PIN}"
    assert restore["with"]["restore-keys"] == "${{ steps.scope.outputs.cache-prefix }}"
    assert restore["with"]["key"] == "${{ steps.scope.outputs.cache-prefix }}${{ github.run_id }}-${{ github.run_attempt }}"
    upload = step("vitest-plan", "Upload the shard plan")["with"]
    assert upload["name"] == "${{ steps.scope.outputs.plan-artifact }}"
    assert upload["if-no-files-found"] == "error"
    assert job["outputs"]["matrix"] == "${{ steps.plan.outputs.matrix }}"


def test_shards_follow_the_plan() -> None:
    """In target mode the matrix and count come from the plan job, which every shard downloads."""
    job = jobs()["vitest-shards"]
    assert "fromJSON(needs.vitest-plan.outputs.matrix" in job["strategy"]["matrix"]["shard"]
    assert job["if"].startswith("!cancelled()")
    assert "needs.vitest-plan.result == 'success'" in job["if"]
    download = step("vitest-shards", "Download the shard plan")
    assert download["with"]["name"] == "${{ needs.vitest-plan.outputs.plan-artifact }}"
    plan = step("vitest-shards", "Plan the shard")
    assert "needs.vitest-plan.outputs.count" in plan["env"]["SHARD_COUNT"]
    assert "--plan" in plan["run"]


def test_report_records_and_saves_only_outside_pull_requests() -> None:
    """Durations are recorded from the shard blobs and saved only on push, schedule and dispatch."""
    record = step("vitest-report", "Record the test durations")
    assert "vitest-record" in record["run"]
    assert "steps.download.outcome == 'success'" in record["if"]
    save = step("vitest-report", "Save the test durations")
    assert save["uses"] == f"actions/cache/save@{CACHE_PIN}"
    assert SAVE_EVENTS in save["if"]
    assert "pull_request" not in save["if"]
    assert save["with"]["key"] == "${{ needs.vitest-plan.outputs.cache-prefix }}${{ github.run_id }}-${{ github.run_attempt }}"
    assert save["with"]["path"] == step("vitest-plan", "Restore the test durations")["with"]["path"]
    assert jobs()["vitest-report"]["permissions"] == {"contents": "read", "id-token": "write"}


def test_main_job_skips_unit_tests_in_target_mode() -> None:
    """Target mode always runs the unit tests in shard jobs."""
    for name in ("Unit tests", "Gate the unit test coverage"):
        assert "inputs.vitest-shard-target-seconds == ''" in step("typescript-ci", name)["if"]
