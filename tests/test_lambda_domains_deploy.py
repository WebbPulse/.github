"""lambda-domains-deploy.yml's resolve-env step: the environment values it reads and checks."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "lambda-domains-deploy.yml"
ROLE = "arn:aws:iam::123456789012:role/app-production-deploy"
VARIABLES = {
    "AWS_DEPLOY_ROLE_ARN": ROLE,
    "CODEARTIFACT_DOMAIN_OWNER": "222222222222",
    "STAGING_DEPLOY_ENABLED": "true",
}


def resolve_step() -> dict[str, object]:
    """Return the resolve-env job's step that reads the environment values.

    Returns:
        The step whose id is values.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = document["jobs"]["resolve-env"]["steps"]
    return next(step for step in steps if step.get("id") == "values")


def run_resolve(tmp_path: Path, variables: dict[str, str], **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the resolve step's script against a set of environment variables.

    Args:
        tmp_path: A directory for the GITHUB_OUTPUT file.
        variables: The bound environment's variables, as the vars context.
        **env: Step environment variables to set over the defaults.

    Returns:
        The finished process and the output lines it wrote.
    """
    base = {
        "ENVIRONMENT": "production",
        "IS_PRODUCTION": "true",
        "ENV_SLUG_MAP": "{}",
        "ROLE_ARN_VARIABLE": "AWS_DEPLOY_ROLE_ARN",
        "BUILD_ENABLED_VARIABLE": "",
        "DEPLOY_ENABLED_VARIABLE": "",
        "STAGING_ENABLED_VARIABLE": "STAGING_DEPLOY_ENABLED",
        "DOMAIN_OWNER_VARIABLE": "CODEARTIFACT_DOMAIN_OWNER",
        "CODEARTIFACT_DOMAIN": "webbpulse",
        "DEPENDENCY_PACKAGE": "",
        "VARS_JSON": json.dumps(variables),
    }
    step = resolve_step()
    declared = step["env"]
    assert isinstance(declared, dict)
    assert set(base) == set(declared)
    script = step["run"]
    assert isinstance(script, str)
    bash = shutil.which("bash")
    python = shutil.which("python3")
    assert bash is not None
    assert python is not None
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    process = subprocess.run(  # noqa: S603
        [bash, "-c", script],
        env={"PATH": f"{Path(python).parent}:/usr/bin:/bin", **base, **env, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        check=False,
    )
    return process, output.read_text(encoding="utf-8").splitlines()


def test_a_configured_environment_resolves(tmp_path: Path) -> None:
    """A role ARN and domain owner resolve and are written out."""
    process, lines = run_resolve(tmp_path, VARIABLES)
    assert process.returncode == 0, process.stdout + process.stderr
    assert f"role-arn={ROLE}" in lines
    assert "enabled=true" in lines


@pytest.mark.parametrize("variable", ["AWS_DEPLOY_ROLE_ARN", "CODEARTIFACT_DOMAIN_OWNER"])
def test_an_unpublished_variable_fails_naming_it(tmp_path: Path, variable: str) -> None:
    """A variable Platform still holds as "unpublished" fails and names the variable."""
    process, _ = run_resolve(tmp_path, {**VARIABLES, variable: "unpublished"})
    assert process.returncode == 1
    assert f"::error::vars.{variable} is unpublished on production: apply the workspace, then re-run Platform." in process.stdout


def test_an_unpublished_domain_owner_is_ignored_without_codeartifact(tmp_path: Path) -> None:
    """The domain owner is not checked when codeartifact-domain is empty."""
    process, _ = run_resolve(tmp_path, {**VARIABLES, "CODEARTIFACT_DOMAIN_OWNER": "unpublished"}, CODEARTIFACT_DOMAIN="")
    assert process.returncode == 0, process.stdout + process.stderr


@pytest.mark.parametrize("role", ["deploy", "arn:aws:iam::1:role/deploy"])
def test_a_role_that_is_not_an_arn_fails(tmp_path: Path, role: str) -> None:
    """A role that is not an IAM role ARN fails before configure-aws-credentials sees it."""
    process, _ = run_resolve(tmp_path, {**VARIABLES, "AWS_DEPLOY_ROLE_ARN": role})
    assert process.returncode == 1
    assert "::error::vars.AWS_DEPLOY_ROLE_ARN on production is not an IAM role ARN" in process.stdout


def test_a_staging_run_that_builds_nothing_is_not_checked(tmp_path: Path) -> None:
    """A staging branch gated off never fails on an unpublished role."""
    variables = {**VARIABLES, "AWS_DEPLOY_ROLE_ARN": "unpublished", "STAGING_DEPLOY_ENABLED": "false"}
    process, lines = run_resolve(tmp_path, variables, ENVIRONMENT="staging", IS_PRODUCTION="false")
    assert process.returncode == 0, process.stdout + process.stderr
    assert "enabled=false" in lines
