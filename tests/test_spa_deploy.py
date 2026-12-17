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
        "ROLE_SECRET": "",
        "DOMAIN_OWNER_SECRET": "",
        "CODEARTIFACT_DOMAIN": "",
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


SECRET_ROLE = "arn:aws:iam::444444444444:role/legacy-deploy"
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
        ROLE_SECRET=SECRET_ROLE,
        DOMAIN_OWNER_SECRET="333333333333",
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
                "AWS_DEPLOY_ROLE_ARN": "arn:aws:iam::111111111111:role/deploy",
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
        tmp_path, S3_BUCKET_INPUT="bucket", ROLE_SECRET=SECRET_ROLE, BUILD_ENV_JSON=json.dumps(legacy)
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


@pytest.mark.parametrize(
    ("overrides", "variable"),
    [
        ({"AWS_DEPLOY_ROLE_ARN": "unpublished"}, "vars.AWS_DEPLOY_ROLE_ARN"),
        ({"FRONTEND_S3_BUCKET": "unpublished"}, "vars.FRONTEND_S3_BUCKET"),
        ({"CLOUDFRONT_DISTRIBUTION_ID": "unpublished"}, "vars.CLOUDFRONT_DISTRIBUTION_ID"),
    ],
)
def test_an_unpublished_variable_fails_naming_it(tmp_path: Path, overrides: dict[str, str], variable: str) -> None:
    """A variable Platform still holds as "unpublished" fails the deploy and names the variable."""
    variables = {**json.loads(STAGING_VARS), **overrides}
    process, _ = run_resolve(tmp_path, VARS_JSON=json.dumps(variables))
    assert process.returncode == 1
    assert f"::error::{variable} is unpublished on staging: apply the workspace, then re-run Platform." in process.stdout


@pytest.mark.parametrize(
    ("overrides", "source"),
    [
        ({"S3_BUCKET_INPUT": "unpublished", "ROLE_SECRET": SECRET_ROLE}, "s3-bucket"),
        ({"S3_BUCKET_INPUT": "site", "DISTRIBUTION_INPUT": "unpublished", "ROLE_SECRET": SECRET_ROLE}, "cloudfront-distribution-id"),
        ({"S3_BUCKET_INPUT": "site", "ROLE_SECRET": "unpublished"}, "the role-to-assume secret"),
    ],
)
def test_an_unpublished_caller_value_fails_naming_its_input(tmp_path: Path, overrides: dict[str, str], source: str) -> None:
    """A caller that forwards an unpublished variable through an input or secret gets that input named."""
    process, _ = run_resolve(tmp_path, VARS_JSON=STAGING_VARS, **overrides)
    assert process.returncode == 1
    assert f"::error::{source} is unpublished on staging" in process.stdout


def test_an_unpublished_domain_owner_fails_only_when_codeartifact_is_used(tmp_path: Path) -> None:
    """The domain owner is checked only when codeartifact-domain makes the deploy read it."""
    variables = json.dumps({**json.loads(STAGING_VARS), "CODEARTIFACT_DOMAIN_OWNER": "unpublished"})
    unused, _ = run_resolve(tmp_path, VARS_JSON=variables)
    assert unused.returncode == 0, unused.stdout + unused.stderr
    used, _ = run_resolve(tmp_path, VARS_JSON=variables, CODEARTIFACT_DOMAIN="webbpulse")
    assert used.returncode == 1
    assert "vars.CODEARTIFACT_DOMAIN_OWNER is unpublished on staging" in used.stdout


@pytest.mark.parametrize("role", ["deploy", "arn:aws:iam::1:role/deploy", "arn:aws:s3:::bucket"])
def test_a_role_that_is_not_an_arn_fails(tmp_path: Path, role: str) -> None:
    """A role value that is not an IAM role ARN fails before configure-aws-credentials sees it."""
    variables = json.dumps({**json.loads(STAGING_VARS), "AWS_DEPLOY_ROLE_ARN": role})
    process, _ = run_resolve(tmp_path, VARS_JSON=variables)
    assert process.returncode == 1
    assert "vars.AWS_DEPLOY_ROLE_ARN on staging is not an IAM role ARN" in process.stdout


@pytest.mark.parametrize(
    "role", ["arn:aws:iam::111111111111:role/deploy", "arn:aws-us-gov:iam::111111111111:role/path/to/deploy-role+x=y,z.@w"]
)
def test_a_role_arn_passes(tmp_path: Path, role: str) -> None:
    """Commercial and partitioned role ARNs, with a path and every allowed character, pass."""
    variables = json.dumps({**json.loads(STAGING_VARS), "AWS_DEPLOY_ROLE_ARN": role})
    process, outputs = run_resolve(tmp_path, VARS_JSON=variables)
    assert process.returncode == 0, process.stdout + process.stderr
    assert outputs["role-arn"] == role


def test_unpublished_values_are_ignored_when_the_staging_gate_is_off(tmp_path: Path) -> None:
    """A staging environment that is not deployed is never checked for unpublished values."""
    variables = json.dumps({"FRONTEND_S3_BUCKET": "unpublished", "AWS_DEPLOY_ROLE_ARN": "unpublished"})
    process, outputs = run_resolve(tmp_path, STAGING_ENABLED_VARIABLE="STAGING_DEPLOY_ENABLED", VARS_JSON=variables)
    assert process.returncode == 0, process.stdout + process.stderr
    assert outputs["enabled"] == "false"


def test_unpublished_values_skip_when_asked(tmp_path: Path) -> None:
    """skip-unconfigured turns an unpublished value into a warning and a skipped deploy."""
    variables = json.dumps({**json.loads(STAGING_VARS), "AWS_DEPLOY_ROLE_ARN": "unpublished"})
    process, outputs = run_resolve(tmp_path, VARS_JSON=variables, SKIP_UNCONFIGURED="true")
    assert process.returncode == 0, process.stdout + process.stderr
    assert outputs["enabled"] == "false"
    assert "::warning::vars.AWS_DEPLOY_ROLE_ARN is unpublished on staging" in process.stdout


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


MANIFEST_STEP = "Drop the bundle-budget manifest from the build output"


def run_manifest_drop(tmp_path: Path, output_dir: str) -> subprocess.CompletedProcess[str]:
    """Run the manifest drop step's script in a working directory.

    Args:
        tmp_path: The working directory the step runs in.
        output_dir: The build output directory, relative to tmp_path.

    Returns:
        The finished process.
    """
    declared = named_step(MANIFEST_STEP)["env"]
    assert isinstance(declared, dict)
    assert set(declared) == {"OUTPUT_DIR"}
    script = named_step(MANIFEST_STEP)["run"]
    assert isinstance(script, str)
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(
        [bash, "-c", script],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "OUTPUT_DIR": output_dir},
        capture_output=True,
        text=True,
        check=False,
    )


def test_manifest_drop_runs_after_the_build_and_before_every_upload() -> None:
    """The manifest is removed once the build wrote it and before any pass reads the output."""
    names = [step.get("name") for step in deploy_steps()]
    drop = names.index(MANIFEST_STEP)
    assert names.index("Build") < drop
    uploads = [index for index, step in enumerate(deploy_steps()) if "aws s3 " in str(step.get("run", ""))]
    assert uploads
    assert drop < min(uploads)
    step = named_step(MANIFEST_STEP)
    assert step["working-directory"] == "${{ inputs.working-directory }}"
    env = step["env"]
    assert isinstance(env, dict)
    assert env["OUTPUT_DIR"] == "${{ inputs.build-output-directory }}"


@pytest.mark.parametrize("output_dir", ["dist", "dist/"])
def test_a_built_manifest_is_not_deployed(tmp_path: Path, output_dir: str) -> None:
    """The .bundle-budget directory is deleted and the site files are left in place."""
    dist = tmp_path / "dist"
    (dist / ".bundle-budget").mkdir(parents=True)
    (dist / ".bundle-budget" / "manifest.json").write_text("{}", encoding="utf-8")
    (dist / "assets").mkdir()
    (dist / "assets" / "index-abc123.js").write_text("", encoding="utf-8")
    (dist / "index.html").write_text("", encoding="utf-8")
    process = run_manifest_drop(tmp_path, output_dir)
    assert process.returncode == 0, process.stdout + process.stderr
    assert not (dist / ".bundle-budget").exists()
    remaining = sorted(path.relative_to(dist).as_posix() for path in dist.rglob("*"))
    assert remaining == ["assets", "assets/index-abc123.js", "index.html"]


def test_a_build_without_a_manifest_is_untouched(tmp_path: Path) -> None:
    """A build output with no .bundle-budget directory passes through unchanged."""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("", encoding="utf-8")
    process = run_manifest_drop(tmp_path, "dist")
    assert process.returncode == 0, process.stdout + process.stderr
    assert [path.name for path in dist.iterdir()] == ["index.html"]
