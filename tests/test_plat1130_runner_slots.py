"""PLAT-1130: opt-in inputs that run the same checks on fewer runners."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_pytest_shards import collect, run_cli, shards, write_test  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
NAMES = ["alpha", "beta", "gamma"]
POOL = "alpha,beta,gamma"


def load(name: str) -> dict[object, object]:
    """Load a workflow.

    Args:
        name: The file name under .github/workflows.

    Returns:
        The parsed workflow.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def step(job: dict[str, object], name: str) -> dict[str, object]:
    """Find a job's step by name.

    Args:
        job: The parsed job.
        name: The step name.

    Returns:
        The only step with that name.
    """
    steps = job["steps"]
    assert isinstance(steps, list)
    found = [item for item in steps if item.get("name") == name]
    assert len(found) == 1
    return found[0]


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """Build a project with three domains and a shared test.

    Args:
        tmp_path: pytest's temporary directory.

    Returns:
        The project directory.
    """
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npython_files = ["test_*.py", "check_*.py"]\n', encoding="utf-8"
    )
    for name in NAMES:
        for index in range(3):
            write_test(tmp_path / "tests" / "domains" / name / f"test_{name}_{index}.py", index + 1)
    write_test(tmp_path / "tests" / "domains" / "gamma" / "check_gamma.py", 2)
    write_test(tmp_path / "tests" / "common" / "test_common.py", 1)
    return tmp_path


def timings(seconds: float) -> dict[str, float]:
    """Record the same duration for every default-named domain test file.

    Args:
        seconds: The duration of each file.

    Returns:
        Seconds by file.
    """
    return {f"tests/domains/{name}/test_{name}_{index}.py": seconds for name in NAMES for index in range(3)}


@pytest.mark.parametrize(("target", "count"), [(90.0, 1), (30.0, 3), (1.0, 9)])
def test_pooled_shards_run_every_domain_test_exactly_once(project: Path, target: float, count: int) -> None:
    """However many jobs the pool gets, they collect what the per-domain jobs collect, once each."""
    durations = timings(10.0)
    domains, shared, _ = shards.plan(project, {}, NAMES, durations, target=target, pool_domains=True)
    assert [entry["domain"] for entry in domains] == [POOL] * count
    assert [entry["domain"] for entry in shared] == ["shared"]
    seen: list[str] = []
    for entry in domains:
        collected = collect(project, shards.select(project, entry["domain"], entry["shard"], entry["shards"], durations))
        assert collected
        seen.extend(collected)
    assert sorted(seen) == sorted(collect(project, ["tests/domains"]))
    assert any("check_gamma.py" in node for node in seen)


def test_pooled_jobs_have_short_names(project: Path) -> None:
    """Titles and artifact labels say domains instead of listing every pooled domain."""
    whole, _, _ = shards.plan(project, {}, NAMES, timings(10.0), target=90.0, pool_domains=True)
    split, _, _ = shards.plan(project, {}, NAMES, timings(10.0), target=45.0, pool_domains=True)
    assert [(entry["title"], entry["label"]) for entry in whole] == [("domains", "domains")]
    assert [(entry["title"], entry["label"]) for entry in split] == [
        ("domains 1/2", "domains-shard-1"),
        ("domains 2/2", "domains-shard-2"),
    ]


def test_the_pool_is_capped_by_the_total_and_not_by_the_group_maximum(project: Path) -> None:
    """max_shards limits one domain, so only max_total holds the pool back."""
    free, _, _ = shards.plan(project, {}, NAMES, timings(10.0), target=10.0, max_shards=2, pool_domains=True)
    held, shared, _ = shards.plan(
        project, {}, NAMES, timings(10.0), target=10.0, max_shards=2, max_total=5, pool_domains=True
    )
    assert len(free) == 9
    assert len(held) + len(shared) == 5


@pytest.mark.parametrize(
    ("domains", "durations", "target"),
    [(NAMES, {}, 30.0), (["alpha"], timings(10.0), 90.0), (NAMES, timings(10.0), 0.0), ([], timings(10.0), 30.0)],
)
def test_without_a_plannable_pool_the_domains_stay_separate(
    project: Path, domains: list[str], durations: dict[str, float], target: float
) -> None:
    """No durations, one domain or no target keeps the jobs a caller had before."""
    pooled = shards.plan(project, {}, domains, durations, target=target, pool_domains=True)
    assert pooled == shards.plan(project, {}, domains, durations, target=target)


def test_the_command_line_plans_and_summarises_the_pool(project: Path) -> None:
    """The flag reaches the plan, and the summary names the pool once."""
    (project / ".test_durations").write_text(
        "{" + ",".join(f'"{file}": {seconds}' for file, seconds in timings(10.0).items()) + "}", encoding="utf-8"
    )
    arguments = ["plan", "--domains", '["alpha", "beta", "gamma"]', "--target-seconds", "45", "--summary", "plan.md"]
    planned = run_cli(project, *arguments, "--pool-domains")
    assert planned.returncode == 0, planned.stderr
    assert '"title": "domains 2/2"' in planned.stdout
    assert "| domains | 9 | 9 | 90 | 2 | 45 |" in (project / "plan.md").read_text(encoding="utf-8")


def test_new_inputs_change_nothing_by_default() -> None:
    """A caller that sets none of the inputs keeps its jobs."""
    python = load("python-ci.yml")[True]["workflow_call"]["inputs"]
    assert python["pytest-pool-domains"]["default"] is False
    assert python["combine-static-checks"]["default"] is False
    assert python["run-tests"]["default"] is True
    standards = load("standards.yml")[True]["workflow_call"]["inputs"]
    assert standards["workflow-lint"]["default"] is False
    assert standards["dependency-pins"]["default"] is False


def test_a_pooled_job_always_asks_the_tool_for_its_paths() -> None:
    """One pooled job still holds several domains, so it cannot be run as a single directory."""
    job = load("python-ci.yml")["jobs"]["domain-tests"]
    assert step(job, "Download the planned durations")["if"] == "matrix.shards > 1 || contains(matrix.domain, ',')"
    assert '[ "$SHARDS" -gt 1 ] || [[ "$DOMAIN" == *,* ]]' in step(job, "Pytest for this domain")["run"]


def test_combined_checks_run_the_same_commands_and_hide_no_failure() -> None:
    """The lint job takes over both checks, and each runs even after an earlier one failed."""
    jobs = load("python-ci.yml")["jobs"]
    for job_id, name, source in (
        ("typecheck", "Type check", "typecheck-command"),
        ("security", "Security scans", "security-commands"),
    ):
        alone = step(jobs[job_id], name)
        combined = step(jobs["lint"], name)
        assert combined["run"] == alone["run"]
        assert combined["env"] == alone["env"]
        assert "continue-on-error" not in combined
        assert combined["if"] == (
            "${{ !cancelled() && inputs.combine-static-checks && steps.ready.outcome == 'success' "
            f"&& inputs.{source} != '' }}}}"
        )
        assert jobs[job_id]["if"] == f"inputs.{source} != '' && !inputs.combine-static-checks"
        assert f"inputs.{source} != ''" in jobs["lint"]["if"]


def test_a_run_without_tests_never_passes_the_gate() -> None:
    """Every test job follows run-tests, and the gate's first step fails when it is false."""
    jobs = load("python-ci.yml")["jobs"]
    assert jobs["discover"]["if"] == "inputs.run-tests"
    for job_id in ("domain-tests", "shared-tests"):
        assert jobs[job_id]["needs"] == "discover"
        assert "always()" not in jobs[job_id]["if"]
    for job_id in ("coverage-gate", "property-tests", "test-durations"):
        assert "inputs.run-tests" in jobs[job_id]["if"]
    first = jobs["all-checks-passed"]["steps"][0]
    assert first["if"] == "${{ !inputs.run-tests }}"
    result = subprocess.run(["bash", "-c", first["run"]], capture_output=True, text=True, check=False)
    assert result.returncode == 1


def test_pull_requests_do_not_start_the_durations_job() -> None:
    """A pull request never saves durations, so it does not pay for the job that merges them."""
    condition = load("python-ci.yml")["jobs"]["test-durations"]["if"]
    assert "github.event_name != 'pull_request'" in condition
    assert "!cancelled()" in condition


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
@pytest.mark.parametrize(
    ("values", "code"),
    [
        ({}, 0),
        ({"POOL_DOMAINS": "true", "SHARD_TARGET": "240"}, 0),
        ({"POOL_DOMAINS": "true"}, 1),
        ({"COMBINE_STATIC_CHECKS": "true", "REQUIRED_WHEN_CHANGED": "lint: security"}, 0),
        ({"COMBINE_STATIC_CHECKS": "true", "REQUIRED_WHEN_CHANGED": "lint: backend\n  typecheck: backend"}, 1),
        (
            {
                "COMBINE_STATIC_CHECKS": "true",
                "REQUIRED_WHEN_CHANGED": "typecheck: backend\n" + "lint: backend\n" * 7000,
            },
            1,
        ),
        ({"REQUIRED_WHEN_CHANGED": "security: backend"}, 0),
    ],
)
def test_input_combinations_are_checked(values: dict[str, str], code: int) -> None:
    """Combinations that could never pass are refused with an explanation."""
    script = step(load("python-ci.yml")["jobs"]["discover"], "Check the input combinations")["run"]
    defaults = {
        "SUMMARY_JOB": "true",
        "REQUIRED_WHEN_CHANGED": "",
        "AFFECTED_DOMAINS": "false",
        "DOMAINS_FILTER": "",
        "TEST_GROUPS": "domains",
        "PYTEST_SHARDS": "",
        "SHARD_TARGET": "",
        "RUN_SHARED": "true",
        "PATH": os.environ["PATH"],
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env={**defaults, **values},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == code, result.stdout + result.stderr


def test_standards_runs_the_opted_in_checks_as_blocking_steps() -> None:
    """Both checks come from the same tooling checkout, run after a failure, and can fail the job."""
    job = load("standards.yml")["jobs"]["standards"]
    assert job["name"] == "Standards"
    assert step(job, "Check out the standards action")["id"] == "standards-tooling"
    for name, switch, action in (
        ("Lint workflows", "workflow-lint", "workflow-lint"),
        ("Check dependency pins", "dependency-pins", "dependency-pins"),
    ):
        check = step(job, name)
        assert check["uses"] == f"./.standards-tooling/actions/{action}"
        assert check["if"] == (
            f"${{{{ !cancelled() && inputs.{switch} && steps.standards-tooling.outcome == 'success' }}}}"
        )
        assert "continue-on-error" not in check
        inputs = yaml.safe_load((ROOT / "actions" / action / "action.yml").read_text(encoding="utf-8"))["inputs"]
        assert set(check["with"]) <= set(inputs)
