"""PLAT-875: python-ci.yml sizes pytest shards from recorded durations kept in the Actions cache."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "python-ci.yml"
TOOL = ROOT / "tools" / "pytest-shards" / "pytest_shards.py"
PLANNED = "${{ runner.temp }}/pytest-shard-durations"
TRUSTED_EVENTS = ("push", "schedule", "workflow_dispatch")


def load_tool() -> ModuleType:
    """Import the shard tool from its file.

    Returns:
        The pytest_shards module.
    """
    spec = importlib.util.spec_from_file_location("pytest_shards_plat875", TOOL)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["pytest_shards_plat875"] = module
    spec.loader.exec_module(module)
    return module


shards = load_tool()


def write_test(path: Path, count: int = 1) -> None:
    """Write a test module with a number of trivial tests.

    Args:
        path: The module to write.
        count: How many tests it holds.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"def test_{index}():\n    assert True\n\n\n" for index in range(count))
    path.write_text(body, encoding="utf-8")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """Build a project with a large domain, a small domain and shared tests.

    Args:
        tmp_path: pytest's temporary directory.

    Returns:
        The project directory.
    """
    (tmp_path / "pyproject.toml").write_text('[tool.webbpulse.ci]\ntest-root = "tests"\n', encoding="utf-8")
    for index in range(12):
        write_test(tmp_path / "tests" / "domains" / "big" / f"test_b{index}.py", 2)
    write_test(tmp_path / "tests" / "domains" / "small" / "test_s.py")
    for index in range(4):
        write_test(tmp_path / "tests" / "common" / f"test_c{index}.py")
    return tmp_path


def big_durations(seconds: float = 100.0) -> dict[str, float]:
    """Record every file of the big domain at the same duration.

    Args:
        seconds: Each file's recorded seconds.

    Returns:
        Seconds by file.
    """
    return {f"tests/domains/big/test_b{index}.py": seconds for index in range(12)}


def counts_of(entries: list[shards.ShardEntry]) -> dict[str, int]:
    """Read each group's shard count from matrix entries.

    Args:
        entries: Planned matrix entries.

    Returns:
        Shards by group.
    """
    return {entry["domain"]: entry["shards"] for entry in entries}


def collect(project: Path, arguments: list[str]) -> list[str]:
    """Collect test ids with real pytest.

    Args:
        project: The directory pytest runs in.
        arguments: Path arguments, as a shard would pass them.

    Returns:
        The collected node ids.
    """
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *arguments],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [line for line in result.stdout.splitlines() if "::" in line]


def test_target_sizes_a_recorded_group_and_leaves_small_groups_whole(project: Path) -> None:
    """1200 recorded seconds on 2 workers at a 180 s target needs 4 shards; tiny groups keep 1."""
    durations = {**big_durations(), "tests/domains/small/test_s.py": 3.0, "tests/common/test_c0.py": 2.0}
    domains, shared, _ = shards.plan(project, {}, ["big", "small"], durations, workers=2, target=180)
    assert counts_of(domains) == {"big": 4, "small": 1}
    assert counts_of(shared) == {"shared": 1}
    assert [entry["title"] for entry in domains][:2] == ["big 1/4", "big 2/4"]


def test_without_recorded_durations_the_hand_counts_still_apply(project: Path) -> None:
    """No timing data falls back to pytest-shards, or one job, exactly as before."""
    domains, shared, _ = shards.plan(project, {"big": 3}, ["big", "small"], {}, workers=2, target=180)
    assert counts_of(domains) == {"big": 3, "small": 1}
    assert counts_of(shared) == {"shared": 1}


def test_recorded_durations_override_the_hand_count(project: Path) -> None:
    """With a target, a recorded group ignores its hand count, so no product has to keep one."""
    domains, _, _ = shards.plan(project, {"big": 2}, ["big"], big_durations(10.0), workers=1, target=180)
    assert counts_of(domains) == {"big": 1}


def test_max_shards_and_file_count_cap_a_group(project: Path) -> None:
    """A huge group stops at pytest-max-shards, and never exceeds its file count."""
    domains, _, _ = shards.plan(project, {}, ["big"], big_durations(1000.0), target=10, max_shards=5)
    assert counts_of(domains) == {"big": 5}
    domains, _, _ = shards.plan(project, {}, ["big"], big_durations(1000.0), target=10, max_shards=32)
    assert counts_of(domains) == {"big": 12}


def test_total_budget_takes_shards_from_the_group_that_stays_fastest(project: Path) -> None:
    """Over the total budget, the lighter group loses shards first and no group drops below 1."""
    durations = {**big_durations(), **{f"tests/common/test_c{index}.py": 100.0 for index in range(4)}}
    domains, shared, _ = shards.plan(project, {}, ["big", "small"], durations, workers=1, target=100, max_total=10)
    planned = {**counts_of(domains), **counts_of(shared)}
    assert sum(planned.values()) == 10
    assert planned == {"big": 6, "small": 1, "shared": 3}
    assert shards.fit_total({"a": 10.0}, {"a": 1, "b": 1}, 1) == {"a": 1, "b": 1}


def test_skipped_shared_group_does_not_spend_the_budget(project: Path) -> None:
    """run-shared false leaves the budget to the domains."""
    durations = {**big_durations(), **{f"tests/common/test_c{index}.py": 100.0 for index in range(4)}}
    domains, _, _ = shards.plan(project, {}, ["big"], durations, workers=1, target=100, max_total=8, run_shared=False)
    assert counts_of(domains) == {"big": 8}


def test_a_file_over_the_target_is_reported(project: Path) -> None:
    """A file slower than the target sets its shard's floor, so discovery names it."""
    durations = {**big_durations(10.0), "tests/domains/big/test_b3.py": 400.0}
    _, _, warnings = shards.plan(project, {}, ["big"], durations, workers=4, target=180)
    assert any(
        "tests/domains/big/test_b3.py takes 400s" in warning and "180s target" in warning for warning in warnings
    )


def test_an_unrecorded_test_file_always_runs_exactly_once(project: Path) -> None:
    """A file added after the durations were recorded, and one the walk cannot see, both still run."""
    write_test(project / "tests" / "domains" / "big" / "test_new.py", 3)
    write_test(project / "tests" / "domains" / "big" / "check_custom.py", 1)
    (project / "pyproject.toml").write_text(
        '[tool.webbpulse.ci]\ntest-root = "tests"\n\n[tool.pytest.ini_options]\n'
        'python_files = ["test_*.py", "check_*.py"]\n',
        encoding="utf-8",
    )
    durations = big_durations()
    domains, _, _ = shards.plan(project, {}, ["big"], durations, workers=1, target=300)
    count = counts_of(domains)["big"]
    assert count > 1
    seen: list[str] = []
    for shard in range(1, count + 1):
        seen.extend(collect(project, shards.select(project, "big", shard, count, durations)))
    assert len(seen) == len(set(seen))
    assert sorted(seen) == sorted(collect(project, ["tests/domains/big"]))
    assert sum("test_new.py" in node for node in seen) == 3
    assert any("check_custom.py" in node for node in seen)


@pytest.mark.parametrize(
    ("target", "max_shards", "max_total"), [(-1.0, 8, 0), (180.0, 0, 0), (180.0, 33, 0), (180.0, 8, -1)]
)
def test_out_of_range_limits_are_refused(target: float, max_shards: int, max_total: int) -> None:
    """A negative target, a group cap outside 1..32 or a negative budget stops discovery."""
    with pytest.raises(shards.ShardError):
        shards.check_limits(target, max_shards, max_total)


def test_resolve_prefers_the_cache_and_skips_unusable_files(tmp_path: Path) -> None:
    """The cached file wins; an invalid or empty one falls through to the committed file."""
    cached, committed = tmp_path / "cached.json", tmp_path / "committed.json"
    committed.write_text(json.dumps({"tests/test_a.py": 2.0}), encoding="utf-8")
    assert shards.resolve([cached, committed])[:2] == ({"tests/test_a.py": 2.0}, committed)
    cached.write_text("{broken", encoding="utf-8")
    _, origin, warnings = shards.resolve([cached, committed])
    assert origin == committed
    assert warnings
    cached.write_text("{}", encoding="utf-8")
    assert shards.resolve([cached, committed])[1] == committed
    cached.write_text(json.dumps({"tests/test_b.py": 5}), encoding="utf-8")
    assert shards.resolve([cached, committed])[:2] == ({"tests/test_b.py": 5.0}, cached)
    assert shards.resolve([tmp_path / "missing.json"]) == ({}, None, [])


def test_cli_resolves_plans_and_summarises(project: Path) -> None:
    """The resolve command writes the planned file; plan sizes from it and appends a summary table."""
    cached = project / "cached.json"
    cached.write_text(json.dumps(big_durations()), encoding="utf-8")
    planned = project / "planned" / "durations.json"
    resolved = subprocess.run(
        [sys.executable, str(TOOL), "resolve", "--output", str(planned), str(cached), ".test_durations"],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )
    assert resolved.returncode == 0, resolved.stderr
    assert f"source={cached.as_posix()}" in resolved.stdout
    summary = project / "summary.md"
    result = subprocess.run(
        [
            sys.executable,
            str(TOOL),
            "--durations",
            str(planned),
            "plan",
            "--domains",
            '["big", "small"]',
            "--workers",
            "2",
            "--target-seconds",
            "180",
            "--summary",
            str(summary),
            "--source",
            "the cache",
        ],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    outputs = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert counts_of(json.loads(outputs["domain-shards"])) == {"big": 4, "small": 1}
    text = summary.read_text(encoding="utf-8")
    assert "Durations: the cache." in text
    assert "| big | 12 | 12 | 1200 | 4 | 150 |" in text


def workflow() -> dict[str, object]:
    """Load python-ci.yml.

    Returns:
        The parsed workflow.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def step(job: dict[str, object], name: str) -> dict[str, object]:
    """Find a job's step by name.

    Args:
        job: The parsed job.
        name: The step name.

    Returns:
        The step.
    """
    steps = job["steps"]
    assert isinstance(steps, list)
    return next(item for item in steps if item.get("name") == name)


def test_sizing_inputs_are_opt_in() -> None:
    """A caller that sets no target keeps its hand counts."""
    inputs = workflow()[True]["workflow_call"]["inputs"]
    assert inputs["pytest-shard-target-seconds"]["default"] == ""
    assert inputs["pytest-max-shards"]["default"] == "8"
    assert inputs["pytest-max-total-shards"]["default"] == "24"


def test_only_trusted_events_save_durations() -> None:
    """Pull request runs, fork or not, never write the durations later runs plan from."""
    job = workflow()["jobs"]["test-durations"]
    save = step(job, "Save the durations for later runs")
    condition = str(save["if"])
    for event in TRUSTED_EVENTS:
        assert f"github.event_name == '{event}'" in condition
    assert "pull_request" not in condition
    assert str(save["uses"]).startswith("actions/cache/save@")
    assert save["with"]["key"] == (
        "pytest-durations-${{ needs.discover.outputs.scope }}-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    assert job["permissions"] == {"contents": "read"}


def test_discover_restores_and_shares_the_durations_it_plans_from() -> None:
    """Discover restores the newest cache entry and hands the exact file it used to every shard."""
    jobs = workflow()["jobs"]
    discover = jobs["discover"]
    restore = step(discover, "Restore the recorded durations")
    assert str(restore["uses"]).startswith("actions/cache/restore@")
    assert restore["with"]["restore-keys"].strip() == "pytest-durations-${{ steps.scope.outputs.scope }}-"
    save = step(jobs["test-durations"], "Save the durations for later runs")
    assert restore["with"]["path"] == save["with"]["path"]
    share = step(discover, "Share the planned durations with the shards")
    assert share["with"]["name"] == "pytest-shard-durations-${{ steps.scope.outputs.scope }}"
    needed = {
        "domain-tests": "matrix.shards > 1 || contains(matrix.domain, ',')",
        "shared-tests": "matrix.shards > 1",
    }
    for job_id, condition in needed.items():
        download = step(jobs[job_id], "Download the planned durations")
        assert download["if"] == condition
        name = "pytest-shard-durations-${{ needs.discover.outputs.scope }}"
        assert download["with"] == {"name": name, "path": PLANNED}
        runs = [str(item.get("run", "")) for item in jobs[job_id]["steps"]]
        run = next(text for text in runs if "pytest_shards.py" in text and " select " in text)
        assert '--durations "$RUNNER_TEMP/pytest-shard-durations/durations.json" select' in run


def test_artifact_names_are_scoped_per_call() -> None:
    """Two python-ci calls in one caller run, such as backend and cli, never share an artifact name."""
    jobs = workflow()["jobs"]
    for job_id in ("domain-tests", "shared-tests"):
        upload = step(jobs[job_id], "Upload the test durations")
        assert upload["with"]["name"] == "durations-${{ needs.discover.outputs.scope }}--${{ matrix.label }}"
    recorded = step(jobs["test-durations"], "Download the recorded durations")
    assert recorded["with"]["pattern"] == "durations-${{ needs.discover.outputs.scope }}--*"


@pytest.mark.parametrize(
    ("directory", "scope"), [("backend", "backend"), ("services/api", "services-api"), ("./a b/", "a-b"), (".", "root")]
)
def test_scope_is_a_safe_name(directory: str, scope: str) -> None:
    """The scope step turns working-directory into a cache and artifact safe name."""
    run = str(step(workflow()["jobs"]["discover"], "Name this call's durations")["run"])
    output = Path(__file__).parent / f".scope-{scope}"
    try:
        result = subprocess.run(
            ["bash", "-c", run],
            env={"WORKING_DIRECTORY": directory, "GITHUB_OUTPUT": str(output), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert output.read_text(encoding="utf-8").strip() == f"scope={scope}"
    finally:
        output.unlink(missing_ok=True)


@pytest.mark.parametrize("text", ['{"tests/test_a.py": NaN}', '{"tests/test_a.py": Infinity}', '{"tests/test_a.py": -1}'])
def test_non_finite_or_negative_durations_are_refused(tmp_path: Path, text: str) -> None:
    """A poisoned durations file is rejected, and resolve falls through to the next candidate."""
    poisoned, committed = tmp_path / "poisoned.json", tmp_path / "committed.json"
    poisoned.write_text(text, encoding="utf-8")
    committed.write_text(json.dumps({"tests/test_a.py": 2.0}), encoding="utf-8")
    with pytest.raises(shards.ShardError, match="finite non-negative"):
        shards.load_durations(poisoned)
    assert shards.resolve([poisoned, committed])[1] == committed
