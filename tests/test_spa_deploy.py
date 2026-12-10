"""Behaviour of spa-deploy.yml's environment resolution and its resolve step."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "spa-deploy.yml"
TOKEN = re.compile(r"\s*(\(|\)|&&|\|\||==|!=|'[^']*'|[A-Za-z_][A-Za-z0-9_.-]*)")
Value = str | bool


def load_workflow() -> dict[str, object]:
    """Parse spa-deploy.yml.

    Returns:
        The parsed workflow document.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def deploy_job() -> dict[str, object]:
    """Return the deploy job mapping.

    Returns:
        The deploy job.
    """
    jobs = load_workflow()["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["deploy"]
    assert isinstance(job, dict)
    return job


def deploy_steps() -> list[dict[str, object]]:
    """Return the deploy job's steps.

    Returns:
        The step mappings in order.
    """
    steps = deploy_job()["steps"]
    assert isinstance(steps, list)
    return [step for step in steps if isinstance(step, dict)]


def resolve_step() -> dict[str, object]:
    """Return the step that resolves the deploy target.

    Returns:
        The step whose id is resolve.
    """
    return next(step for step in deploy_steps() if step.get("id") == "resolve")


def workflow_inputs() -> dict[str, dict[str, object]]:
    """Return the workflow_call inputs.

    Returns:
        A mapping of input name to its declaration.
    """
    triggers = load_workflow()[True]
    assert isinstance(triggers, dict)
    inputs = triggers["workflow_call"]["inputs"]
    assert isinstance(inputs, dict)
    return inputs


@dataclass
class Expression:
    """A minimal evaluator for the GitHub expression subset the job's environment uses.

    Attributes:
        context: Dotted names such as inputs.s3-bucket mapped to their values.
        tokens: The remaining tokens.
    """

    context: dict[str, Value]
    tokens: list[str] = field(default_factory=list)

    def evaluate(self, source: str) -> Value:
        """Evaluate one `${{ }}` expression.

        Args:
            source: The expression, with or without the `${{ }}` wrapper.

        Returns:
            The value it evaluates to.
        """
        body = source.strip().removeprefix("${{").removesuffix("}}")
        self.tokens = TOKEN.findall(body)
        assert "".join(self.tokens) == re.sub(r"\s+", "", body)
        value = self.disjunction()
        assert not self.tokens
        return value

    def take(self) -> str:
        """Consume the next token.

        Returns:
            The token.
        """
        return self.tokens.pop(0)

    def disjunction(self) -> Value:
        """Evaluate `a || b`, returning the first truthy operand.

        Returns:
            The value.
        """
        value = self.conjunction()
        while self.tokens and self.tokens[0] == "||":
            self.take()
            right = self.conjunction()
            value = value or right
        return value

    def conjunction(self) -> Value:
        """Evaluate `a && b`, returning the first falsy operand.

        Returns:
            The value.
        """
        value = self.comparison()
        while self.tokens and self.tokens[0] == "&&":
            self.take()
            right = self.comparison()
            value = value and right
        return value

    def comparison(self) -> Value:
        """Evaluate `a == b` or `a != b`, case insensitively as GitHub does for strings.

        Returns:
            The value.
        """
        left = self.primary()
        if self.tokens and self.tokens[0] in {"==", "!="}:
            operator = self.take()
            right = self.primary()
            equal = str(left).lower() == str(right).lower()
            return equal if operator == "==" else not equal
        return left

    def primary(self) -> Value:
        """Evaluate a literal, a context name or a parenthesised expression.

        Returns:
            The value.
        """
        token = self.take()
        if token == "(":
            value = self.disjunction()
            assert self.take() == ")"
            return value
        if token.startswith("'"):
            return token[1:-1]
        return self.context[token]


def job_environment(ref: str, **overrides: str) -> Value:
    """Evaluate the deploy job's environment for a ref and a set of inputs.

    Args:
        ref: The branch the run is on.
        **overrides: Input values by name with underscores for hyphens.

    Returns:
        The environment name, or an empty string for none.
    """
    context: dict[str, Value] = {"github.ref_name": ref}
    for name, declaration in workflow_inputs().items():
        default = declaration.get("default", "")
        context[f"inputs.{name}"] = default if isinstance(default, str | bool) else ""
    for name, value in overrides.items():
        context[f"inputs.{name.replace('_', '-')}"] = value
    expression = deploy_job()["environment"]
    assert isinstance(expression, str)
    return Expression(context).evaluate(expression)


@pytest.mark.parametrize(
    ("ref", "overrides", "expected"),
    [
        ("main", {}, "production"),
        ("staging", {}, "staging"),
        ("release", {"production_branch": "release"}, "production"),
        ("main", {"production_environment": "prod"}, "prod"),
        ("main", {"environment": "production", "s3_bucket": "bucket"}, "production"),
        ("main", {"environment": "staging", "s3_bucket": "bucket"}, "staging"),
        ("main", {"s3_bucket": "bucket"}, ""),
        ("staging", {"environment": "custom"}, "custom"),
    ],
)
def test_job_environment(ref: str, overrides: dict[str, str], expected: str) -> None:
    """An explicit environment wins, an explicit bucket alone binds none, else the branch decides."""
    assert job_environment(ref, **overrides) == expected


def test_resolve_step_reports_the_job_environment() -> None:
    """The resolve step names the same environment the job binds to."""
    env = resolve_step()["env"]
    assert isinstance(env, dict)
    assert env["ENVIRONMENT"] == deploy_job()["environment"]


def test_every_later_step_is_gated_on_the_resolution() -> None:
    """Nothing runs after the resolve step unless it enabled the deploy."""
    steps = deploy_steps()
    assert steps[0].get("id") == "resolve"
    for step in steps[1:]:
        condition = step.get("if")
        assert isinstance(condition, str)
        assert condition.startswith("steps.resolve.outputs.enabled == 'true'"), step.get("name")


def test_legacy_callers_inputs_remain_and_nothing_new_is_required() -> None:
    """Every input today's callers pass still exists, and only aws-region is required."""
    inputs = workflow_inputs()
    legacy = {
        "environment",
        "node-version",
        "working-directory",
        "cache-dependency-path",
        "install-command",
        "build-env-json",
        "s3-bucket",
        "cloudfront-distribution-id",
        "invalidate-cloudfront",
        "aws-region",
        "concurrency-group",
        "codeartifact-domain",
        "codeartifact-repository",
        "codeartifact-namespace",
    }
    assert legacy <= set(inputs)
    required = {name for name, declaration in inputs.items() if declaration.get("required")}
    assert required == {"aws-region"}


def run_resolve(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    """Run the resolve step's script with the step's env defaults overridden.

    Args:
        tmp_path: A directory for the GITHUB_OUTPUT file.
        **env: Step environment variables to set.

    Returns:
        The finished process and the outputs it wrote.
    """
    base = {
        "ENVIRONMENT": "staging",
        "IS_PRODUCTION": "false",
        "S3_BUCKET_INPUT": "",
        "DISTRIBUTION_INPUT": "",
        "HAS_ROLE_SECRET": "false",
        "HAS_DOMAIN_OWNER_SECRET": "false",
        "BUCKET_VARIABLE": "FRONTEND_S3_BUCKET",
        "DISTRIBUTION_VARIABLE": "CLOUDFRONT_DISTRIBUTION_ID",
        "ROLE_ARN_VARIABLE": "AWS_DEPLOY_ROLE_ARN",
        "DOMAIN_OWNER_VARIABLE": "CODEARTIFACT_DOMAIN_OWNER",
        "STAGING_ENABLED_VARIABLE": "",
        "SKIP_UNCONFIGURED": "false",
        "BUILD_ENV_JSON": "{}",
        "BUILD_ENV_FROM_VARS": "{}",
        "VARS_JSON": "{}",
    }
    declared = resolve_step()["env"]
    assert isinstance(declared, dict)
    assert set(base) == set(declared)
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    script = resolve_step()["run"]
    assert isinstance(script, str)
    process = subprocess.run(
        ["bash", "-e", "-c", script],
        env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", **base, **env, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        check=False,
    )
    outputs: dict[str, str] = {}
    lines = output.read_text(encoding="utf-8").splitlines()
    while lines:
        name, delimiter = lines.pop(0).split("<<", 1)
        end = lines.index(delimiter)
        outputs[name] = "\n".join(lines[:end])
        lines = lines[end + 1 :]
    return process, outputs


STAGING_VARS = json.dumps(
    {
        "FRONTEND_S3_BUCKET": "site-staging",
        "CLOUDFRONT_DISTRIBUTION_ID": "E123",
        "AWS_DEPLOY_ROLE_ARN": "arn:aws:iam::111111111111:role/deploy",
        "CODEARTIFACT_DOMAIN_OWNER": "222222222222",
        "API_BASE_URL": "https://api.staging.example.com",
    }
)


def test_resolved_target_comes_from_the_environment_variables(tmp_path: Path) -> None:
    """With no bucket input, the bucket, distribution, role and owner come from vars."""
    process, outputs = run_resolve(tmp_path, VARS_JSON=STAGING_VARS)
    assert process.returncode == 0, process.stdout + process.stderr
    assert outputs["enabled"] == "true"
    assert outputs["s3-bucket"] == "site-staging"
    assert outputs["cloudfront-distribution-id"] == "E123"
    assert outputs["role-arn"] == "arn:aws:iam::111111111111:role/deploy"
    assert outputs["domain-owner"] == "222222222222"


def test_explicit_bucket_keeps_the_caller_target(tmp_path: Path) -> None:
    """A legacy caller's bucket, distribution and secrets win over every variable."""
    process, outputs = run_resolve(
        tmp_path,
        S3_BUCKET_INPUT="legacy-bucket",
        DISTRIBUTION_INPUT="",
        HAS_ROLE_SECRET="true",
        HAS_DOMAIN_OWNER_SECRET="true",
        VARS_JSON=STAGING_VARS,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert outputs["s3-bucket"] == "legacy-bucket"
    assert outputs["cloudfront-distribution-id"] == ""
    assert outputs["role-arn"] == ""
    assert outputs["domain-owner"] == ""


def test_custom_variable_names(tmp_path: Path) -> None:
    """A caller whose variables carry other names points the inputs at them."""
    process, outputs = run_resolve(
        tmp_path,
        BUCKET_VARIABLE="SITE_S3_BUCKET",
        DISTRIBUTION_VARIABLE="SITE_CLOUDFRONT_DISTRIBUTION_ID",
        VARS_JSON=json.dumps(
            {
                "SITE_S3_BUCKET": "site",
                "SITE_CLOUDFRONT_DISTRIBUTION_ID": "E9",
                "AWS_DEPLOY_ROLE_ARN": "arn:role",
            }
        ),
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert (outputs["s3-bucket"], outputs["cloudfront-distribution-id"]) == ("site", "E9")


def test_build_env_from_vars_with_suffix_and_override(tmp_path: Path) -> None:
    """Mapped variables get their suffix, unset ones are left out, and build-env-json wins."""
    process, outputs = run_resolve(
        tmp_path,
        VARS_JSON=STAGING_VARS,
        BUILD_ENV_FROM_VARS=json.dumps(
            {
                "VITE_API_BASE_URL": {"variable": "API_BASE_URL", "suffix": "/api/v1"},
                "VITE_BUCKET": "FRONTEND_S3_BUCKET",
                "VITE_REALTIME_URL": "REALTIME_URL",
            }
        ),
        BUILD_ENV_JSON=json.dumps({"VITE_BUCKET": "override", "VITE_MODE": "staging"}),
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert json.loads(outputs["build-env-json"]) == {
        "VITE_API_BASE_URL": "https://api.staging.example.com/api/v1",
        "VITE_BUCKET": "override",
        "VITE_MODE": "staging",
    }
    assert "vars.REALTIME_URL is not set" in process.stdout


def test_legacy_build_env_json_passes_through(tmp_path: Path) -> None:
    """A caller's build-env-json alone reaches the build unchanged."""
    legacy = {"VITE_API_URL": "https://api.example.com", "VITE_FLAG": "1"}
    process, outputs = run_resolve(
        tmp_path, S3_BUCKET_INPUT="bucket", HAS_ROLE_SECRET="true", BUILD_ENV_JSON=json.dumps(legacy)
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert json.loads(outputs["build-env-json"]) == legacy


@pytest.mark.parametrize(
    "mapping",
    ['{"VITE_X": {"name": "X"}}', '{"VITE_X": 3}', '["X"]', "not json", '{"VITE_X": ""}'],
)
def test_malformed_build_env_from_vars_fails(tmp_path: Path, mapping: str) -> None:
    """A mapping that is not names or variable objects stops the deploy."""
    process, _ = run_resolve(tmp_path, VARS_JSON=STAGING_VARS, BUILD_ENV_FROM_VARS=mapping)
    assert process.returncode == 1
    assert "::error::" in process.stdout


def test_staging_gate_skips_a_non_production_branch(tmp_path: Path) -> None:
    """A staging gate that is not 'true' disables the deploy without failing, even unconfigured."""
    process, outputs = run_resolve(tmp_path, STAGING_ENABLED_VARIABLE="STAGING_DEPLOY_ENABLED")
    assert process.returncode == 0, process.stdout + process.stderr
    assert outputs["enabled"] == "false"


def test_staging_gate_passes_when_true(tmp_path: Path) -> None:
    """A staging gate set to 'true' lets the deploy run."""
    variables = {**json.loads(STAGING_VARS), "STAGING_DEPLOY_ENABLED": "true"}
    process, outputs = run_resolve(
        tmp_path, STAGING_ENABLED_VARIABLE="STAGING_DEPLOY_ENABLED", VARS_JSON=json.dumps(variables)
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert outputs["enabled"] == "true"


def test_production_ignores_the_staging_gate(tmp_path: Path) -> None:
    """Production deploys whatever the staging gate says."""
    process, outputs = run_resolve(
        tmp_path,
        ENVIRONMENT="production",
        IS_PRODUCTION="true",
        STAGING_ENABLED_VARIABLE="STAGING_DEPLOY_ENABLED",
        VARS_JSON=STAGING_VARS,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert outputs["enabled"] == "true"


def test_unconfigured_environment_fails(tmp_path: Path) -> None:
    """A missing bucket and role fail the deploy and name both variables."""
    process, _ = run_resolve(tmp_path)
    assert process.returncode == 1
    assert "vars.FRONTEND_S3_BUCKET is not set on staging" in process.stdout
    assert "vars.AWS_DEPLOY_ROLE_ARN is not set on staging" in process.stdout


def test_unconfigured_environment_skips_when_asked(tmp_path: Path) -> None:
    """skip-unconfigured turns the failure into a warning and a skipped deploy."""
    process, outputs = run_resolve(tmp_path, SKIP_UNCONFIGURED="true")
    assert process.returncode == 0, process.stdout + process.stderr
    assert outputs["enabled"] == "false"
    assert "::warning::vars.FRONTEND_S3_BUCKET" in process.stdout


def named_step(name: str) -> dict[str, object]:
    """Return the deploy step with a given name.

    Args:
        name: The step's name.

    Returns:
        The step mapping.
    """
    return next(step for step in deploy_steps() if step.get("name") == name)


PRUNE_STEP = "Prune objects from earlier builds"


def run_prune(tmp_path: Path, **env: str) -> list[str]:
    """Run the prune step's script against a stub aws that records its arguments.

    Args:
        tmp_path: A directory for the stub and its record.
        **env: Step environment variables to set over the defaults.

    Returns:
        The arguments the script passed to aws, one per element.
    """
    base = {"S3_BUCKET": "site", "S3_PREFIX": "", "OUTPUT_DIR": "dist", "DELETE_EXCLUDE": ""}
    declared = named_step(PRUNE_STEP)["env"]
    assert isinstance(declared, dict)
    assert set(base) == set(declared)
    record = tmp_path / "aws-args"
    stub = tmp_path / "bin" / "aws"
    stub.parent.mkdir()
    stub.write_text(f'#!/bin/sh\nprintf "%s\\0" "$@" > "{record}"\n', encoding="utf-8")
    stub.chmod(0o755)
    script = named_step(PRUNE_STEP)["run"]
    assert isinstance(script, str)
    bash = shutil.which("bash")
    assert bash is not None
    process = subprocess.run(
        [bash, "-c", script],
        env={"PATH": f"{stub.parent}:/usr/bin:/bin", **base, **env},
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    return record.read_text(encoding="utf-8").split("\0")[:-1]


def test_delete_exclude_is_an_optional_input_defaulting_to_empty() -> None:
    """delete-exclude is declared, described, optional and empty by default."""
    declaration = workflow_inputs()["delete-exclude"]
    assert declaration["type"] == "string"
    assert declaration.get("required") is False
    assert declaration["default"] == ""
    description = declaration.get("description")
    assert isinstance(description, str)
    assert description


def test_only_the_prune_step_reads_delete_exclude() -> None:
    """The upload passes never see delete-exclude; the prune pass does."""
    readers = [step.get("name") for step in deploy_steps() if "inputs.delete-exclude" in yaml.safe_dump(step)]
    assert readers == [PRUNE_STEP]
    env = named_step(PRUNE_STEP)["env"]
    assert isinstance(env, dict)
    assert env["DELETE_EXCLUDE"] == "${{ inputs.delete-exclude }}"


def test_prune_without_excludes_is_unchanged(tmp_path: Path) -> None:
    """With no delete-exclude the prune pass runs exactly the command it always has."""
    assert run_prune(tmp_path) == ["s3", "sync", "dist/", "s3://site/", "--no-progress", "--delete"]


def test_prune_passes_each_glob_as_an_exclude(tmp_path: Path) -> None:
    """Each line becomes one exclude, spaces kept, blank lines dropped, under the prefix."""
    args = run_prune(tmp_path, S3_PREFIX="/status/", DELETE_EXCLUDE="pages/*\n\n  runtime data/*.json  \n")
    assert args == [
        "s3",
        "sync",
        "dist/",
        "s3://site/status/",
        "--no-progress",
        "--delete",
        "--exclude",
        "pages/*",
        "--exclude",
        "runtime data/*.json",
    ]
