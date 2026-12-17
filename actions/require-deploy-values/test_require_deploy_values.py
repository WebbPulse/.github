"""The require-deploy-values script, run with the environment its action.yml passes it."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "require_deploy_values.sh"
ROLE = "arn:aws:iam::123456789012:role/watchlamp-staging-deploy"


def run(**overrides: str) -> subprocess.CompletedProcess[str]:
    """Run the script with a valid staging role, replacing any environment values given.

    Args:
        **overrides: Environment values that replace the defaults.

    Returns:
        The completed process.
    """
    env = {
        "PATH": os.environ["PATH"],
        "DEPLOY_ENVIRONMENT": "staging",
        "DEPLOY_ROLE": ROLE,
        "DEPLOY_ROLE_NAME": "vars.AWS_DEPLOY_ROLE_ARN",
        "DEPLOY_VALUES": "",
    }
    env.update(overrides)
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def errors(result: subprocess.CompletedProcess[str]) -> list[str]:
    """The error annotations a run printed, without their prefix.

    Args:
        result: The completed run.

    Returns:
        Each error message, in order.
    """
    prefix = "::error title=Deploy value::"
    return [
        line.removeprefix(prefix)
        for line in result.stdout.splitlines()
        if line.startswith(prefix)
    ]


@pytest.mark.parametrize(
    "role",
    [
        ROLE,
        "arn:aws-us-gov:iam::123456789012:role/deploy",
        "arn:aws:iam::123456789012:role/path/to/deploy",
    ],
)
def test_published_role_passes(role: str) -> None:
    """A role ARN in any partition, with or without a path, passes."""
    result = run(DEPLOY_ROLE=role)
    assert result.returncode == 0, result.stdout
    assert errors(result) == []


def test_unpublished_role_fails_naming_the_variable() -> None:
    """The placeholder fails with the message the reusable workflows use."""
    result = run(DEPLOY_ROLE="unpublished")
    assert result.returncode == 1
    assert errors(result) == [
        "vars.AWS_DEPLOY_ROLE_ARN is unpublished on staging: "
        "apply the workspace, then re-run Platform."
    ]


def test_empty_role_fails_as_not_set() -> None:
    """An unset variable fails naming it, instead of reaching configure-aws-credentials."""
    result = run(DEPLOY_ROLE="", DEPLOY_ENVIRONMENT="production")
    assert result.returncode == 1
    assert errors(result) == [
        "vars.AWS_DEPLOY_ROLE_ARN is not set on production: "
        "set it on the Environment, then re-run."
    ]


@pytest.mark.parametrize(
    "role",
    [
        "watchlamp-staging-deploy",
        "arn:role",
        "arn:aws:iam::1:role/deploy",
        "arn:aws:iam::123456789012:user/deploy",
        f" {ROLE}",
    ],
)
def test_malformed_role_fails(role: str) -> None:
    """A value that is not an IAM role ARN fails naming the variable."""
    result = run(DEPLOY_ROLE=role)
    assert result.returncode == 1
    assert errors(result) == [
        "vars.AWS_DEPLOY_ROLE_ARN on staging is not an IAM role ARN "
        "(arn:aws:iam::<account>:role/<name>)."
    ]


def test_role_name_is_named_in_the_error() -> None:
    """A caller reading the role from another variable sees that variable named."""
    result = run(DEPLOY_ROLE="unpublished", DEPLOY_ROLE_NAME="vars.PUBLISH_ROLE_ARN")
    assert errors(result)[0].startswith("vars.PUBLISH_ROLE_ARN is unpublished on staging")


def test_published_values_pass() -> None:
    """Set values, with blank lines, CRLF endings and padding around the name, pass."""
    values = (
        "\nvars.LAMBDA_ARTIFACT_BUCKET=webbpulse-lambda-artifacts-1-us-west-2\r\n"
        "  vars.API_BASE_URL = https://api.example.com/?a=b  \n\n"
    )
    result = run(DEPLOY_VALUES=values)
    assert result.returncode == 0, result.stdout
    assert errors(result) == []


def test_every_bad_value_is_reported_before_failing() -> None:
    """Each unpublished or empty value gets its own error, so one run shows them all."""
    values = (
        "vars.LAMBDA_ARTIFACT_BUCKET=unpublished\n"
        "vars.API_BASE_URL=https://api.example.com\n"
        "vars.FUNCTION_NAME=\n"
        "secrets.DEPLOY_TOKEN=   \n"
    )
    result = run(DEPLOY_ROLE="unpublished", DEPLOY_VALUES=values)
    assert result.returncode == 1
    assert errors(result) == [
        "vars.AWS_DEPLOY_ROLE_ARN is unpublished on staging: "
        "apply the workspace, then re-run Platform.",
        "vars.LAMBDA_ARTIFACT_BUCKET is unpublished on staging: "
        "apply the workspace, then re-run Platform.",
        "vars.FUNCTION_NAME is not set on staging: set it on the Environment, then re-run.",
        "secrets.DEPLOY_TOKEN is not set on staging: set it on the Environment, then re-run.",
    ]


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("vars.BUCKET", "values line 'vars.BUCKET' is not in name=value form."),
        ("=bucket", "values line '=bucket' has no name before the '='."),
    ],
)
def test_malformed_values_line_fails(line: str, message: str) -> None:
    """A values line the action cannot read fails rather than being skipped."""
    result = run(DEPLOY_VALUES=line)
    assert result.returncode == 1
    assert errors(result) == [message]


def test_empty_environment_fails() -> None:
    """Without the environment the messages cannot say where to fix the value."""
    result = run(DEPLOY_ENVIRONMENT="")
    assert result.returncode == 1
    assert "environment is empty" in result.stdout


def load_action() -> dict[str, object]:
    """Read the action definition.

    Returns:
        The parsed action.yml.
    """
    action = yaml.safe_load((HERE / "action.yml").read_text(encoding="utf-8"))
    assert isinstance(action, dict)
    return action


def test_inputs_and_requirements() -> None:
    """Environment and role are required; the role name and extra values default."""
    inputs = load_action()["inputs"]
    assert isinstance(inputs, dict)
    assert {name: spec["required"] for name, spec in inputs.items()} == {
        "environment": True,
        "role-to-assume": True,
        "role-to-assume-name": False,
        "values": False,
    }
    assert inputs["role-to-assume-name"]["default"] == "vars.AWS_DEPLOY_ROLE_ARN"
    assert inputs["values"]["default"] == ""


def test_action_passes_inputs_through_env() -> None:
    """Inputs reach the script through env, never interpolated into the shell."""
    action = load_action()
    runs = action["runs"]
    assert isinstance(runs, dict)
    (step,) = runs["steps"]
    assert step["run"] == 'bash "$REQUIRE_SCRIPT"'
    assert step["env"] == {
        "DEPLOY_ENVIRONMENT": "${{ inputs.environment }}",
        "DEPLOY_ROLE": "${{ inputs.role-to-assume }}",
        "DEPLOY_ROLE_NAME": "${{ inputs.role-to-assume-name }}",
        "DEPLOY_VALUES": "${{ inputs.values }}",
        "REQUIRE_SCRIPT": "${{ github.action_path }}/require_deploy_values.sh",
    }


def test_descriptions_hold_no_expressions() -> None:
    """The runner evaluates expressions in input descriptions, so none may carry one."""
    action = load_action()
    inputs = action["inputs"]
    assert isinstance(inputs, dict)
    descriptions = [action["description"]] + [
        spec["description"] for spec in inputs.values()
    ]
    assert all("${{" not in text for text in descriptions)


def test_reusable_workflows_use_the_same_role_pattern() -> None:
    """The action and the reusable deploy workflows accept exactly the same role ARNs."""
    script = SCRIPT.read_text(encoding="utf-8")
    pattern_line = next(
        line for line in script.splitlines() if line.startswith("ROLE_ARN_PATTERN=")
    )
    workflow = (
        HERE.parent.parent / ".github" / "workflows" / "lambda-api-deploy.yml"
    ).read_text(encoding="utf-8")
    assert pattern_line in {line.strip() for line in workflow.splitlines()}
