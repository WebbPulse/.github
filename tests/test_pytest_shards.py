"""PLAT-706: python-ci.yml splits slow pytest groups into duration-balanced shards."""

from __future__ import annotations

import importlib.util
import json
import shlex
import shutil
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

PYPROJECT = """
[tool.webbpulse.ci]
test-root = "tests"
domains-root = "tests/domains"

[tool.pytest.ini_options]
python_files = ["test_*.py", "*_test.py", "check_*.py"]
"""


def load_tool() -> ModuleType:
    """Import the shard tool from its file.

    Returns:
        The pytest_shards module.
    """
    spec = importlib.util.spec_from_file_location("pytest_shards", TOOL)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["pytest_shards"] = module
    spec.loader.exec_module(module)
    return module


shards = load_tool()


def write_test(path: Path, count: int) -> None:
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
    """Build a project with domain tests, shared tests and files the walk must not list.

    Args:
        tmp_path: pytest's temporary directory.

    Returns:
        The project directory.
    """
    (tmp_path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    for index in range(7):
        write_test(tmp_path / "tests" / "domains" / "alpha" / f"test_a{index}.py", index + 1)
    write_test(tmp_path / "tests" / "domains" / "alpha" / "nested" / "deep_test.py", 2)
    write_test(tmp_path / "tests" / "domains" / "beta" / "test_b.py", 1)
    for index in range(5):
        write_test(tmp_path / "tests" / "common" / f"test_s{index}.py", 2)
    write_test(tmp_path / "tests" / "common" / "check_extra.py", 3)
    write_test(tmp_path / "tests" / ".cache" / "test_hidden.py", 1)
    write_test(tmp_path / "tests" / "venv" / "test_venv.py", 1)
    return tmp_path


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


def run_cli(project: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the tool's command line in a project.

    Args:
        project: The project directory.
        *arguments: The command line after the program name.

    Returns:
        The finished process.
    """
    return subprocess.run(
        [sys.executable, str(TOOL), *arguments], cwd=project, capture_output=True, text=True, check=False
    )


def test_assign_balances_by_duration_and_is_deterministic() -> None:
    """Longest first into the lightest shard keeps the heaviest shard near the ideal."""
    files = tuple(f"tests/test_{index}.py" for index in range(8))
    durations = {file: float(seconds) for file, seconds in zip(files, [80, 70, 30, 30, 20, 20, 10, 10], strict=True)}
    first = shards.assign(files, durations, 3)
    assert first == shards.assign(tuple(reversed(files)), durations, 3)
    loads = [sum(durations[file] for file in bucket) for bucket in first]
    assert sorted(file for bucket in first for file in bucket) == sorted(files)
    assert max(loads) <= 95


def test_unrecorded_files_weigh_the_mean_of_recorded_ones() -> None:
    """A new file is not treated as free, or every new file would pile onto one shard."""
    files = ("a.py", "b.py", "new.py")
    assert shards.weights(files, {"a.py": 10.0, "b.py": 30.0})["new.py"] == 20.0
    assert shards.weights(files, {})["new.py"] == shards.DEFAULT_SECONDS


def test_durations_accept_per_file_and_pytest_split_formats(tmp_path: Path) -> None:
    """A pytest-split file adds its per-test seconds up per file."""
    path = tmp_path / "durations.json"
    path.write_text(
        json.dumps({"tests/test_a.py::test_x": 1.5, "tests/test_a.py::test_y[1]": 2.5, "tests/test_b.py": 4})
    )
    assert shards.load_durations(path) == {"tests/test_a.py": 4.0, "tests/test_b.py": 4.0}
    assert shards.load_durations(tmp_path / "missing.json") == {}
    path.write_text(json.dumps({"tests/test_a.py": -1}))
    with pytest.raises(shards.ShardError):
        shards.load_durations(path)


@pytest.mark.parametrize("text", ["[1]", "{bad", '{"alpha": 0}', '{"alpha": 33}', '{"alpha": true}', '{"alpha": 1.5}'])
def test_invalid_shard_counts_are_refused(text: str) -> None:
    """A count that is not a whole number from 1 to 32 stops discover."""
    with pytest.raises(shards.ShardError):
        shards.parse_counts(text)


def test_without_shards_every_group_keeps_its_plain_name(project: Path) -> None:
    """A caller that does not opt in gets one entry per group named exactly as before."""
    domains, shared, warnings = shards.plan(project, {}, ["alpha", "beta"], {})
    assert domains == [
        {"domain": "alpha", "shard": 1, "shards": 1, "label": "alpha", "title": "alpha"},
        {"domain": "beta", "shard": 1, "shards": 1, "label": "beta", "title": "beta"},
    ]
    assert shared == [{"domain": "shared", "shard": 1, "shards": 1, "label": "shared", "title": "shared"}]
    assert warnings == []


def test_plan_shards_listed_groups_and_caps_and_warns(project: Path) -> None:
    """Counts above the file count are capped; unknown groups and floor-setting files warn."""
    durations = {f"tests/domains/alpha/test_a{index}.py": 1.0 for index in range(6)}
    durations["tests/domains/alpha/test_a6.py"] = 500.0
    domains, shared, warnings = shards.plan(
        project, {"alpha": 3, "beta": 4, "gamma": 2, "shared": 2}, ["alpha", "beta"], durations, workers=2
    )
    assert [entry["title"] for entry in domains] == ["alpha 1/3", "alpha 2/3", "alpha 3/3", "beta"]
    assert [entry["label"] for entry in shared] == ["shared-shard-1", "shared-shard-2"]
    assert any("gamma" in warning for warning in warnings)
    assert any("beta has 1 test file(s)" in warning for warning in warnings)
    assert any("tests/domains/alpha/test_a6.py takes 500s" in warning for warning in warnings)


@pytest.mark.parametrize(("group", "count"), [("alpha", 3), ("alpha", 9), ("shared", 2), ("shared", 6)])
def test_shards_collect_every_test_exactly_once(project: Path, group: str, count: int) -> None:
    """The shards of a group together collect what the unsharded job collects, with no overlap.

    A count above the group's file count is capped by the plan, as discover caps it.

    check_extra.py matches only the project's own python_files, so the walk never lists it:
    shard 1 still collects it because it runs the group root.
    """
    durations = {"tests/domains/alpha/test_a6.py": 9.0, "tests/common/test_s0.py": 5.0}
    domains, shared, _ = shards.plan(project, {group: count}, ["alpha"], durations)
    count = (domains if group == "alpha" else shared)[0]["shards"]
    unsharded = ["tests/domains/alpha"] if group == "alpha" else ["tests", "--ignore=tests/domains"]
    expected = collect(project, unsharded)
    seen: list[str] = []
    for shard in range(1, count + 1):
        arguments = shards.select(project, group, shard, count, durations)
        collected = collect(project, arguments)
        assert collected, f"shard {shard} collected nothing"
        seen.extend(collected)
    assert sorted(seen) == sorted(expected)
    assert len(seen) == len(set(seen))
    if group == "shared":
        assert any("check_extra.py" in node for node in seen)
        assert not any("/domains/" in node for node in seen)


def test_select_refuses_an_out_of_range_shard(project: Path) -> None:
    """Shard 0 or a shard past the count is a configuration error, not an empty run."""
    with pytest.raises(shards.ShardError):
        shards.select(project, "alpha", 0, 2, {})
    with pytest.raises(shards.ShardError):
        shards.select(project, "alpha", 3, 2, {})


def test_cli_plan_and_select_agree_through_shell_quoting(project: Path) -> None:
    """The plan prints GITHUB_OUTPUT lines and select prints arguments eval can split."""
    planned = run_cli(project, "plan", "--shards", '{"alpha": 2}', "--domains", '["alpha", "beta"]')
    assert planned.returncode == 0, planned.stderr
    outputs = dict(line.split("=", 1) for line in planned.stdout.splitlines())
    assert [entry["title"] for entry in json.loads(outputs["domain-shards"])] == ["alpha 1/2", "alpha 2/2", "beta"]
    assert json.loads(outputs["shared-shards"])[0]["title"] == "shared"
    selected = run_cli(project, "select", "--group", "alpha", "--shard", "2", "--shards", "2")
    assert selected.returncode == 0, selected.stderr
    assert all(Path(project, path).is_file() for path in shlex.split(selected.stdout))
    refused = run_cli(project, "plan", "--shards", '{"alpha": 0}')
    assert refused.returncode == 1
    assert "::error::" in refused.stderr


def test_record_and_merge_refresh_the_durations_file(project: Path) -> None:
    """JUnit reports become per-file seconds; a merge overlays them and drops deleted files."""
    report = project / "pytest-alpha.xml"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={report}", "tests/domains/alpha"],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout
    assert run_cli(project, "record", "--output", "durations-alpha.json", "pytest-alpha.xml").returncode == 0
    recorded = json.loads((project / "durations-alpha.json").read_text(encoding="utf-8"))
    assert set(recorded) == {f"tests/domains/alpha/test_a{index}.py" for index in range(7)} | {
        "tests/domains/alpha/nested/deep_test.py"
    }
    (project / ".test_durations").write_text(
        json.dumps(
            {"tests/common/test_s0.py": 7.0, "tests/gone/test_old.py": 3.0, "tests/domains/alpha/test_a0.py": 99}
        )
    )
    merged_path = project / "merged.json"
    assert run_cli(project, "merge", "--output", str(merged_path), "durations-alpha.json").returncode == 0
    merged = json.loads(merged_path.read_text(encoding="utf-8"))
    assert merged["tests/common/test_s0.py"] == 7.0
    assert merged["tests/domains/alpha/test_a0.py"] == recorded["tests/domains/alpha/test_a0.py"]
    assert "tests/gone/test_old.py" not in merged


def workflow() -> dict[str, object]:
    """Load python-ci.yml.

    Returns:
        The parsed workflow.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_inputs_are_opt_in() -> None:
    """Both inputs default so a v3 caller that sets neither behaves as before."""
    inputs = workflow()[True]["workflow_call"]["inputs"]
    assert inputs["pytest-shards"] == {
        "description": inputs["pytest-shards"]["description"],
        "type": "string",
        "required": False,
        "default": "",
    }
    assert inputs["pytest-durations-file"]["default"] == ".test_durations"


def test_test_jobs_take_their_matrix_from_discover() -> None:
    """Both pytest jobs fan out over discover's shard entries and name themselves by title."""
    jobs = workflow()["jobs"]
    outputs = jobs["discover"]["outputs"]
    for job_id, output in (("domain-tests", "domain-shards"), ("shared-tests", "shared-shards")):
        job = jobs[job_id]
        assert job["name"] == "Tests (${{ matrix.title }})"
        assert job["strategy"]["fail-fast"] is False
        assert job["strategy"]["matrix"]["include"] == f"${{{{ fromJson(needs.discover.outputs.{output}) }}}}"
        assert outputs[output] == f"${{{{ steps.shards.outputs.{output} || steps.domains.outputs.{output} }}}}"
    plan_step = next(step for step in jobs["discover"]["steps"] if step.get("id") == "shards")
    assert plan_step["if"] == "(inputs.pytest-shards != '' || inputs.pytest-shard-target-seconds != '')"


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")
def test_default_discover_entries_match_the_tool() -> None:
    """Without pytest-shards, discover's jq builds the same entries the tool would."""
    script = next(step for step in workflow()["jobs"]["discover"]["steps"] if step.get("id") == "domains")["run"]
    line = next(line for line in script.splitlines() if "domain-shards=" in line and "jq -c" in line)
    expression = line.split("jq -c '", 1)[1].split("'", 1)[0]
    result = subprocess.run(
        [str(shutil.which("jq")), "-c", expression],
        input='["alpha","beta"]',
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == [*shards.entries_for("alpha", 1), *shards.entries_for("beta", 1)]
    shared_lines = {
        entry[0]["label"]: entry
        for entry in (
            json.loads(line.split("shared-shards=", 1)[1].rstrip("'"))
            for line in script.splitlines()
            if "shared-shards=" in line
        )
    }
    assert shared_lines == {"shared": shards.entries_for("shared", 1), "all": shards.entries_for("all", 1)}


def test_durations_job_does_not_gate_the_run() -> None:
    """The durations merge runs only for opted-in callers and is not one of the gate's needs."""
    jobs = workflow()["jobs"]
    job = jobs["test-durations"]
    assert job["needs"] == ["discover", "domain-tests", "shared-tests"]
    assert "inputs.pytest-shards != ''" in job["if"]
    assert "inputs.pytest-shard-target-seconds != ''" in job["if"]
    assert job["permissions"] == {"contents": "read"}
    assert "test-durations" not in jobs["all-checks-passed"]["needs"]
    assert jobs["all-checks-passed"]["needs"] == [
        "discover",
        "lint",
        "typecheck",
        "security",
        "domain-tests",
        "shared-tests",
        "coverage-gate",
        "property-tests",
    ]
