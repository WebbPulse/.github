"""PLAT-536: lambda-domains-deploy.yml's serial job chain stays short and its contract stays put."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from functools import cache
from pathlib import Path
from typing import cast

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "lambda-domains-deploy.yml"
DEPLOY_CHAIN_END = "smoke-domains"
MAX_SINGLE_DOMAIN_CHAIN = 5
MAX_MULTI_DOMAIN_CHAIN = 6
OUTPUTS = {
    "environment",
    "env-slug",
    "domains",
    "any",
    "reason",
    "base",
    "dependency-stamp",
    "function-image-map",
    "deployed-function-image-map",
    "missing-function-image-map",
    "created-function-image-map",
}
INPUTS = {
    "production-branch",
    "production-environment",
    "staging-environment",
    "build-enabled-variable",
    "deploy-enabled-variable",
    "staging-enabled-variable",
    "aws-region",
    "role-arn-variable",
    "working-directory",
    "dockerfile",
    "build-context",
    "platform",
    "ecr-repository-template",
    "function-name-template",
    "env-slug-map-json",
    "consumers-json",
    "smoke-exclude-suffix",
    "hyphenate-domain-names",
    "unattributed",
    "extra-full-paths",
    "deploy-workflow-file",
    "fresh-dependencies",
    "dependency-package",
    "dependency-package-format",
    "codeartifact-domain",
    "codeartifact-repository",
    "codeartifact-domain-owner-variable",
    "additional-ecr-registries",
    "warm-base-image",
    "skip-if-tag-exists",
    "publish-version",
    "run-smoke",
    "smoke-user-agent",
    "bootstrap-note",
    "concurrency-group",
    "plane-check-name",
    "plane-workspace-production",
    "plane-workspace-staging",
    "plane-wait-minutes-production",
    "plane-wait-minutes-staging",
    "plane-poll-seconds",
    "runs-on",
}
REQUIRED_INPUTS = {"aws-region", "ecr-repository-template", "function-name-template"}
CALLER_PERMISSIONS = {"contents", "actions", "id-token", "checks"}


@cache
def document() -> dict[str, object]:
    """Parse the workflow once.

    Returns:
        The parsed workflow document.
    """
    parsed = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return cast("dict[str, object]", parsed)


def jobs() -> dict[str, dict[str, object]]:
    """Return the workflow's jobs.

    Returns:
        Each job id mapped to its definition.
    """
    return cast("dict[str, dict[str, object]]", document()["jobs"])


def call() -> dict[str, dict[str, dict[str, object]]]:
    """Return the workflow_call trigger block.

    Returns:
        The workflow_call mapping with its inputs and outputs.
    """
    triggers = cast("dict[object, object]", document()[True])
    return cast("dict[str, dict[str, dict[str, object]]]", triggers["workflow_call"])


def needs(job: str) -> list[str]:
    """Return the jobs one job waits on.

    Args:
        job: The job id.

    Returns:
        The job ids in its needs, as a list.
    """
    value = jobs()[job].get("needs", [])
    return [value] if isinstance(value, str) else cast("list[str]", value)


def chain_length(job: str, skipped: frozenset[str]) -> int:
    """Count the jobs on the longest needs path that ends at one job.

    Args:
        job: The job the path ends at.
        skipped: Jobs whose condition is false on the run being modelled.

    Returns:
        How many jobs run one after another to reach the job, counting it.
    """
    upstream = [chain_length(parent, skipped) for parent in needs(job)]
    own = 0 if job in skipped else 1
    return own + max(upstream, default=0)


def step(job: str, step_id: str) -> dict[str, object]:
    """Return one step of a job by its id.

    Args:
        job: The job id.
        step_id: The step's id.

    Returns:
        The step definition.
    """
    steps = cast("list[dict[str, object]]", jobs()[job]["steps"])
    return next(entry for entry in steps if entry.get("id") == step_id)


def run_matrix(tmp_path: Path, domains: list[str]) -> dict[str, str]:
    """Run the resolve job's matrix step against a set of affected domains.

    Args:
        tmp_path: A directory for the GITHUB_OUTPUT file.
        domains: The affected domains as the action reports them.

    Returns:
        The outputs the step wrote, by name.
    """
    script = step("resolve-env", "matrix")["run"]
    assert isinstance(script, str)
    bash = shutil.which("bash")
    python = shutil.which("python3")
    assert bash is not None
    assert python is not None
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    process = subprocess.run(  # noqa: S603
        [bash, "-c", script],
        env={
            "PATH": f"{Path(python).parent}:/usr/bin:/bin",
            "DOMAINS": json.dumps(domains),
            "HYPHENATE": "true",
            "ECR_REPOSITORY_TEMPLATE": "app-{env-slug}/{domain}",
            "ENVIRONMENT": "production",
            "ENV_SLUG": "prod",
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    pairs = (line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    return dict(pairs)


def test_a_single_domain_deploy_runs_at_most_five_jobs_in_series() -> None:
    """One affected domain skips the warm up and reaches the smoke test in five jobs."""
    assert chain_length(DEPLOY_CHAIN_END, frozenset({"warm-base-image"})) <= MAX_SINGLE_DOMAIN_CHAIN


def test_a_multi_domain_deploy_runs_at_most_six_jobs_in_series() -> None:
    """Several affected domains keep the warm up and still reach the smoke test in six jobs."""
    assert chain_length(DEPLOY_CHAIN_END, frozenset()) <= MAX_MULTI_DOMAIN_CHAIN


@pytest.mark.parametrize("job", ["affected", "existing-functions"])
def test_the_pass_through_jobs_are_gone(job: str) -> None:
    """The jobs that only handed outputs along are folded into their neighbours."""
    assert job not in jobs()


def test_every_needs_reference_is_declared() -> None:
    """A job only reads the outputs or result of a job it waits on."""
    for job, definition in jobs().items():
        referenced = set(re.findall(r"needs\.([a-z0-9-]+)\.", yaml.safe_dump(definition)))
        assert referenced <= set(needs(job)), job


def test_the_workflow_outputs_are_unchanged_and_resolve() -> None:
    """Callers on @v3 read the same outputs, each from a job output that exists."""
    outputs = call()["outputs"]
    assert set(outputs) == OUTPUTS
    for name, output in outputs.items():
        match = re.fullmatch(r"\$\{\{ jobs\.([a-z0-9-]+)\.outputs\.([a-z0-9-]+) \}\}", str(output["value"]))
        assert match is not None, name
        job, key = match.groups()
        assert key in cast("dict[str, str]", jobs()[job]["outputs"]), name


def test_the_inputs_stay_backward_compatible() -> None:
    """No input was added, removed or made required."""
    inputs = call()["inputs"]
    assert set(inputs) == INPUTS
    assert {name for name, spec in inputs.items() if spec.get("required")} == REQUIRED_INPUTS


def test_no_job_asks_for_a_permission_callers_do_not_grant() -> None:
    """The merged jobs ask only for permissions the callers already grant."""
    for job, definition in jobs().items():
        permissions = cast("dict[str, str]", definition.get("permissions", {}))
        assert set(permissions) <= CALLER_PERMISSIONS, job


def test_the_warm_up_is_skipped_for_a_single_leg() -> None:
    """The warm up waits on the resolve job's leg count and skips one leg."""
    condition = str(jobs()["warm-base-image"]["if"])
    assert "needs.resolve-env.outputs.leg-count != '1'" in condition


@pytest.mark.parametrize(
    ("domains", "count"),
    [(["billing"], "1"), (["billing", "user_profiles"], "2")],
)
def test_the_resolve_job_counts_the_legs(tmp_path: Path, domains: list[str], count: str) -> None:
    """The matrix step writes the leg count the warm up condition reads."""
    outputs = run_matrix(tmp_path, domains)
    assert outputs["leg-count"] == count
    legs = json.loads(outputs["legs"])
    assert len(legs) == int(count)
    assert legs[-1]["repository"] == f"app-prod/{legs[-1]['domain']}"


def test_the_domain_resolution_steps_only_run_when_building_is_enabled() -> None:
    """A run whose build gate is off resolves the environment and nothing else."""
    for step_id in ("base", "affected", "matrix"):
        assert step("resolve-env", step_id)["if"] == "steps.values.outputs.enabled == 'true'"


def test_the_existence_filter_only_runs_when_deploying_is_enabled() -> None:
    """The image map job probes Lambda only on a deploy enabled run with a non-empty map."""
    condition = str(step("image-map", "filter")["if"])
    assert "needs.resolve-env.outputs.deploy-enabled == 'true'" in condition
    assert "steps.map.outputs.function-image-map != '{}'" in condition
