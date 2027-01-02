"""Invariants every shared workflow in .github/workflows must hold."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
FLOCI_DIGEST = "sha256:e97cd0c1dc2aa14e7697fb5ef5018404c4d6345169dbd276315f0bed2c7b0520"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pnpm-caller"


SETUP_ACTIONS = ("python-ci-setup", "typescript-ci-setup")


def local_composite_steps(uses: object) -> list[dict[str, object]] | None:
    """Return the steps of a shared CI setup action a workflow checks out and runs.

    python-ci.yml and typescript-ci.yml check WebbPulse/.github out under a dot
    directory and run ``./.<dir>/actions/<name>``; that action is ``actions/<name>``
    of this tree. Only the setup actions in SETUP_ACTIONS are expanded.

    Args:
        uses: A step's ``uses`` value.

    Returns:
        The composite's step mappings in order, or None when ``uses`` is not one.
    """
    if not isinstance(uses, str) or not uses.startswith("./."):
        return None
    parts = uses.split("/")
    if len(parts) != 4 or parts[2] != "actions" or parts[3] not in SETUP_ACTIONS:
        return None
    path = ROOT / "actions" / parts[3] / "action.yml"
    runs = yaml.safe_load(path.read_text(encoding="utf-8"))["runs"]
    return [step for step in runs["steps"] if isinstance(step, dict)]


def load_steps(job: dict[str, object]) -> list[dict[str, object]]:
    """Return a job's steps, or an empty list for a reusable-workflow call.

    A step that runs one of the shared CI setup actions from a tooling checkout is
    replaced by the composite's own steps, so an invariant about a step
    still holds when the step moved into a shared setup action.

    Args:
        job: One job mapping from a parsed workflow.

    Returns:
        The job's step mappings in order.
    """
    steps = job.get("steps")
    if not isinstance(steps, list):
        return []
    found: list[dict[str, object]] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        inner = local_composite_steps(step.get("uses"))
        found.extend([step] if inner is None else inner)
    return found


def may_cache_pnpm(step: dict[str, object]) -> bool:
    """Say whether a step is setup-node with a cache that is or may resolve to pnpm.

    Args:
        step: One step mapping.

    Returns:
        True for setup-node whose cache input is pnpm or an expression.
    """
    uses = step.get("uses")
    if not isinstance(uses, str) or not uses.startswith("actions/setup-node@"):
        return False
    inputs = step.get("with")
    if not isinstance(inputs, dict):
        return False
    cache = inputs.get("cache")
    return isinstance(cache, str) and (cache == "pnpm" or "${{" in cache)


def provides_pnpm(step: dict[str, object]) -> bool:
    """Say whether a step puts pnpm on PATH.

    Args:
        step: One step mapping.

    Returns:
        True when the step runs corepack enable or uses pnpm/action-setup.
    """
    run = step.get("run")
    uses = step.get("uses")
    return (isinstance(run, str) and "corepack enable" in run) or (
        isinstance(uses, str) and uses.startswith("pnpm/action-setup@")
    )


def pnpm_cache_ordering_problems(workflow: dict[str, object]) -> list[str]:
    """List jobs whose setup-node may cache pnpm before anything installs pnpm.

    Args:
        workflow: A parsed workflow document.

    Returns:
        One "job: step" entry per offending setup-node step.
    """
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return []
    problems: list[str] = []
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            continue
        has_pnpm = False
        for step in load_steps(job):
            if may_cache_pnpm(step) and not has_pnpm:
                problems.append(f"{job_id}: {step.get('name', step.get('uses'))}")
            has_pnpm = has_pnpm or provides_pnpm(step)
    return problems


def parse(text: str) -> dict[str, object]:
    """Parse workflow YAML into a mapping.

    Args:
        text: The workflow source.

    Returns:
        The parsed document.
    """
    document = yaml.safe_load(text)
    assert isinstance(document, dict)
    return document


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name)
def test_pnpm_is_installed_before_setup_node_caches_it(path: Path) -> None:
    """Every setup-node that may cache pnpm runs after a step that installs pnpm."""
    assert pnpm_cache_ordering_problems(parse(path.read_text(encoding="utf-8"))) == []


def test_ordering_check_flags_setup_node_before_corepack() -> None:
    """The check reports the PLAT-301 regression: corepack enabled only at install."""
    workflow = parse(
        """\
jobs:
  build:
    steps:
      - name: Set up Node.js
        uses: actions/setup-node@abc
        with:
          cache: ${{ inputs.package-manager }}
      - name: Install
        run: corepack enable && pnpm install --frozen-lockfile
"""
    )
    assert pnpm_cache_ordering_problems(workflow) == ["build: Set up Node.js"]


def test_ordering_check_ignores_npm_cache() -> None:
    """A literal npm cache needs no pnpm on PATH."""
    workflow = parse(
        """\
jobs:
  build:
    steps:
      - uses: actions/setup-node@abc
        with:
          cache: npm
"""
    )
    assert pnpm_cache_ordering_problems(workflow) == []


def test_ci_runs_typescript_ci_with_a_pnpm_caller() -> None:
    """Run typescript-ci.yml in this repository's CI as a pnpm caller on the fixture."""
    jobs = parse((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    assert isinstance(jobs, dict)
    callers = [
        job.get("with")
        for job in jobs.values()
        if isinstance(job, dict)
        and job.get("uses") == "./.github/workflows/typescript-ci.yml"
    ]
    assert any(
        isinstance(inputs, dict)
        and inputs.get("package-manager") == "pnpm"
        and inputs.get("working-directory") == "tests/fixtures/pnpm-caller"
        for inputs in callers
    )
    assert (FIXTURE / "pnpm-lock.yaml").is_file()


def test_typescript_ci_audits_pnpm_callers_with_pnpm() -> None:
    """The audit step runs pnpm audit when package-manager is pnpm."""
    workflow = parse((WORKFLOWS / "typescript-ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["typescript-ci"]
    assert isinstance(job, dict)
    audit = next(
        step
        for step in load_steps(job)
        if step.get("name") == "Audit dependencies for vulnerabilities"
    )
    run = audit["run"]
    assert isinstance(run, str)
    assert "pnpm audit --audit-level" in run


def typescript_ci_steps() -> list[dict[str, object]]:
    """Return the steps of typescript-ci.yml's main job.

    Returns:
        The job's step mappings in order.
    """
    workflow = parse((WORKFLOWS / "typescript-ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["typescript-ci"]
    assert isinstance(job, dict)
    return load_steps(job)


def test_typescript_ci_installs_madge_from_a_hashed_lockfile() -> None:
    """The madge dependency tree comes from the tools/madge lockfile, not npx."""
    runs = [str(step.get("run", "")) for step in typescript_ci_steps()]
    assert not any("npx" in run and "madge" in run for run in runs)
    assert any('npm ci --prefix "$RUNNER_TEMP/madge"' in run for run in runs)
    lock = json.loads(
        (ROOT / "tools" / "madge" / "package-lock.json").read_text(encoding="utf-8")
    )
    packages = lock["packages"]
    assert packages["node_modules/madge"]["version"] == "8.0.0"
    assert all(
        entry.get("integrity", "").startswith("sha512-")
        for name, entry in packages.items()
        if name
    )


def test_ci_runs_the_circular_imports_check_on_the_fixture() -> None:
    """CI exercises the madge install on the pnpm caller fixture."""
    jobs = parse((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["typescript-ci-pnpm"]
    assert isinstance(job, dict)
    inputs = job["with"]
    assert isinstance(inputs, dict)
    assert inputs["circular-imports-path"] == "src/"
    assert any((FIXTURE / "src").glob("*.ts"))


def start_floci_script() -> str:
    """Return the Python program e2e-local.yml's Start floci step runs.

    Returns:
        The heredoc body, dedented.
    """
    workflow = parse((WORKFLOWS / "e2e-local.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        for step in load_steps(job):
            if step.get("name") == "Start floci":
                run = str(step["run"])
                body = run.split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]
                return textwrap.dedent(body)
    message = "e2e-local.yml has no Start floci step"
    raise AssertionError(message)


@pytest.mark.parametrize(
    ("image", "status", "annotation"),
    [
        (f"floci/floci:2.2.0@{FLOCI_DIGEST}", 0, None),
        (f"floci/floci@{FLOCI_DIGEST}", 0, None),
        ("floci/floci:2.2.0", 1, "::error::"),
        ("floci/floci:2.2.0@sha256:abc", 1, "::error::"),
        ("floci/floci:latest", 1, "::error::"),
        (f"floci/floci:latest@{FLOCI_DIGEST}", 1, "::error::"),
        (f"floci/floci:nightly-2026@{FLOCI_DIGEST}", 1, "::error::"),
        (f"localhost:5000/floci/floci:2.2.0@{FLOCI_DIGEST}", 0, None),
        ("floci/floci", 1, "::error::"),
    ],
)
def test_floci_image_must_pin_a_digest(
    tmp_path: Path, image: str, status: int, annotation: str | None
) -> None:
    """Digest-pinned exact tags run quietly; tag-only, moving and bare images fail."""
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    docker.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "FLOCI_IMAGE": image,
        "FLOCI_PORT": "4566",
        "FLOCI_SERVICES_JSON": "{}",
    }
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", start_floci_script()],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == status
    if annotation is None:
        assert "::" not in result.stdout
    else:
        assert annotation in result.stdout


def e2e_local_workflow() -> dict[str, object]:
    """Return e2e-local.yml parsed.

    Returns:
        The parsed workflow.
    """
    return parse((WORKFLOWS / "e2e-local.yml").read_text(encoding="utf-8"))


def test_e2e_local_read_only_input_defaults_off() -> None:
    """Callers that never pass read-only keep the suite signed in."""
    triggers = e2e_local_workflow()[True]
    assert isinstance(triggers, dict)
    workflow_call = triggers["workflow_call"]
    assert isinstance(workflow_call, dict)
    inputs = workflow_call["inputs"]
    assert isinstance(inputs, dict)
    read_only = inputs["read-only"]
    assert isinstance(read_only, dict)
    assert read_only["type"] == "boolean"
    assert read_only["required"] is False
    assert read_only["default"] is False


def test_e2e_local_read_only_input_drives_e2e_read_only() -> None:
    """E2E_READ_ONLY follows the input and no step overrides it."""
    jobs = e2e_local_workflow()["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["e2e-local"]
    assert isinstance(job, dict)
    job_env = job["env"]
    assert isinstance(job_env, dict)
    assert job_env["E2E_READ_ONLY"] == "${{ inputs.read-only }}"
    for step in load_steps(job):
        step_env = step.get("env") or {}
        assert isinstance(step_env, dict)
        assert "E2E_READ_ONLY" not in step_env, step.get("name")


PLAYWRIGHT_RUNNER = "ubuntu-24.04"


def installs_playwright_deps(job: dict[str, object]) -> bool:
    """Say whether a job runs playwright install with its system dependencies.

    Args:
        job: One job mapping from a parsed workflow.

    Returns:
        True when any step runs playwright install --with-deps.
    """
    for step in load_steps(job):
        run = step.get("run")
        if isinstance(run, str) and "playwright install --with-deps" in run:
            return True
    return False


def resolved_runner(workflow: dict[str, object], job: dict[str, object]) -> object:
    """Resolve a job's runner label, following a runs-on input to its default.

    Args:
        workflow: The parsed workflow the job belongs to.
        job: One job mapping from that workflow.

    Returns:
        The literal runs-on value, or the runs-on input's default when the job
        reads it from inputs.runs-on.
    """
    runs_on = job.get("runs-on")
    if runs_on != "${{ inputs.runs-on }}":
        return runs_on
    triggers = workflow[True]
    assert isinstance(triggers, dict)
    workflow_call = triggers["workflow_call"]
    assert isinstance(workflow_call, dict)
    inputs = workflow_call["inputs"]
    assert isinstance(inputs, dict)
    runs_on_input = inputs["runs-on"]
    assert isinstance(runs_on_input, dict)
    return runs_on_input["default"]


def playwright_runner_problems(workflow: dict[str, object]) -> list[str]:
    """List the jobs that install Playwright's system deps on an unpinned runner.

    Args:
        workflow: A parsed workflow.

    Returns:
        One entry per offending job id and the runner it resolves to.
    """
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return []
    problems: list[str] = []
    for job_id, job in jobs.items():
        if not isinstance(job, dict) or not installs_playwright_deps(job):
            continue
        runner = resolved_runner(workflow, job)
        if runner != PLAYWRIGHT_RUNNER:
            problems.append(f"{job_id}: {runner}")
    return problems


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name)
def test_playwright_deps_install_on_the_pinned_runner(path: Path) -> None:
    """Every job that installs Playwright's system deps defaults to ubuntu-24.04."""
    assert playwright_runner_problems(parse(path.read_text(encoding="utf-8"))) == []


@pytest.mark.parametrize("name", ["e2e-local.yml", "e2e.yml", "typescript-ci.yml"])
def test_playwright_workflows_are_covered_by_the_runner_pin(name: str) -> None:
    """The pin check sees the Playwright install in each workflow that has one."""
    jobs = workflow_jobs(name)
    assert any(installs_playwright_deps(job) for job in jobs.values())


def test_playwright_runner_check_flags_ubuntu_latest() -> None:
    """The check reports the PLAT-364 regression: a ubuntu-latest default."""
    workflow = parse(
        """\
on:
  workflow_call:
    inputs:
      runs-on:
        type: string
        default: ubuntu-latest
jobs:
  e2e:
    runs-on: ${{ inputs.runs-on }}
    steps:
      - run: python -m playwright install --with-deps chromium
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: echo lint
"""
    )
    assert playwright_runner_problems(workflow) == ["e2e: ubuntu-latest"]


CODEARTIFACT_CI_WORKFLOWS = ("python-ci.yml", "typescript-ci.yml", "e2e-local.yml")
CI_ROLE = "arn:aws:iam::111111111111:role/product-ci"
READ_ROLE = "arn:aws:iam::222222222222:role/github-ci-codeartifact-read"


def workflow_jobs(name: str) -> dict[str, dict[str, object]]:
    """Return a shared workflow's jobs keyed by id.

    Args:
        name: The workflow file name under .github/workflows.

    Returns:
        Each job mapping keyed by its id.
    """
    jobs = parse((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]
    assert isinstance(jobs, dict)
    return {key: job for key, job in jobs.items() if isinstance(job, dict)}


def assumes_aws_role(job: dict[str, object]) -> bool:
    """Say whether a job runs configure-aws-credentials.

    Args:
        job: One job mapping.

    Returns:
        True when any step uses aws-actions/configure-aws-credentials.
    """
    return any(
        str(step.get("uses", "")).startswith("aws-actions/configure-aws-credentials@")
        for step in load_steps(job)
    )


def resolve_role_scripts() -> list[str]:
    """Return every Resolve the CodeArtifact role script across the shared CI workflows.

    Returns:
        The run body of each resolve step, one per job that reads CodeArtifact.
    """
    return [
        str(step["run"])
        for name in CODEARTIFACT_CI_WORKFLOWS
        for job in workflow_jobs(name).values()
        for step in load_steps(job)
        if step.get("name") == "Resolve the CodeArtifact role"
    ]


@pytest.mark.parametrize("name", CODEARTIFACT_CI_WORKFLOWS)
def test_codeartifact_credentials_come_from_the_resolved_role(name: str) -> None:
    """Each credentials step assumes the role the resolve step just chose."""
    jobs = workflow_jobs(name)
    checked = 0
    for job in jobs.values():
        steps = load_steps(job)
        names = [step.get("name") for step in steps]
        for index, step in enumerate(steps):
            uses = str(step.get("uses", ""))
            if not uses.startswith("aws-actions/configure-aws-credentials@"):
                continue
            inputs = step["with"]
            assert isinstance(inputs, dict)
            assert inputs["role-to-assume"] == "${{ env.CODEARTIFACT_ROLE_ARN }}"
            assert "Resolve the CodeArtifact role" in names[:index]
            checked += 1
    assert checked > 0


@pytest.mark.parametrize("name", CODEARTIFACT_CI_WORKFLOWS)
def test_codeartifact_credentials_default_to_the_domain_region(name: str) -> None:
    """An empty aws-region falls back to us-west-2, where the CodeArtifact domain lives."""
    checked = 0
    for job in workflow_jobs(name).values():
        for step in load_steps(job):
            if not str(step.get("uses", "")).startswith(
                "aws-actions/configure-aws-credentials@"
            ):
                continue
            inputs = step["with"]
            assert isinstance(inputs, dict)
            assert inputs["aws-region"] == "${{ inputs.aws-region || 'us-west-2' }}"
            checked += 1
    assert checked > 0


@pytest.mark.parametrize("name", CODEARTIFACT_CI_WORKFLOWS)
def test_shared_ci_never_skips_a_job_on_a_missing_role(name: str) -> None:
    """No job condition looks at the role, so lint, type check, test and build always run."""
    for job in workflow_jobs(name).values():
        condition = str(job.get("if", ""))
        assert "role-to-assume" not in condition
        assert "ROLE_ARN" not in condition


@pytest.mark.parametrize("name", CODEARTIFACT_CI_WORKFLOWS)
def test_id_token_write_is_granted_only_to_jobs_that_assume_a_role(name: str) -> None:
    """OIDC token permission follows the credentials step exactly."""
    for key, job in workflow_jobs(name).items():
        permissions = job.get("permissions")
        granted = (
            isinstance(permissions, dict) and permissions.get("id-token") == "write"
        )
        assert granted == assumes_aws_role(job), key


def test_every_resolve_step_runs_the_same_script() -> None:
    """The fallback behaves identically in every job that reads CodeArtifact."""
    scripts = resolve_role_scripts()
    assert len(scripts) == 13
    assert len(set(scripts)) == 1


def test_playwright_job_logs_in_to_codeartifact_before_installing() -> None:
    """The Playwright job can install a scoped CodeArtifact package, as the CI job can."""
    jobs = workflow_jobs("typescript-ci.yml")
    names = [step.get("name") for step in load_steps(jobs["playwright"])]
    login = [
        step
        for step in load_steps(jobs["playwright"])
        if step.get("name") == "Log in to CodeArtifact for npm"
    ]
    ci_login = [
        step
        for step in load_steps(jobs["typescript-ci"])
        if step.get("name") == "Log in to CodeArtifact for npm"
    ]
    assert login == ci_login
    assert names.index("Validate the CodeArtifact inputs") < names.index(
        "Resolve the CodeArtifact role"
    )
    assert names.index("Configure AWS credentials for CodeArtifact") < names.index(
        "Log in to CodeArtifact for npm"
    )
    assert names.index("Log in to CodeArtifact for npm") < names.index(
        "Install dependencies"
    )


def typescript_ci_input(name: str) -> dict[str, object]:
    """Return one workflow_call input of typescript-ci.yml.

    Args:
        name: The input name.

    Returns:
        The input's mapping.
    """
    workflow = parse((WORKFLOWS / "typescript-ci.yml").read_text(encoding="utf-8"))
    triggers = workflow[True]
    assert isinstance(triggers, dict)
    workflow_call = triggers["workflow_call"]
    assert isinstance(workflow_call, dict)
    inputs = workflow_call["inputs"]
    assert isinstance(inputs, dict)
    value = inputs[name]
    assert isinstance(value, dict)
    return value


def setup_uv_steps(job: dict[str, object]) -> list[dict[str, object]]:
    """Return a job's astral-sh/setup-uv steps.

    Args:
        job: One job mapping from a parsed workflow.

    Returns:
        Each setup-uv step in order.
    """
    return [
        step
        for step in load_steps(job)
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    ]


def uv_pin(step: dict[str, object]) -> tuple[str, str]:
    """Return the setup-uv action reference and uv version a step installs.

    Args:
        step: One setup-uv step mapping.

    Returns:
        The uses reference and the version input.
    """
    uses = step["uses"]
    inputs = step["with"]
    assert isinstance(uses, str)
    assert isinstance(inputs, dict)
    version = inputs["version"]
    assert isinstance(version, str)
    return uses, version


@pytest.mark.parametrize("name", ["playwright-uv-project", "playwright-python-version"])
def test_playwright_uv_inputs_default_off(name: str) -> None:
    """Callers that never set the uv inputs get no Python in the Playwright job."""
    value = typescript_ci_input(name)
    assert value["type"] == "string"
    assert value["required"] is False
    assert value["default"] == ""


def test_playwright_job_syncs_the_uv_project_only_when_asked() -> None:
    """Both uv steps are gated on the project input and run before the browsers."""
    steps = load_steps(workflow_jobs("typescript-ci.yml")["playwright"])
    names = [step.get("name") for step in steps]
    setup = steps[names.index("Set up uv for the end to end server")]
    sync = steps[names.index("Sync the end to end server's Python project")]
    for step in (setup, sync):
        assert step["if"] == "inputs.playwright-uv-project != ''"
    assert sync["working-directory"] == "${{ inputs.playwright-uv-project }}"
    assert sync["run"] == "uv sync --locked"
    assert names.index("Sync the end to end server's Python project") < names.index(
        "Install Playwright browsers"
    )


def test_playwright_job_pins_the_uv_python_ci_pins() -> None:
    """The Playwright job installs the same setup-uv commit and uv version as Python CI."""
    playwright = setup_uv_steps(workflow_jobs("typescript-ci.yml")["playwright"])
    python_ci = [
        step
        for job in workflow_jobs("python-ci.yml").values()
        for step in setup_uv_steps(job)
    ]
    assert len(playwright) == 1
    assert python_ci
    pins = {uv_pin(step) for step in python_ci}
    assert len(pins) == 1
    assert uv_pin(playwright[0]) in pins


UV_FLOOR = (0, 13)
DEPENDENCY_PINS_ACTION = ROOT / "actions" / "dependency-pins" / "action.yml"


def shared_uv_versions() -> dict[str, str]:
    """Return the uv version every setup-uv step and uv-version default installs.

    Returns:
        A mapping from a location label to the uv version it pins.
    """
    versions: dict[str, str] = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = parse(path.read_text(encoding="utf-8"))
        jobs = workflow.get("jobs")
        assert isinstance(jobs, dict)
        for job_name, job in jobs.items():
            assert isinstance(job, dict)
            for index, step in enumerate(setup_uv_steps(job)):
                _, version = uv_pin(step)
                if version != "${{ inputs.uv-version }}":
                    versions[f"{path.name}:{job_name}:{index}"] = version
        triggers = workflow[True]
        assert isinstance(triggers, dict)
        workflow_call = triggers.get("workflow_call")
        inputs = workflow_call.get("inputs") if isinstance(workflow_call, dict) else None
        if isinstance(inputs, dict) and isinstance(inputs.get("uv-version"), dict):
            versions[f"{path.name}:uv-version"] = str(inputs["uv-version"]["default"])
    action = yaml.safe_load(DEPENDENCY_PINS_ACTION.read_text(encoding="utf-8"))
    for index, step in enumerate(action["runs"]["steps"]):
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
            versions[f"dependency-pins:{index}"] = uv_pin(step)[1]
    return versions


def test_every_shared_uv_pin_is_one_version_at_the_floor() -> None:
    """Every shared uv pin agrees and meets the 0.13 floor consumers may require."""
    versions = shared_uv_versions()
    assert "python-lambda-zip.yml:uv-version" in versions
    assert any(label.startswith("dependency-pins:") for label in versions)
    assert len(set(versions.values())) == 1, versions
    major, minor, _ = next(iter(versions.values())).split(".")
    assert (int(major), int(minor)) >= UV_FLOOR


@pytest.mark.parametrize(
    ("values", "role", "owner"),
    [
        (
            {"ROLE_TO_ASSUME": CI_ROLE, "DOMAIN_OWNER_SECRET": "333333333333"},
            CI_ROLE,
            "333333333333",
        ),
        (
            {"ROLE_TO_ASSUME": CI_ROLE, "CODEARTIFACT_READ_ROLE_ARN": READ_ROLE},
            CI_ROLE,
            "222222222222",
        ),
        (
            {"CI_AWS_ROLE_ARN": CI_ROLE, "DOMAIN_OWNER_VARIABLE": "333333333333"},
            CI_ROLE,
            "333333333333",
        ),
        ({"CODEARTIFACT_READ_ROLE_ARN": READ_ROLE}, READ_ROLE, "222222222222"),
        (
            {
                "CODEARTIFACT_READ_ROLE_ARN": READ_ROLE,
                "DOMAIN_OWNER_SECRET": "333333333333",
            },
            READ_ROLE,
            "333333333333",
        ),
    ],
)
def test_resolve_step_prefers_the_ci_role_and_falls_back_to_the_read_role(
    tmp_path: Path, values: dict[str, str], role: str, owner: str
) -> None:
    """The product CI role wins when set; otherwise the org read role and its account are used."""
    result, exported = run_resolve_role(tmp_path, values)
    assert result.returncode == 0, result.stdout
    assert exported == {
        "CODEARTIFACT_ROLE_ARN": role,
        "CODEARTIFACT_DOMAIN_OWNER": owner,
    }


@pytest.mark.parametrize(
    ("values", "variable"),
    [
        ({}, "CODEARTIFACT_READ_ROLE_ARN"),
        ({"DOMAIN_OWNER_SECRET": "333333333333"}, "CODEARTIFACT_READ_ROLE_ARN"),
        ({"ROLE_TO_ASSUME": CI_ROLE}, "CODEARTIFACT_DOMAIN_OWNER"),
        (
            {"ROLE_TO_ASSUME": CI_ROLE, "DOMAIN_OWNER_SECRET": "not-an-account"},
            "CODEARTIFACT_DOMAIN_OWNER",
        ),
    ],
)
def test_resolve_step_fails_loudly_when_nothing_is_configured(
    tmp_path: Path, values: dict[str, str], variable: str
) -> None:
    """A missing role or owner is an error naming the variable to set, never a silent skip."""
    result, exported = run_resolve_role(tmp_path, values)
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert variable in result.stdout
    assert exported == {}


def run_resolve_role(
    tmp_path: Path, values: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    """Run the resolve step's script with the given inputs.

    Args:
        tmp_path: A scratch directory for the GITHUB_ENV file.
        values: The step's environment; names it does not set are empty.

    Returns:
        The completed process and the variables it wrote to GITHUB_ENV.
    """
    github_env = tmp_path / "github_env"
    github_env.write_text("", encoding="utf-8")
    names = (
        "ROLE_TO_ASSUME",
        "CI_AWS_ROLE_ARN",
        "CODEARTIFACT_READ_ROLE_ARN",
        "DOMAIN_OWNER_SECRET",
        "DOMAIN_OWNER_VARIABLE",
    )
    environment = {
        **os.environ,
        **dict.fromkeys(names, ""),
        **values,
        "GITHUB_ENV": str(github_env),
    }
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", resolve_role_scripts()[0]],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    exported = dict(
        line.split("=", 1)
        for line in github_env.read_text(encoding="utf-8").splitlines()
        if line
    )
    return result, exported


TERRAFORM_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "terraform-lint"
TFLINT_PRESET = WORKFLOWS.parent.parent / "templates" / "tflint.hcl"


def terraform_lint_job() -> dict[str, object]:
    """Return the single job of terraform-lint.yml.

    Returns:
        The job mapping.
    """
    workflow = parse((WORKFLOWS / "terraform-lint.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["terraform-lint"]
    assert isinstance(job, dict)
    return job


def test_terraform_lint_is_reusable_with_the_estate_inputs() -> None:
    """The workflow is callable and takes roots, modules, versions, config and backend."""
    workflow = parse((WORKFLOWS / "terraform-lint.yml").read_text(encoding="utf-8"))
    triggers = workflow[True] if True in workflow else workflow["on"]
    assert isinstance(triggers, dict)
    call = triggers["workflow_call"]
    assert isinstance(call, dict)
    inputs = call["inputs"]
    assert isinstance(inputs, dict)
    assert {
        "working-directories",
        "module-directories",
        "terraform-version",
        "tflint-version",
        "tflint-checksums",
        "tflint-config",
        "init-backend",
        "registry-modules",
        "mirror-private-providers",
        "allowlist",
        "run-tests",
    } <= set(inputs)
    allowlist = inputs["allowlist"]
    assert isinstance(allowlist, dict)
    assert allowlist["default"] == ".github/terraform-lint.toml"
    init_backend = inputs["init-backend"]
    assert isinstance(init_backend, dict)
    assert init_backend["type"] == "boolean"
    assert init_backend["default"] is False
    run_tests = inputs["run-tests"]
    assert isinstance(run_tests, dict)
    assert run_tests["type"] == "boolean"
    assert run_tests["default"] is False


def test_terraform_lint_is_least_privilege_and_bounded() -> None:
    """Read-only contents at both levels and a job timeout."""
    workflow = parse((WORKFLOWS / "terraform-lint.yml").read_text(encoding="utf-8"))
    job = terraform_lint_job()
    assert workflow["permissions"] == {"contents": "read"}
    assert job["permissions"] == {"contents": "read"}
    assert isinstance(job["timeout-minutes"], int)


def test_terraform_lint_installs_pinned_and_verified_tools() -> None:
    """Setup actions are SHA pinned and the tflint archive is checksum verified."""
    steps = load_steps(terraform_lint_job())
    uses = {
        str(step["uses"]).split("@", 1)[0]: step
        for step in steps
        if isinstance(step.get("uses"), str) and "@" in str(step["uses"])
    }
    for action in ("hashicorp/setup-terraform", "terraform-linters/setup-tflint"):
        reference = str(uses[action]["uses"]).split("@", 1)[1].split()[0]
        assert len(reference) == 40
        assert all(character in "0123456789abcdef" for character in reference)
    tflint = uses["terraform-linters/setup-tflint"]["with"]
    assert isinstance(tflint, dict)
    assert tflint["checksums"] == "${{ inputs.tflint-checksums }}"


def test_terraform_lint_caches_providers_keyed_on_lock_files() -> None:
    """Providers are restored before lint and saved after, keyed on every lock file."""
    steps = load_steps(terraform_lint_job())
    names = [str(step.get("name")) for step in steps]
    restore = steps[names.index("Restore the Terraform provider cache")]
    lint = steps[names.index("Run terraform fmt, validate and tflint")]
    save = steps[names.index("Save the Terraform provider cache")]
    assert names.index(str(restore["name"])) < names.index(str(lint["name"]))
    assert names.index(str(lint["name"])) < names.index(str(save["name"]))
    cache_dir = "${{ runner.temp }}/terraform-plugin-cache"
    for step, action in ((restore, "restore"), (save, "save")):
        name, reference = str(step["uses"]).split("@", 1)
        assert name == f"actions/cache/{action}"
        assert len(reference.split()[0]) == 40
        with_ = step["with"]
        assert isinstance(with_, dict)
        assert with_["path"] == cache_dir
    restore_with = restore["with"]
    assert isinstance(restore_with, dict)
    assert "hashFiles('**/.terraform.lock.hcl')" in str(restore_with["key"])
    assert "restore-keys" not in restore_with
    env = lint["env"]
    assert isinstance(env, dict)
    assert env["TF_PLUGIN_CACHE_DIR"] == cache_dir
    assert "!cancelled()" in str(save["if"])
    assert "cache-hit != 'true'" in str(save["if"])


def test_tflint_preset_pins_its_plugin_version() -> None:
    """The org preset names an exact aws ruleset version."""
    text = TFLINT_PRESET.read_text(encoding="utf-8")
    assert 'source  = "github.com/terraform-linters/tflint-ruleset-aws"' in text
    assert 'version = "0.50.0"' in text
    assert 'preset  = "recommended"' in text


PRESET_RULES = (
    "terraform_documented_variables",
    "terraform_documented_outputs",
    "terraform_typed_variables",
    "terraform_naming_convention",
    "terraform_comment_syntax",
    "terraform_unused_declarations",
    "terraform_unused_required_providers",
    "terraform_required_version",
    "terraform_required_providers",
)


def test_tflint_preset_enables_the_standards_floor() -> None:
    """Every floor rule is enabled by name, and none is switched off."""
    text = TFLINT_PRESET.read_text(encoding="utf-8")
    for rule in PRESET_RULES:
        assert f'rule "{rule}" {{\n  enabled = true\n}}' in text
    assert "enabled = false" not in text


def test_ci_proves_the_preset_reports_each_new_rule() -> None:
    """Each rule added for PLAT-355 has a fixture CI lints with the real preset."""
    jobs = parse((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    assert isinstance(jobs, dict)
    rules_job = jobs["terraform-lint-rules"]
    assert isinstance(rules_job, dict)
    strategy = rules_job["strategy"]
    assert isinstance(strategy, dict)
    matrix = strategy["matrix"]
    assert isinstance(matrix, dict)
    expected = [*PRESET_RULES[3:], "terraform_standard_module_structure"]
    assert sorted(matrix["rule"]) == sorted(expected)
    for rule in expected:
        assert any((TERRAFORM_FIXTURES / "rules" / rule).glob("*.tf"))
    gate = jobs["all-checks-passed"]
    assert isinstance(gate, dict)
    assert "terraform-lint-rules" in gate["needs"]


def test_ci_proves_terraform_lint_passes_clean_and_fails_each_gate() -> None:
    """CI runs the workflow on a clean fixture and the action on one fixture per gate."""
    jobs = parse((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    assert isinstance(jobs, dict)
    clean = jobs["terraform-lint-clean"]
    assert isinstance(clean, dict)
    assert clean["uses"] == "./.github/workflows/terraform-lint.yml"
    assert clean["with"] == {
        "working-directories": "tests/fixtures/terraform-lint/clean",
        "run-tests": True,
    }
    assert any((TERRAFORM_FIXTURES / "clean" / "tests").glob("*.tftest.hcl"))
    gates = jobs["terraform-lint-gates"]
    assert isinstance(gates, dict)
    strategy = gates["strategy"]
    assert isinstance(strategy, dict)
    assert strategy["matrix"] == {
        "gate": ["fmt", "validate", "test", "tflint", "tflint-disables"]
    }
    for name in ("clean", "fmt", "validate", "test", "tflint", "tflint-disables"):
        assert any((TERRAFORM_FIXTURES / name).glob("*.tf"))
    assert any((TERRAFORM_FIXTURES / "test").glob("*.tftest.hcl"))
    gate = jobs["all-checks-passed"]
    assert isinstance(gate, dict)
    assert {"terraform-lint-clean", "terraform-lint-gates"} <= set(gate["needs"])


DEPLOY_ROLE = "arn:aws:iam::333333333333:role/product-deploy"
IMAGE = "111111111111.dkr.ecr.us-east-1.amazonaws.com/api@sha256:" + "a" * 64


def run_image_deploy_targets(
    tmp_path: Path, values: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run lambda-image-deploy's Resolve the deploy targets step with the given inputs.

    Args:
        tmp_path: A scratch directory for the GITHUB_OUTPUT file.
        values: The step's environment; names it does not set are empty.

    Returns:
        The completed process and what it wrote to GITHUB_OUTPUT.
    """
    (step,) = [
        step
        for step in load_steps(workflow_jobs("lambda-image-deploy.yml")["deploy"])
        if step.get("name") == "Resolve the deploy targets"
    ]
    github_output = tmp_path / "github_output"
    github_output.write_text("", encoding="utf-8")
    names = (
        "FUNCTION_NAME",
        "IMAGE_URI",
        "FUNCTION_IMAGE_MAP",
        "ROLE_TO_ASSUME",
        "DEPLOY_ENVIRONMENT",
    )
    environment = {
        **os.environ,
        **dict.fromkeys(names, ""),
        **values,
        "GITHUB_OUTPUT": str(github_output),
    }
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", "-e", "-c", str(step["run"])],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, github_output.read_text(encoding="utf-8")


def test_image_deploy_reads_the_role_before_assuming_it() -> None:
    """The target check sees the role secret and runs before any AWS call."""
    steps = load_steps(workflow_jobs("lambda-image-deploy.yml")["deploy"])
    names = [step.get("name") for step in steps]
    assert names.index("Resolve the deploy targets") < names.index(
        "Configure AWS credentials via OIDC"
    )
    (step,) = [
        step for step in steps if step.get("name") == "Resolve the deploy targets"
    ]
    env = step["env"]
    assert isinstance(env, dict)
    assert env["ROLE_TO_ASSUME"] == "${{ secrets.role-to-assume }}"
    assert "${{" not in str(step["run"])


@pytest.mark.parametrize(
    ("values", "needles"),
    [
        (
            {
                "FUNCTION_NAME": "api",
                "IMAGE_URI": IMAGE,
                "DEPLOY_ENVIRONMENT": "staging",
            },
            ["role-to-assume", "AWS_DEPLOY_ROLE_ARN", "the staging environment"],
        ),
        (
            {
                "ROLE_TO_ASSUME": DEPLOY_ROLE,
                "IMAGE_URI": IMAGE,
                "DEPLOY_ENVIRONMENT": "production",
            },
            ["Empty: function-name.", "the production environment"],
        ),
        (
            {"ROLE_TO_ASSUME": DEPLOY_ROLE, "FUNCTION_NAME": "api"},
            ["Empty: image-uri.", "the caller's environment"],
        ),
        (
            {"ROLE_TO_ASSUME": DEPLOY_ROLE},
            ["Empty: function-name, image-uri."],
        ),
        (
            {"ROLE_TO_ASSUME": DEPLOY_ROLE, "FUNCTION_IMAGE_MAP": "{}"},
            ["function-image-map must be a non empty JSON object"],
        ),
    ],
)
def test_image_deploy_fails_naming_the_missing_target(
    tmp_path: Path, values: dict[str, str], needles: list[str]
) -> None:
    """No deploy target is a failure naming what to set, never a green deploy of nothing."""
    result, output = run_image_deploy_targets(tmp_path, values)
    assert result.returncode != 0
    assert "::error::No deploy target" in result.stderr
    for needle in needles:
        assert needle in result.stderr
    assert output == ""


def test_image_deploy_resolves_a_configured_target(tmp_path: Path) -> None:
    """A role and a function image pair resolve to one target."""
    result, output = run_image_deploy_targets(
        tmp_path,
        {"ROLE_TO_ASSUME": DEPLOY_ROLE, "FUNCTION_NAME": "api", "IMAGE_URI": IMAGE},
    )
    assert result.returncode == 0, result.stderr
    assert output.strip() == "targets=" + json.dumps(
        {"api": IMAGE}, separators=(",", ":")
    )


@pytest.mark.parametrize(
    ("role", "needle"),
    [
        (
            "unpublished",
            "role-to-assume secret is unpublished on the production environment: "
            "apply the workspace, then re-run Platform.",
        ),
        ("product-deploy", "is not an IAM role ARN"),
        ("arn:aws:iam::1:role/deploy", "is not an IAM role ARN"),
    ],
)
def test_image_deploy_fails_on_an_unpublished_or_malformed_role(
    tmp_path: Path, role: str, needle: str
) -> None:
    """A placeholder or non ARN role fails naming the secret before any AWS call."""
    result, output = run_image_deploy_targets(
        tmp_path,
        {
            "ROLE_TO_ASSUME": role,
            "FUNCTION_NAME": "api",
            "IMAGE_URI": IMAGE,
            "DEPLOY_ENVIRONMENT": "production",
        },
    )
    assert result.returncode != 0
    assert needle in result.stderr
    assert output == ""


TOOLING_WORKFLOWS = (
    "base-image-cache.yml",
    "container-image.yml",
    "dependency-pins.yml",
    "e2e.yml",
    "lambda-api-deploy.yml",
    "lambda-domains-deploy.yml",
    "mutation.yml",
    "python-ci.yml",
    "python-lambda-zip.yml",
    "standards.yml",
    "terraform-lint.yml",
    "typescript-ci.yml",
    "workflow-lint.yml",
)
TOOLING_REF_EXPRESSION = (
    "${{ github.repository == 'WebbPulse/.github' && github.sha"
    " || inputs.tooling-ref || job.workflow_sha }}"
)


def tooling_checkouts(name: str) -> list[tuple[list[dict[str, object]], int]]:
    """Find every step that checks WebbPulse/.github out for its tooling.

    Args:
        name: The workflow file name under .github/workflows.

    Returns:
        Each checkout as its job's steps and the checkout's index among them. The gate's retry
        checkout repeats the first attempt's options and is left out.
    """
    found: list[tuple[list[dict[str, object]], int]] = []
    for job in workflow_jobs(name).values():
        steps = load_steps(job)
        for index, step in enumerate(steps):
            options = step.get("with")
            if (
                isinstance(options, dict)
                and options.get("repository") == "WebbPulse/.github"
                and step.get("id") != "gate-checkout-retry"
            ):
                found.append((steps, index))
    return found


@pytest.mark.parametrize("name", TOOLING_WORKFLOWS)
def test_tooling_ref_defaults_to_the_called_workflow_commit(name: str) -> None:
    """Tooling follows job.workflow_sha unless the caller overrides it."""
    workflow = parse((WORKFLOWS / name).read_text(encoding="utf-8"))
    on = workflow[True] if True in workflow else workflow["on"]
    assert isinstance(on, dict)
    tooling_ref = on["workflow_call"]["inputs"]["tooling-ref"]
    assert tooling_ref["default"] == ""
    assert "job.workflow_sha" in tooling_ref["description"]
    checkouts = tooling_checkouts(name)
    assert checkouts
    for steps, index in checkouts:
        checkout = steps[index]
        options = checkout["with"]
        assert isinstance(options, dict)
        assert options["ref"] == "${{ steps.tooling-ref.outputs.ref }}"
        resolves = [earlier for earlier in steps[:index] if earlier.get("id") == "tooling-ref"]
        assert len(resolves) == 1
        resolve = resolves[0]
        if steps[index - 1] is resolve:
            assert resolve.get("if") == checkout.get("if")
        environment = resolve["env"]
        assert isinstance(environment, dict)
        assert environment["TOOLING_REF"] == TOOLING_REF_EXPRESSION


def run_resolve_tooling_ref(
    tmp_path: Path, tooling_ref: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the tooling-ref resolve step's script.

    Args:
        tmp_path: A scratch directory for the GITHUB_OUTPUT file.
        tooling_ref: The value the step's expression resolved to.

    Returns:
        The completed process and what it wrote to GITHUB_OUTPUT.
    """
    steps, index = tooling_checkouts("standards.yml")[0]
    script = steps[index - 1]["run"]
    assert isinstance(script, str)
    github_output = tmp_path / "github_output"
    github_output.write_text("", encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script],
        env={
            **os.environ,
            "TOOLING_REF": tooling_ref,
            "GITHUB_OUTPUT": str(github_output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, github_output.read_text(encoding="utf-8")


def test_resolve_tooling_ref_outputs_the_resolved_commit(tmp_path: Path) -> None:
    """A resolved commit becomes the checkout ref."""
    result, output = run_resolve_tooling_ref(tmp_path, "a" * 40)
    assert result.returncode == 0
    assert output == f"ref={'a' * 40}\n"


def test_resolve_tooling_ref_fails_instead_of_checking_out_the_default_branch(
    tmp_path: Path,
) -> None:
    """An empty ref fails rather than letting checkout pick the default branch."""
    result, output = run_resolve_tooling_ref(tmp_path, "")
    assert result.returncode == 1
    assert "tooling-ref" in result.stdout
    assert output == ""


def playwright_report_steps() -> tuple[dict[str, object], dict[str, object]]:
    """Return typescript-ci.yml's Playwright report naming and upload steps.

    Returns:
        The naming step and the upload step.
    """
    steps = load_steps(workflow_jobs("typescript-ci.yml")["playwright"])
    names = [step.get("name") for step in steps]
    naming = steps[names.index("Name the Playwright report")]
    upload = steps[names.index("Upload the Playwright report")]
    return naming, upload


def report_name(tmp_path: Path, report: str, working_directory: str) -> str:
    """Run the naming step's script and return the artifact name it writes.

    Args:
        tmp_path: A scratch directory for the step's output file.
        report: The playwright-report-name input.
        working_directory: The working-directory input.

    Returns:
        The name the step writes to GITHUB_OUTPUT.
    """
    naming, _ = playwright_report_steps()
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    environment = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "REPORT_NAME": report,
        "WORKING_DIRECTORY": working_directory,
    }
    subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", str(naming["run"])],
        env=environment,
        check=True,
    )
    lines = output.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    key, _, value = lines[0].partition("=")
    assert key == "name"
    return value


def test_playwright_report_name_input_defaults_to_derived() -> None:
    """Callers that never set the report name keep working without a change."""
    value = typescript_ci_input("playwright-report-name")
    assert value["type"] == "string"
    assert value["required"] is False
    assert value["default"] == ""


@pytest.mark.parametrize(
    ("report", "working_directory", "expected"),
    [
        ("", "frontend", "playwright-report-frontend"),
        ("", "frontend/dashboard", "playwright-report-frontend-dashboard"),
        ("", "frontend/status-page", "playwright-report-frontend-status-page"),
        ("", "./apps/web/", "playwright-report-apps-web"),
        ("", "apps/web app_v2.1", "playwright-report-apps-web-app_v2.1"),
        ("", ".", "playwright-report"),
        ("", "", "playwright-report"),
        ("e2e-chromium", "frontend", "e2e-chromium"),
    ],
)
def test_playwright_report_name_is_unique_per_working_directory(
    tmp_path: Path, report: str, working_directory: str, expected: str
) -> None:
    """An empty input derives the name from the directory; a set input wins."""
    assert report_name(tmp_path, report, working_directory) == expected


def test_playwright_report_names_differ_for_two_callers_in_one_run(
    tmp_path: Path,
) -> None:
    """Two calls from different directories never collide on one artifact name."""
    dashboard = report_name(tmp_path, "", "frontend/dashboard")
    status_page = report_name(tmp_path, "", "frontend/status-page")
    assert dashboard != status_page


def test_playwright_report_is_named_before_anything_can_fail() -> None:
    """The name is set first and ungated, so a failed checkout still uploads."""
    steps = load_steps(workflow_jobs("typescript-ci.yml")["playwright"])
    naming, _ = playwright_report_steps()
    assert steps[0] == naming
    assert "if" not in naming
    assert naming["working-directory"] == "."


def test_playwright_upload_uses_the_derived_name_and_keeps_traces() -> None:
    """The upload takes the step's name and carries test-results/ for retained traces."""
    naming, upload = playwright_report_steps()
    inputs = upload["with"]
    assert isinstance(inputs, dict)
    name = f"steps.{naming['id']}.outputs.name"
    assert inputs["name"] == (
        f"${{{{ inputs.playwright-shards == 1 && {name} || "
        f"format('{{0}}-shard-{{1}}', {name}, matrix.shard) }}}}"
    )
    paths = str(inputs["path"]).splitlines()
    assert paths == [
        "${{ inputs.working-directory }}/playwright-report/",
        "${{ inputs.working-directory }}/test-results/",
    ]
    assert inputs["if-no-files-found"] == "ignore"
    assert upload["if"] == "always() && steps.scanned-upload-tooling.outcome == 'success'"


def run_scripts(document: dict[str, object]) -> list[tuple[str, str]]:
    """Return every step's run script in a workflow or a composite action.

    Args:
        document: A parsed workflow or action.yml.

    Returns:
        Pairs of the step's name and its run script.
    """
    jobs = document.get("jobs")
    runs = document.get("runs")
    step_lists: list[list[dict[str, object]]] = []
    if isinstance(jobs, dict):
        step_lists.extend(load_steps(job) for job in jobs.values() if isinstance(job, dict))
    if isinstance(runs, dict):
        step_lists.append(load_steps(runs))
    return [
        (str(step.get("name", step.get("id", ""))), script)
        for steps in step_lists
        for step in steps
        if isinstance(script := step.get("run"), str)
    ]


@pytest.mark.parametrize(
    "path",
    sorted([*WORKFLOWS.glob("*.yml"), *(ROOT / "actions").glob("*/action.yml")]),
    ids=lambda p: str(p.relative_to(ROOT)),
)
def test_run_scripts_take_expressions_through_env(path: Path) -> None:
    """No run script interpolates an expression; each reads it from env instead."""
    offenders = [
        name for name, script in run_scripts(parse(path.read_text(encoding="utf-8"))) if "${{" in script
    ]
    assert offenders == []


def run_step_script(
    tmp_path: Path,
    workflow: str,
    job: str,
    name: str,
    env: dict[str, str],
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one step's script the way the runner's default bash shell does.

    Args:
        tmp_path: A scratch directory that holds stub commands on PATH.
        workflow: The workflow file name under .github/workflows.
        job: The job id.
        name: The step name.
        env: Environment values the step's env block would set.
        cwd: The directory the script runs in. None keeps the test's own.

    Returns:
        The completed process.
    """
    matches = [step for step in load_steps(workflow_jobs(workflow)[job]) if step.get("name") == name]
    assert len(matches) == 1
    script = matches[0]["run"]
    assert isinstance(script, str)
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", **env},
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def test_ruff_target_keeps_shell_word_splitting_and_quotes(tmp_path: Path) -> None:
    """ruff-target splits into paths as the inline expression did, quotes included."""
    stub = tmp_path / "ruff"
    stub.write_text('#!/bin/bash\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    stub.chmod(0o755)
    result = run_step_script(tmp_path, "python-ci.yml", "lint", "Ruff check", {"RUFF_TARGET": 'app "tests dir"'})
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["check", "--output-format=github", "app", "tests dir"]


def test_command_inputs_run_as_scripts_and_stop_at_the_first_failure(tmp_path: Path) -> None:
    """A multi-line command input runs line by line and fails the step at its first failure."""
    result = run_step_script(
        tmp_path, "typescript-ci.yml", "typescript-ci", "Lint", {"LINT_COMMAND": "echo one\nfalse\necho two"}
    )
    assert result.returncode != 0
    assert result.stdout.splitlines() == ["one"]


TOOLING_UV_INSTALLS = [
    ("code-scanning.yml", "semgrep", "Install Semgrep from its lockfile"),
    ("ci.yml", "semgrep-gate", "Install Semgrep from its lockfile"),
    ("ci.yml", "semgrep-org-rules", "Install Semgrep from its lockfile"),
    ("ci.yml", "standards-org-semgrep", "Install Semgrep from its lockfile"),
    ("standards.yml", "standards", "Install Semgrep from its lockfile"),
    ("mutation.yml", "mutation", "Install mutmut from its lockfile"),
]
UV_CONFIG_STUB = """#!/bin/bash
if [ "${UV_NO_CONFIG:-}" != "1" ] && [ -f uv.toml ]; then
  echo "error: No solution found when resolving dependencies" >&2
  exit 1
fi
printf "%s\\n" "$*"
"""


def tooling_install_step(workflow: str, job: str, name: str) -> dict[str, object]:
    """Return one step that installs shared tooling with uv.

    Args:
        workflow: The workflow file name under .github/workflows.
        job: The job id.
        name: The step name.

    Returns:
        The step mapping.
    """
    matches = [step for step in load_steps(workflow_jobs(workflow)[job]) if step.get("name") == name]
    assert len(matches) == 1
    return matches[0]


def test_every_hash_pinned_uv_install_is_a_known_tooling_install() -> None:
    """Each uv pip install of a hashed tooling lockfile is covered by the isolation checks."""
    found: list[tuple[str, str, str]] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for job_id, job in workflow_jobs(path.name).items():
            for step in load_steps(job):
                script = step.get("run")
                if isinstance(script, str) and "uv pip install --require-hashes" in script:
                    found.append((path.name, job_id, str(step.get("name"))))
    assert sorted(found) == sorted(TOOLING_UV_INSTALLS)


@pytest.mark.parametrize(("workflow", "job", "name"), TOOLING_UV_INSTALLS)
def test_tooling_uv_installs_ignore_the_caller_uv_config(
    tmp_path: Path, workflow: str, job: str, name: str
) -> None:
    """A caller's uv.toml, such as an exclude-newer cooldown, cannot break a tooling install."""
    step = tooling_install_step(workflow, job, name)
    environment = step.get("env")
    assert isinstance(environment, dict)
    stub = tmp_path / "uv"
    stub.write_text(UV_CONFIG_STUB, encoding="utf-8")
    stub.chmod(0o755)
    caller = tmp_path / "caller"
    caller.mkdir()
    (caller / "uv.toml").write_text('exclude-newer = "7 days"\n', encoding="utf-8")
    step_env = {key: str(value) for key, value in environment.items()}
    result = run_step_script(
        tmp_path,
        workflow,
        job,
        name,
        {**step_env, "RUNNER_TEMP": str(tmp_path), "GITHUB_PATH": str(tmp_path / "github_path")},
        cwd=caller,
    )
    assert result.returncode == 0, result.stderr
    assert "pip install --require-hashes -r" in result.stdout


SEMGREP_LOCK = ROOT / "tools" / "semgrep" / "requirements.txt"
SEMGREP_OVERRIDES = ROOT / "tools" / "semgrep" / "overrides.txt"
SEMGREP_PATCHED_FLOORS = {"mcp": (1, 30, 0), "wcmatch": (13, 0, 0)}


def locked_version(package: str) -> tuple[int, ...]:
    """Return the version the Semgrep lockfile pins for a package.

    Args:
        package: The distribution name as it appears in the lockfile.

    Returns:
        The pinned version as a tuple of integers.
    """
    prefix = f"{package}=="
    pins = [
        line.removeprefix(prefix).split()[0]
        for line in SEMGREP_LOCK.read_text(encoding="utf-8").splitlines()
        if line.startswith(prefix)
    ]
    assert len(pins) == 1, package
    return tuple(int(part) for part in pins[0].split("."))


@pytest.mark.parametrize(
    ("workflow", "job", "name"),
    [install for install in TOOLING_UV_INSTALLS if "Semgrep" in install[2]],
)
def test_semgrep_installs_take_the_lock_without_re_resolving(workflow: str, job: str, name: str) -> None:
    """Semgrep installs the overridden lock as is, since Semgrep's own pins would reject it."""
    step = tooling_install_step(workflow, job, name)
    assert "--require-hashes" in str(step["run"])
    assert "--no-deps" in str(step["run"])


@pytest.mark.parametrize(("package", "floor"), sorted(SEMGREP_PATCHED_FLOORS.items()))
def test_semgrep_lock_keeps_patched_dependencies(package: str, floor: tuple[int, ...]) -> None:
    """The Semgrep lock pins mcp and wcmatch at or above their advisory fixes, via overrides."""
    assert locked_version(package) >= floor
    overrides = SEMGREP_OVERRIDES.read_text(encoding="utf-8").splitlines()
    floor_text = ".".join(str(part) for part in floor)
    assert any(line.startswith(f"{package}>={floor_text}") for line in overrides)
    assert "--override overrides.txt" in SEMGREP_LOCK.read_text(encoding="utf-8").splitlines()[1]


def test_semgrep_install_runs_outside_the_caller_checkout() -> None:
    """The shared Semgrep install runs from the runner temp directory, not the caller's repo."""
    step = tooling_install_step(*TOOLING_UV_INSTALLS[0])
    assert step.get("working-directory") == "${{ runner.temp }}"


NOISY_SEMGREP_RULES = [
    "terraform.aws.security.aws-lambda-x-ray-tracing-not-active.aws-lambda-x-ray-tracing-not-active",
    "terraform.aws.security.aws-dynamodb-table-unencrypted.aws-dynamodb-table-unencrypted",
    "terraform.aws.security.aws-cloudfront-insecure-tls.aws-insecure-cloudfront-distribution-tls-version",
    "yaml.github-actions.security.audit.unsafe-add-mask-workflow-command.unsafe-add-mask-workflow-command",
    "yaml.github-actions.security.secrets-inherit.secrets-inherit",
]


def code_scanning_input_default(name: str) -> str:
    """Return the default of one code-scanning.yml workflow_call input.

    Args:
        name: The input name.

    Returns:
        The input's default value.
    """
    workflow = parse((WORKFLOWS / "code-scanning.yml").read_text(encoding="utf-8"))
    on = workflow[True] if True in workflow else workflow["on"]
    assert isinstance(on, dict)
    default = on["workflow_call"]["inputs"][name]["default"]
    assert isinstance(default, str)
    return default


def semgrep_arguments(tmp_path: Path, exclude_rules: str) -> list[str]:
    """Run the Run Semgrep step against a stub semgrep and return its arguments.

    Args:
        tmp_path: A scratch directory for the stub and the scan root.
        exclude_rules: The value semgrep-exclude-rules resolved to.

    Returns:
        The arguments the step passed to semgrep, one per entry.
    """
    stub = tmp_path / "semgrep"
    stub.write_text('#!/bin/bash\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    stub.chmod(0o755)
    caller = tmp_path / "caller"
    caller.mkdir()
    result = run_step_script(
        tmp_path,
        "code-scanning.yml",
        "semgrep",
        "Run Semgrep",
        {
            "SEMGREP_CONFIGS": "p/ci p/terraform",
            "SEMGREP_EXCLUDE_RULES": exclude_rules,
            "RUNNER_TEMP": str(tmp_path),
        },
        cwd=caller,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def excluded_rules(arguments: list[str]) -> list[str]:
    """Collect the rule IDs passed with --exclude-rule.

    Args:
        arguments: The semgrep arguments in order.

    Returns:
        Each value that follows an --exclude-rule flag.
    """
    return [arguments[index + 1] for index, value in enumerate(arguments[:-1]) if value == "--exclude-rule"]


def test_semgrep_excludes_the_noisy_rules_by_default() -> None:
    """The default exclude list is exactly the rules SEC judged noise."""
    assert code_scanning_input_default("semgrep-exclude-rules").split() == NOISY_SEMGREP_RULES


def test_semgrep_passes_each_excluded_rule_to_the_scan(tmp_path: Path) -> None:
    """Every default rule reaches semgrep scan as its own --exclude-rule."""
    arguments = semgrep_arguments(tmp_path, code_scanning_input_default("semgrep-exclude-rules"))
    assert arguments[0] == "scan"
    assert excluded_rules(arguments) == NOISY_SEMGREP_RULES
    assert arguments[-1] == "."


def test_semgrep_runs_every_rule_when_the_exclude_list_is_empty(tmp_path: Path) -> None:
    """An empty semgrep-exclude-rules passes no --exclude-rule and keeps the configs."""
    arguments = semgrep_arguments(tmp_path, "")
    assert excluded_rules(arguments) == []
    assert "--exclude-rule" not in arguments
    assert arguments.count("--config") == 3


def test_semgrep_always_runs_the_org_rules(tmp_path: Path) -> None:
    """The estate's own rules from the tooling checkout run before the caller's configs."""
    arguments = semgrep_arguments(tmp_path, "")
    assert arguments[2:4] == ["--config", str(tmp_path / "semgrep-tools" / "rules")]
    assert arguments[4:8] == ["--config", "p/ci", "--config", "p/terraform"]


@pytest.mark.parametrize("path", [ROOT / "templates" / "dependabot.yml", ROOT / ".github" / "dependabot.yml"])
def test_dependabot_cooldown_is_at_least_seven_days(path: Path) -> None:
    """Every Dependabot entry waits seven days, which the cooldown rule and PLAT-555 require."""
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    updates = config["updates"]
    assert updates
    for update in updates:
        assert update["cooldown"]["default-days"] >= 7, update["package-ecosystem"]


def e2e_suite_steps() -> list[dict[str, object]]:
    """Return the steps of e2e.yml's suite job in order.

    Returns:
        Each step mapping of the e2e job.
    """
    return load_steps(workflow_jobs("e2e.yml")["e2e"])


def e2e_suite_step(name: str) -> dict[str, object]:
    """Return one step of e2e.yml's suite job by its name.

    Args:
        name: The step's name.

    Returns:
        The step mapping.
    """
    matches = [step for step in e2e_suite_steps() if step.get("name") == name]
    assert len(matches) == 1, f"e2e.yml has no single step named {name!r}"
    return matches[0]


def e2e_step_index(name: str) -> int:
    """Return the position of a named step in e2e.yml's suite job.

    Args:
        name: The step's name.

    Returns:
        The step's zero-based index.
    """
    names = [step.get("name") for step in e2e_suite_steps()]
    assert name in names, f"e2e.yml has no step named {name!r}"
    return names.index(name)


def run_e2e_step(
    tmp_path: Path, name: str, values: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run one of e2e.yml's suite job run scripts under bash.

    Args:
        tmp_path: A scratch directory for the GITHUB_ENV file and the working directory.
        name: The step's name.
        values: The step's environment on top of the runner's.

    Returns:
        The completed process and what the script wrote to GITHUB_ENV.
    """
    script = e2e_suite_step(name)["run"]
    assert isinstance(script, str)
    github_env = tmp_path / "github_env"
    github_env.write_text("", encoding="utf-8")
    environment = {**os.environ, **values, "GITHUB_ENV": str(github_env)}
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", "-e", "-c", script],
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, github_env.read_text(encoding="utf-8")


E2E_RESOLVED = {
    "E2E_API_BASE_URL": "https://api.staging.example.com",
    "E2E_WEB_BASE_URL": "https://staging.example.com",
    "ROLE_TO_ASSUME": "arn:aws:iam::111111111111:role/e2e",
    "E2E_USER_EMAIL": "e2e@example.com",
    "E2E_ENVIRONMENT": "staging",
    "E2E_READ_ONLY": "false",
}
PRE_SUITE_EXPORT = 'echo "::add-mask::rotated"; echo "E2E_USER_PASSWORD=rotated" >> "$GITHUB_ENV"'


def test_e2e_pre_suite_command_defaults_to_empty() -> None:
    """Existing callers pass no pre-suite-command, so the hook is off unless asked for."""
    triggers = parse((WORKFLOWS / "e2e.yml").read_text(encoding="utf-8"))[True]
    assert isinstance(triggers, dict)
    spec = triggers["workflow_call"]["inputs"]["pre-suite-command"]
    assert spec["type"] == "string"
    assert spec["required"] is False
    assert spec["default"] == ""


def test_e2e_pre_suite_runs_in_the_suite_job_between_install_and_pytest() -> None:
    """The hook runs after the role and install, then its result is checked, then pytest."""
    pre_suite = e2e_step_index("Run the pre-suite command")
    assert e2e_step_index("Configure AWS credentials") < pre_suite
    assert e2e_step_index("Install the e2e dependency group") < pre_suite
    assert e2e_step_index("Activate the project environment") < pre_suite
    assert pre_suite < e2e_step_index("Check the pre-suite command resolved the e2e user")
    assert e2e_step_index("Check the pre-suite command resolved the e2e user") < e2e_step_index("Run the suite")


def test_e2e_pre_suite_command_reaches_the_shell_only_through_env() -> None:
    """The caller's command is never interpolated into run:, only read from the step env."""
    step = e2e_suite_step("Run the pre-suite command")
    assert "${{" not in str(step["run"])
    assert step["env"] == {"PRE_SUITE_COMMAND": "${{ inputs.pre-suite-command }}"}
    assert "inputs.pre-suite-command != ''" in str(step["if"])
    assert "inputs.pre-suite-command != ''" in str(
        e2e_suite_step("Check the pre-suite command resolved the e2e user")["if"]
    )


def test_e2e_suite_job_permissions_are_unchanged() -> None:
    """The hook adds no permission to the suite job."""
    assert workflow_jobs("e2e.yml")["e2e"]["permissions"] == {
        "contents": "read",
        "actions": "read",
        "id-token": "write",
        "checks": "write",
    }


def test_e2e_pre_suite_command_exports_into_the_suite_environment(tmp_path: Path) -> None:
    """A command writing to GITHUB_ENV runs in working-directory and hands the value on."""
    result, exported = run_e2e_step(
        tmp_path, "Run the pre-suite command", {"PRE_SUITE_COMMAND": PRE_SUITE_EXPORT + '; pwd > where'}
    )
    assert result.returncode == 0, result.stderr
    assert "::add-mask::rotated" in result.stdout
    assert exported == "E2E_USER_PASSWORD=rotated\n"
    assert (tmp_path / "where").read_text(encoding="utf-8").strip() == str(tmp_path.resolve())


def test_e2e_required_values_still_demand_the_password_without_a_hook(tmp_path: Path) -> None:
    """With no pre-suite-command, an empty password fails before anything runs, as before."""
    values = {**E2E_RESOLVED, "E2E_USER_PASSWORD": "", "PRE_SUITE_COMMAND": ""}
    result, _ = run_e2e_step(tmp_path, "Check every required value resolved", values)
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert "E2E_USER_PASSWORD" in result.stdout


def test_e2e_required_values_defer_the_password_to_the_hook(tmp_path: Path) -> None:
    """With a pre-suite-command, an empty password is not a failure on entry."""
    values = {**E2E_RESOLVED, "E2E_USER_PASSWORD": "", "PRE_SUITE_COMMAND": PRE_SUITE_EXPORT}
    result, _ = run_e2e_step(tmp_path, "Check every required value resolved", values)
    assert result.returncode == 0, result.stdout
    assert "::error::" not in result.stdout


def test_e2e_required_values_still_demand_the_email_with_a_hook(tmp_path: Path) -> None:
    """The hook relaxes only the password; every other required value is still checked."""
    values = {
        **E2E_RESOLVED,
        "E2E_USER_EMAIL": "",
        "E2E_USER_PASSWORD": "",
        "PRE_SUITE_COMMAND": PRE_SUITE_EXPORT,
    }
    result, _ = run_e2e_step(tmp_path, "Check every required value resolved", values)
    assert result.returncode != 0
    assert "environment: E2E_USER_EMAIL. Set them" in result.stdout


@pytest.mark.parametrize("hook", ["", PRE_SUITE_EXPORT], ids=["no-hook", "hook"])
@pytest.mark.parametrize(
    ("minting", "passes"), [("true", True), ("false", False), ("", False)], ids=["minting", "not-minting", "unset"]
)
def test_e2e_required_values_drop_the_durable_user_only_when_minting(
    tmp_path: Path, hook: str, minting: str, *, passes: bool
) -> None:
    """A full run that can mint creates its own user, so only a run that cannot needs the durable one."""
    values = {
        **E2E_RESOLVED,
        "E2E_USER_EMAIL": "",
        "E2E_USER_PASSWORD": "",
        "E2E_MINT_ENABLED": minting,
        "PRE_SUITE_COMMAND": hook,
    }
    result, _ = run_e2e_step(tmp_path, "Check every required value resolved", values)
    assert (result.returncode == 0) is passes, result.stdout
    assert ("E2E_USER_EMAIL" in result.stdout) is not passes


def test_e2e_minting_still_demands_every_other_value(tmp_path: Path) -> None:
    """Minting lifts the durable user alone, so a missing API URL still fails the step."""
    values = {**E2E_RESOLVED, "E2E_API_BASE_URL": "", "E2E_MINT_ENABLED": "true", "PRE_SUITE_COMMAND": ""}
    result, _ = run_e2e_step(tmp_path, "Check every required value resolved", values)
    assert result.returncode != 0
    assert "environment: E2E_API_BASE_URL. Set them" in result.stdout


@pytest.mark.parametrize(
    ("values", "passes"),
    [
        ({"E2E_USER_PASSWORD": "rotated"}, True),
        ({"E2E_USER_PASSWORD": ""}, False),
        ({"E2E_USER_PASSWORD": "", "E2E_READ_ONLY": "true"}, True),
        ({"E2E_USER_PASSWORD": "", "E2E_MINT_ENABLED": "true"}, True),
        ({"E2E_USER_PASSWORD": "", "E2E_MINT_ENABLED": "false"}, False),
    ],
    ids=["exported", "still-empty", "read-only", "minting", "not-minting"],
)
def test_e2e_password_is_checked_after_the_hook(
    tmp_path: Path, values: dict[str, str], *, passes: bool
) -> None:
    """A full run whose hook left the password empty fails before pytest starts."""
    result, _ = run_e2e_step(
        tmp_path, "Check the pre-suite command resolved the e2e user", {**E2E_RESOLVED, **values}
    )
    assert (result.returncode == 0) is passes, result.stdout
    assert ("::error::" in result.stdout) is not passes


def test_e2e_check_run_names_a_failed_pre_suite_command() -> None:
    """The published check says the hook failed rather than leaving only a missing report."""
    step = e2e_suite_step("Publish the check run")
    environment = step["env"]
    assert isinstance(environment, dict)
    assert environment["PRE_SUITE_OUTCOME"] == "${{ steps.pre-suite.outcome }}"
    assert "PRE_SUITE_OUTCOME" in str(step["with"])


SPA_FINGERPRINT_STEP = "Decide whether this build is already deployed"
SPA_RECORD_STEP = "Record the deployed fingerprint"
SPA_FINGERPRINT_ENV = {
    "SKIP_UNCHANGED": "true",
    "FINGERPRINT_PATHS": "",
    "WORKING_DIRECTORY": "frontend",
    "CACHE_DEPENDENCY_PATH": "",
    "BUILD_ENV_JSON": '{"VITE_API_BASE_URL": "https://api.staging.example.dev"}',
    "S3_BUCKET": "site",
    "S3_PREFIX": "",
    "NODE_VERSION": "22",
    "PACKAGE_MANAGER": "npm",
    "INSTALL_COMMAND": "",
    "BUILD_COMMAND": "npm run build",
    "OUTPUT_DIR": "dist",
    "IMMUTABLE_GLOBS": "assets/*",
}


def spa_deploy_steps() -> list[dict[str, object]]:
    """Return spa-deploy.yml's deploy job steps in order.

    Returns:
        The step mappings.
    """
    return load_steps(workflow_jobs("spa-deploy.yml")["deploy"])


def spa_caller_repository(tmp_path: Path) -> Path:
    """Create a committed repository holding a frontend and a shared package.

    Args:
        tmp_path: The directory to create the repository under.

    Returns:
        The repository root.
    """
    repository = tmp_path / "repo"
    for relative in ("frontend/src/main.ts", "packages/ui/index.ts", "package-lock.json"):
        target = repository / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{relative}\n", encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    subprocess.run(["git", "-C", str(repository), "add", "-A"], check=True)
    subprocess.run([*git, "-C", str(repository), "commit", "-q", "-m", "init"], check=True)
    return repository


def run_spa_fingerprint(
    tmp_path: Path, repository: Path, deployed: list[str] | None = None, **env: str
) -> tuple[subprocess.CompletedProcess[str], dict[str, str], list[str]]:
    """Run spa-deploy's fingerprint step against a stub aws listing deployed markers.

    Args:
        tmp_path: A scratch directory for the stub aws, its record and the outputs file.
        repository: The checked out caller repository the step runs in.
        deployed: Marker keys the stub lists in the bucket. None makes the listing fail.
        **env: Step environment values to set over SPA_FINGERPRINT_ENV.

    Returns:
        The completed process, the step outputs, and every aws call's arguments.
    """
    record = tmp_path / "aws-calls"
    listing = tmp_path / "aws-listing"
    if deployed is None:
        body = "exit 254\n"
    else:
        listing.write_text(json.dumps(deployed or None), encoding="utf-8")
        body = f'cat "{listing}"\n'
    stub = tmp_path / "aws"
    stub.write_text(f'#!/bin/bash\necho "$*" >> "{record}"\n{body}', encoding="utf-8")
    stub.chmod(0o755)
    output_file = tmp_path / "github-output"
    output_file.write_text("", encoding="utf-8")
    result = run_step_script(
        tmp_path,
        "spa-deploy.yml",
        "deploy",
        SPA_FINGERPRINT_STEP,
        {**SPA_FINGERPRINT_ENV, **env, "GITHUB_OUTPUT": str(output_file)},
        cwd=repository,
    )
    outputs: dict[str, str] = {}
    lines = output_file.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        if "<<ghadelim_" in line:
            name = line.split("<<", 1)[0]
            outputs[name] = lines[index + 1]
    calls = record.read_text(encoding="utf-8").splitlines() if record.exists() else []
    return result, outputs, calls


def test_spa_deploy_skip_unchanged_inputs_default_off() -> None:
    """skip-unchanged and fingerprint-paths exist and leave existing callers deploying every run."""
    inputs = parse((WORKFLOWS / "spa-deploy.yml").read_text(encoding="utf-8"))[True]["workflow_call"]["inputs"]
    assert inputs["skip-unchanged"]["type"] == "boolean"
    assert inputs["skip-unchanged"]["default"] is False
    assert inputs["fingerprint-paths"]["default"] == ""
    assert not inputs["skip-unchanged"]["required"]
    assert not inputs["fingerprint-paths"]["required"]


def test_spa_fingerprint_off_deploys_without_calling_aws(tmp_path: Path) -> None:
    """With skip-unchanged off the step always deploys and never touches the bucket."""
    result, outputs, calls = run_spa_fingerprint(tmp_path, spa_caller_repository(tmp_path), [], SKIP_UNCHANGED="false")
    assert result.returncode == 0, result.stderr
    assert outputs == {"deploy": "true", "marker-key": ""}
    assert calls == []


def test_spa_fingerprint_deploys_a_build_the_bucket_lacks(tmp_path: Path) -> None:
    """A fingerprint missing from the bucket deploys, with its marker under the prefix."""
    result, outputs, calls = run_spa_fingerprint(tmp_path, spa_caller_repository(tmp_path), [], S3_PREFIX="/status/")
    assert result.returncode == 0, result.stderr
    assert outputs["deploy"] == "true"
    directory, _, digest = outputs["marker-key"].rpartition("/")
    assert directory == "status/.spa-deploy"
    assert len(digest) == 64
    assert calls == [
        "s3api list-objects-v2 --bucket site --prefix status/.spa-deploy/ --query Contents[].Key --output json"
    ]


def test_spa_fingerprint_skips_a_build_already_deployed(tmp_path: Path) -> None:
    """The same commit and build environment as the recorded marker deploys nothing."""
    repository = spa_caller_repository(tmp_path)
    _, first, _ = run_spa_fingerprint(tmp_path, repository, [])
    result, outputs, _ = run_spa_fingerprint(tmp_path, repository, [".spa-deploy/stale", first["marker-key"]])
    assert result.returncode == 0, result.stderr
    assert outputs == {"deploy": "false", "marker-key": first["marker-key"]}


def test_spa_fingerprint_rebuilds_when_a_build_variable_changes(tmp_path: Path) -> None:
    """A changed environment variable value, with no commit, yields a new marker and a deploy."""
    repository = spa_caller_repository(tmp_path)
    _, before, _ = run_spa_fingerprint(tmp_path, repository, [])
    result, after, _ = run_spa_fingerprint(
        tmp_path,
        repository,
        [before["marker-key"]],
        BUILD_ENV_JSON='{"VITE_API_BASE_URL": "https://api.staging.example.com"}',
    )
    assert result.returncode == 0, result.stderr
    assert after["deploy"] == "true"
    assert after["marker-key"] != before["marker-key"]


def test_spa_fingerprint_covers_only_the_named_paths(tmp_path: Path) -> None:
    """A commit outside fingerprint-paths keeps the marker; one inside a named path changes it."""
    repository = spa_caller_repository(tmp_path)
    paths = {"FINGERPRINT_PATHS": "frontend\n./packages/ui/\n"}
    _, before, _ = run_spa_fingerprint(tmp_path, repository, [], **paths)
    (repository / "README.md").write_text("docs\n", encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(repository)]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "docs"], check=True)
    _, unrelated, _ = run_spa_fingerprint(tmp_path, repository, [], **paths)
    assert unrelated["marker-key"] == before["marker-key"]
    (repository / "packages/ui/index.ts").write_text("changed\n", encoding="utf-8")
    subprocess.run([*git, "commit", "-q", "-am", "ui"], check=True)
    _, related, _ = run_spa_fingerprint(tmp_path, repository, [], **paths)
    assert related["marker-key"] != before["marker-key"]


def test_spa_fingerprint_deploys_when_the_bucket_cannot_be_listed(tmp_path: Path) -> None:
    """A failed listing never skips a deploy; it warns and deploys."""
    result, outputs, _ = run_spa_fingerprint(tmp_path, spa_caller_repository(tmp_path), None)
    assert result.returncode == 0, result.stderr
    assert outputs["deploy"] == "true"
    assert "::warning::" in result.stdout


def test_spa_fingerprint_fails_on_a_path_missing_from_the_commit(tmp_path: Path) -> None:
    """A fingerprint path that is not committed fails the step and names it."""
    result, _, _ = run_spa_fingerprint(tmp_path, spa_caller_repository(tmp_path), [], FINGERPRINT_PATHS="nope")
    assert result.returncode != 0
    assert "fingerprint path nope" in result.stdout


def test_spa_deploy_steps_after_the_fingerprint_run_only_on_a_deploy() -> None:
    """Every step after the fingerprint decision is gated on it, and the marker is written last."""
    steps = spa_deploy_steps()
    names = [step.get("name") for step in steps]
    start = names.index(SPA_FINGERPRINT_STEP)
    assert names.index("Log in to CodeArtifact for npm") < start < names.index("Install dependencies")
    for step in steps[start + 1 :]:
        assert "steps.fingerprint.outputs.deploy == 'true'" in str(step.get("if")), step.get("name")
    assert names[-1] == SPA_RECORD_STEP
    assert str(steps[-1]["if"]).endswith("&& inputs.skip-unchanged")


def test_spa_deploy_assumes_the_role_before_the_fingerprint_check_only_when_asked() -> None:
    """skip-unchanged moves the role assumption ahead of the check; without it the order is unchanged."""
    steps = {str(step.get("name")): str(step.get("if")) for step in spa_deploy_steps()}
    assert steps["Configure AWS credentials via OIDC before the install"].endswith(
        "(inputs.codeartifact-domain != '' || inputs.skip-unchanged)"
    )
    assert steps["Configure AWS credentials via OIDC"].endswith(
        "inputs.codeartifact-domain == '' && !inputs.skip-unchanged"
    )


ORG_SEMGREP_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "standards-org-semgrep"
ORG_SEMGREP_DETECT = "Find tracked Terraform files"
ORG_SEMGREP_SETUP = "Set up uv for the org Semgrep rules"
ORG_SEMGREP_INSTALL = "Install Semgrep from its lockfile"
ORG_SEMGREP_SCAN = "Run the org Semgrep rules on the Terraform files, report-only"
ORG_SEMGREP_REPORT = "Report the org Semgrep findings"
ORG_SEMGREP_SHARED_STEPS = (ORG_SEMGREP_DETECT, ORG_SEMGREP_INSTALL, ORG_SEMGREP_SCAN, ORG_SEMGREP_REPORT)
ORG_SEMGREP_PRESENT = "steps.terraform-files.outputs.present == 'true'"


def steps_by_name(job: dict[str, object]) -> dict[str, dict[str, object]]:
    """Index a job's steps by name.

    Args:
        job: One job mapping from a parsed workflow.

    Returns:
        Each named step keyed by its name.
    """
    return {str(step["name"]): step for step in load_steps(job) if "name" in step}


def standards_steps() -> dict[str, dict[str, object]]:
    """Return the steps of standards.yml's single job, by name.

    Returns:
        Each named step keyed by its name.
    """
    return steps_by_name(workflow_jobs("standards.yml")["standards"])


def test_standards_keeps_its_inputs_and_least_privilege() -> None:
    """The org Semgrep run adds no input and no permission to standards.yml."""
    workflow = parse((WORKFLOWS / "standards.yml").read_text(encoding="utf-8"))
    triggers = workflow[True]
    assert isinstance(triggers, dict)
    call = triggers["workflow_call"]
    assert isinstance(call, dict)
    inputs = call["inputs"]
    assert isinstance(inputs, dict)
    assert set(inputs) == {
        "allowlist",
        "tooling-ref",
        "workflow-lint",
        "trusted-owners",
        "zizmor-audits",
        "zizmor-enforce",
        "dependency-pins",
        "dependency-pins-allowlist",
    }
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow_jobs("standards.yml")["standards"]
    assert "permissions" not in job
    assert isinstance(job["timeout-minutes"], int)


def test_standards_runs_the_org_semgrep_rules_report_only_after_the_check() -> None:
    """Every org Semgrep step follows the standards check, never fails the job and is bounded."""
    steps = load_steps(workflow_jobs("standards.yml")["standards"])
    names = [str(step.get("name")) for step in steps]
    check = names.index("Check the code standards")
    semgrep_names = [ORG_SEMGREP_SETUP, ORG_SEMGREP_INSTALL, ORG_SEMGREP_SCAN, ORG_SEMGREP_REPORT]
    blocking = ["Lint workflows", "Check dependency pins"]
    assert names[check + 1 :] == [*blocking, ORG_SEMGREP_DETECT, *semgrep_names]
    for step in steps[check + 1 :]:
        assert str(step["if"]).startswith("${{ !cancelled()")
    for name in blocking:
        assert "continue-on-error" not in standards_steps()[name]
    for step in steps[names.index(ORG_SEMGREP_DETECT) + 1 :]:
        assert step["continue-on-error"] is True, step["name"]
        assert isinstance(step["timeout-minutes"], int), step["name"]
    by_name = standards_steps()
    for name in (ORG_SEMGREP_SETUP, ORG_SEMGREP_INSTALL):
        assert ORG_SEMGREP_PRESENT in str(by_name[name]["if"])
    assert "steps.org-semgrep-install.outcome == 'success'" in str(by_name[ORG_SEMGREP_SCAN]["if"])
    assert "steps.org-semgrep.outcome == 'success'" in str(by_name[ORG_SEMGREP_REPORT]["if"])
    assert "--fail-on none --annotate" in str(by_name[ORG_SEMGREP_REPORT]["run"])
    assert "--error" not in str(by_name[ORG_SEMGREP_SCAN]["run"])


def test_standards_installs_semgrep_pinned_from_the_tooling_checkout() -> None:
    """uv is SHA pinned and Semgrep installs with hashes from the tooling commit's lockfile."""
    steps = standards_steps()
    name, reference = str(steps[ORG_SEMGREP_SETUP]["uses"]).split("@", 1)
    assert name == "astral-sh/setup-uv"
    assert len(reference.split()[0]) == 40
    install = steps[ORG_SEMGREP_INSTALL]
    assert "--require-hashes" in str(install["run"])
    assert install["working-directory"] == "${{ runner.temp }}"
    environment = install["env"]
    assert isinstance(environment, dict)
    assert environment["UV_NO_CONFIG"] == "1"
    assert environment["REQUIREMENTS"] == (
        "${{ github.workspace }}/.standards-tooling/tools/semgrep/requirements.txt"
    )
    scan_environment = steps[ORG_SEMGREP_SCAN]["env"]
    assert isinstance(scan_environment, dict)
    assert scan_environment["SEMGREP_RULES"] == "${{ github.workspace }}/.standards-tooling/tools/semgrep/rules"
    assert scan_environment["SEMGREP_SEND_METRICS"] == "off"
    for step in load_steps(workflow_jobs("standards.yml")["standards"]):
        options = step.get("with")
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            assert isinstance(options, dict)
            assert options["persist-credentials"] is False


def run_terraform_detect(repository: Path, tmp_path: Path) -> str:
    """Run standards.yml's Terraform detection step in a repository.

    Args:
        repository: A git repository to run the step in.
        tmp_path: A scratch directory for the GITHUB_OUTPUT file.

    Returns:
        What the step wrote to GITHUB_OUTPUT.
    """
    script = standards_steps()[ORG_SEMGREP_DETECT]["run"]
    assert isinstance(script, str)
    github_output = tmp_path / "github_output"
    github_output.write_text("", encoding="utf-8")
    subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script],
        cwd=repository,
        env={**os.environ, "GITHUB_OUTPUT": str(github_output)},
        check=True,
    )
    return github_output.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"modules/org/main.tf": "", "README.md": ""}, "present=true\n"),
        ({"main.tf": ""}, "present=true\n"),
        ({"app.py": "", "main.tf.json": ""}, "present=false\n"),
    ],
)
def test_standards_runs_the_org_semgrep_rules_only_on_tracked_terraform(
    tmp_path: Path, files: dict[str, str], expected: str
) -> None:
    """Only a repository that tracks a *.tf file, at any depth, pays for the Semgrep run."""
    repository = tmp_path / "caller"
    for relative, content in files.items():
        path = repository / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (repository / "untracked.tf").write_text("", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    tracked = [relative for relative in files]
    subprocess.run(["git", "-C", str(repository), "add", "--", *tracked], check=True)
    assert run_terraform_detect(repository, tmp_path) == expected


def test_ci_proves_the_standards_org_semgrep_run_on_its_fixtures() -> None:
    """CI runs standards.yml's own step scripts on a finding and a clean caller fixture."""
    jobs = workflow_jobs("ci.yml")
    job = jobs["standards-org-semgrep"]
    strategy = job["strategy"]
    assert isinstance(strategy, dict)
    assert strategy["matrix"] == {
        "include": [
            {"fixture": "finding", "expected-findings": 1},
            {"fixture": "clean", "expected-findings": 0},
        ]
    }
    finding = (ORG_SEMGREP_FIXTURES / "finding" / "main.tf").read_text(encoding="utf-8")
    assert 'resource "google_organization_iam_binding"' in finding
    clean = (ORG_SEMGREP_FIXTURES / "clean" / "main.tf").read_text(encoding="utf-8")
    assert "google_organization_iam_binding" not in clean
    assert "google_organization_iam_policy" not in clean
    ci_steps = steps_by_name(job)
    shared = standards_steps()
    for name in ORG_SEMGREP_SHARED_STEPS:
        assert ci_steps[name]["run"] == shared[name]["run"], name
        assert "continue-on-error" not in ci_steps[name], name
    assert "Expect the fixture's findings as annotations" in ci_steps
    gate = jobs["all-checks-passed"]
    needs = gate["needs"]
    assert isinstance(needs, list)
    assert "standards-org-semgrep" in needs
