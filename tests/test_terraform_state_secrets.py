"""Behaviour of the state-secrets gate in terraform-lint.yml (SEC-56)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
POLICY = ROOT / "policies" / "terraform-state-secrets"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "terraform-state-secrets"
STEP = "Check Terraform for secret values stored in state"
REQUIRED_TYPES = (
    "aws_secretsmanager_secret_version",
    "aws_ssm_parameter",
    "random_password",
    "tls_private_key",
    "aws_iam_access_key",
    "github_actions_secret",
    "github_actions_environment_secret",
    "aws_db_instance",
    "azuread_application_password",
    "google_service_account_key",
    "aws_iam_user_login_profile",
    "aws_docdb_cluster",
    "aws_redshift_cluster",
    "aws_redshiftserverless_namespace",
    "aws_cognito_user",
    "aws_kms_ciphertext",
    "azurerm_key_vault_secret",
    "google_secret_manager_secret_version",
    "google_sql_user",
    "azuread_service_principal_password",
    "random_bytes",
    "cloudflare_api_token",
    "cloudflare_account_token",
    "aws_api_gateway_api_key",
    "aws_appsync_api_key",
    "aws_iam_service_specific_credential",
    "aws_cognito_user_pool_client",
    "webbpulse_variable",
    "aws_dynamodb_table_item",
    "aws_kms_secrets",
    "aws_ssm_parameters_by_path",
)

CONFTEST_STUB = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$CONFTEST_LOG"
for needle in ${CONFTEST_FAIL_ON:-}; do
  case "$*" in
    *"$needle"*)
      echo "::error file=$needle::state-secrets: a hit in $needle"
      exit 1
      ;;
  esac
done
exit 0
"""


def load(name: str) -> dict[object, object]:
    """Parse one workflow under .github/workflows.

    Args:
        name: The workflow file name.

    Returns:
        The parsed workflow.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def lint_job() -> dict[str, object]:
    """Return terraform-lint.yml's only job.

    Returns:
        The job mapping.
    """
    jobs = load("terraform-lint.yml")["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["terraform-lint"]
    assert isinstance(job, dict)
    return job


def lint_steps() -> list[dict[str, object]]:
    """Return the steps of the terraform-lint job.

    Returns:
        The step mappings in order.
    """
    steps = lint_job()["steps"]
    assert isinstance(steps, list)
    return [current for current in steps if isinstance(current, dict)]


def state_step() -> dict[str, object]:
    """Return the state-secrets step.

    Returns:
        The step mapping.
    """
    matches = [current for current in lint_steps() if current.get("name") == STEP]
    assert len(matches) == 1
    return matches[0]


def workflow_inputs() -> dict[str, dict[str, object]]:
    """Return terraform-lint.yml's workflow_call inputs.

    Returns:
        Each input's mapping, by name.
    """
    workflow = load("terraform-lint.yml")
    triggers = workflow[True] if True in workflow else workflow["on"]
    assert isinstance(triggers, dict)
    call = triggers["workflow_call"]
    assert isinstance(call, dict)
    inputs = call["inputs"]
    assert isinstance(inputs, dict)
    return inputs


def fixture_addresses(name: str) -> set[str]:
    """Return the resource and data addresses one fixture declares.

    Args:
        name: The fixture directory under tests/fixtures/terraform-state-secrets.

    Returns:
        Addresses such as aws_iam_access_key.ci or data.x.y.
    """
    text = (FIXTURES / name / "main.tf").read_text(encoding="utf-8")
    pattern = r'^(resource|data|ephemeral) "([a-z0-9_]+)" "([a-z0-9_]+)"'
    addresses: set[str] = set()
    for kind, type_, label in re.findall(pattern, text, flags=re.MULTILINE):
        prefix = "" if kind == "resource" else f"{kind}."
        addresses.add(f"{prefix}{type_}.{label}")
    return addresses


def exception_entries() -> list[dict[str, str]]:
    """Return the entries of the fixture exceptions file.

    Returns:
        Each entry's mapping.
    """
    document = yaml.safe_load(
        (FIXTURES / "exceptions.yaml").read_text(encoding="utf-8")
    )
    assert isinstance(document, dict)
    entries = document["policy_exceptions"]
    assert isinstance(entries, list)
    return entries


def test_state_secrets_warns_by_default() -> None:
    """The gate is a string input defaulting to warn, so no caller turns red."""
    state = workflow_inputs()["state-secrets"]
    assert state["type"] == "string"
    assert state["default"] == "warn"
    for mode in ("warn", "enforce", "off"):
        assert mode in str(state["description"])


def test_the_step_runs_unless_off_and_takes_inputs_through_env() -> None:
    """The step is gated on state-secrets alone and interpolates no input."""
    current = state_step()
    assert current["id"] == "state-secrets"
    assert current["if"] == "${{ !cancelled() && inputs.state-secrets != 'off' }}"
    assert "${{" not in str(current["run"])
    env = current["env"]
    assert isinstance(env, dict)
    assert env["STATE_SECRETS"] == "${{ inputs.state-secrets }}"
    assert env["POLICY_EXCEPTIONS"] == "${{ inputs.policy-exceptions }}"
    assert str(env["STATE_SECRETS_POLICY"]).endswith(
        "/.terraform-lint-tooling/policies/terraform-state-secrets"
    )


def test_the_step_follows_the_policy_gate_and_precedes_the_cache_save() -> None:
    """The gate runs after the policy gate and before the cache save."""
    names = [str(current.get("name")) for current in lint_steps()]
    assert (
        names.index("Install conftest")
        < names.index("Run the conftest policy checks")
        < names.index(STEP)
        < names.index("Save the Terraform provider cache")
    )


def test_the_concurrency_group_separates_state_secrets_modes() -> None:
    """Two calls that differ only in state-secrets do not cancel each other."""
    concurrency = load("terraform-lint.yml")["concurrency"]
    assert isinstance(concurrency, dict)
    assert "inputs.state-secrets" in str(concurrency["group"])


def test_the_rule_lives_outside_the_starter_set_with_unit_tests() -> None:
    """policy-checks' --all-namespaces run never evaluates state-secrets twice."""
    assert 'rule := "state-secrets"' in (POLICY / "state_secrets.rego").read_text(
        encoding="utf-8"
    )
    assert (POLICY / "state_secrets_test.rego").is_file()
    assert not list((ROOT / "policies" / "terraform").glob("state_secrets*.rego"))


@pytest.mark.parametrize("type_", REQUIRED_TYPES)
def test_every_required_type_is_covered_by_the_rule_and_the_fixture(
    type_: str,
) -> None:
    """Each type SEC-56 names is in the rule and in the violations fixture."""
    assert f'"{type_}"' in (POLICY / "state_secrets.rego").read_text(encoding="utf-8")
    types = {address.split(".")[-2] for address in fixture_addresses("violations")}
    assert type_ in types


def test_the_exceptions_fixture_allows_every_violation_with_a_reason() -> None:
    """Each fixture violation, and no more, has an exception with a reason."""
    entries = exception_entries()
    assert {entry["resource"] for entry in entries} == fixture_addresses("violations")
    for entry in entries:
        assert entry["rule"] == "state-secrets"
        assert entry["ticket"].strip()
        assert entry["reason"].strip()


def test_the_passing_fixture_uses_write_only_and_ephemeral_forms() -> None:
    """The passing fixture exercises the allowed forms the rule names."""
    text = (FIXTURES / "passes" / "main.tf").read_text(encoding="utf-8")
    for form in (
        "secret_string_wo",
        "value_wo",
        "master_password_wo",
        "encrypted_value",
        "manage_master_user_password",
        "public_key_data",
        "pgp_key",
        'ephemeral "random_password"',
        'ephemeral "tls_private_key"',
        'ephemeral "random_bytes"',
        "secret_data_wo",
        "generate_secret = false",
        "with_decryption = false",
    ):
        assert form in text


def test_ci_enforces_the_gate_and_tests_the_rule() -> None:
    """CI calls the workflow with enforce and runs the rule over both fixtures."""
    jobs = load("ci.yml")["jobs"]
    assert isinstance(jobs, dict)
    clean = jobs["terraform-policy-clean"]
    assert isinstance(clean, dict)
    assert clean["with"]["state-secrets"] == "enforce"
    rules = jobs["terraform-policy-rules"]
    assert isinstance(rules, dict)
    script = "\n".join(str(current.get("run", "")) for current in rules["steps"])
    verify = "conftest verify --no-color --policy policies/terraform-state-secrets"
    assert verify in script
    assert "--namespace terraform.state_secrets" in script
    assert '"$FIXTURES/passes/main.tf"' in script
    assert '"$FIXTURES/watchlamp-112/before/main.tf"' in script
    assert '"$FIXTURES/watchlamp-112/after/main.tf"' in script


def test_the_readme_documents_the_gate() -> None:
    """The terraform-lint section has the input row and the State secrets section."""
    text = (WORKFLOWS / "README.md").read_text(encoding="utf-8")
    assert "| `state-secrets` | `warn` |" in text
    assert "### State secrets" in text


@dataclass(frozen=True)
class StateRun:
    """The outcome of running the state-secrets step script against a stub conftest.

    Attributes:
        returncode: The script's exit status.
        stdout: What the script printed.
        calls: Each conftest invocation's arguments, joined by spaces.
        outputs: The key=value pairs written to GITHUB_OUTPUT.
    """

    returncode: int
    stdout: str
    calls: list[str]
    outputs: dict[str, str]


def make_tree(root: Path) -> None:
    """Lay out a caller repository with a root, modules and a dot directory.

    Args:
        root: The empty directory to fill.
    """
    for directory in ("terraform", "modules/a", ".hidden/x"):
        (root / directory).mkdir(parents=True)
        (root / directory / "main.tf").write_text("", encoding="utf-8")
    (root / "modules" / "empty").mkdir()


def run_state_step(
    root: Path,
    overrides: dict[str, str] | None = None,
    fail_on: str = "",
) -> StateRun:
    """Run the workflow's state-secrets step script with a stub conftest.

    Args:
        root: The caller repository, laid out by make_tree.
        overrides: Environment values replacing the defaults below.
        fail_on: Space separated substrings that make the stub conftest report a hit.

    Returns:
        The run's exit status, output, conftest calls and step outputs.
    """
    bin_directory = root.parent / "bin"
    bin_directory.mkdir(exist_ok=True)
    stub = bin_directory / "conftest"
    stub.write_text(CONFTEST_STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    log = root.parent / "conftest.log"
    log.write_text("", encoding="utf-8")
    output = root.parent / "output"
    output.write_text("", encoding="utf-8")
    environment = {
        "PATH": f"{bin_directory}{os.pathsep}{os.environ['PATH']}",
        "CONFTEST_LOG": str(log),
        "CONFTEST_FAIL_ON": fail_on,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(root.parent / "summary"),
        "STATE_SECRETS": "warn",
        "WORKING_DIRECTORIES": "terraform",
        "MODULE_DIRECTORIES": "modules/* .hidden/*",
        "POLICY_EXCEPTIONS": ".github/terraform-policy-exceptions.yaml",
        "STATE_SECRETS_POLICY": "/tooling/state",
        "STARTER_POLICIES": "/tooling/starter",
        "EXCEPTIONS_POLICY": "/tooling/exceptions",
        "EARLIER_FAILED_GATES": "",
    }
    environment.update(overrides or {})
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, "-c", str(state_step()["run"])],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    outputs = dict(
        line.split("=", 1)
        for line in output.read_text(encoding="utf-8").splitlines()
        if line
    )
    calls = [line for line in log.read_text(encoding="utf-8").splitlines() if line]
    return StateRun(result.returncode, result.stdout + result.stderr, calls, outputs)


def test_each_directory_is_tested_once_in_the_state_secrets_namespace(
    tmp_path: Path,
) -> None:
    """Globs expand to directories with .tf files; dot and empty ones are skipped."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    run = run_state_step(root, {"WORKING_DIRECTORIES": "terraform ./terraform"})
    assert run.returncode == 0, run.stdout
    flags = (
        "test --no-color --output github --parser hcl2 "
        "--namespace terraform.state_secrets "
        "--policy /tooling/state --policy /tooling/starter"
    )
    assert run.calls == [f"{flags} terraform/main.tf", f"{flags} modules/a/main.tf"]
    assert run.outputs == {"failed-gates": ""}


def test_the_repository_root_is_checked_when_named(tmp_path: Path) -> None:
    """A working directory of . is the repository root, not a dot directory."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    (root / "main.tf").write_text("", encoding="utf-8")
    run = run_state_step(
        root, {"WORKING_DIRECTORIES": ". ./", "MODULE_DIRECTORIES": ""}
    )
    assert run.returncode == 0, run.stdout
    assert [call.split()[-1] for call in run.calls] == ["./main.tf"]


def test_an_exceptions_file_is_checked_and_loaded_as_data(tmp_path: Path) -> None:
    """The exceptions file is validated, then passed to every directory's run."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    (root / ".github").mkdir()
    (root / ".github" / "terraform-policy-exceptions.yaml").write_text(
        "policy_exceptions: []\n", encoding="utf-8"
    )
    run = run_state_step(root, {"MODULE_DIRECTORIES": ""})
    assert run.returncode == 0, run.stdout
    exceptions = ".github/terraform-policy-exceptions.yaml"
    assert run.calls == [
        (
            "test --no-color --output github --parser yaml "
            "--policy /tooling/exceptions "
            f"--namespace terraform.policy_exceptions {exceptions}"
        ),
        (
            "test --no-color --output github --parser hcl2 "
            "--namespace terraform.state_secrets "
            f"--policy /tooling/state --policy /tooling/starter --data {exceptions} "
            "terraform/main.tf"
        ),
    ]


def test_warn_turns_hits_into_warnings_and_passes(tmp_path: Path) -> None:
    """In warn mode a hit is a warning annotation and the gate does not fail."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    run = run_state_step(
        root, {"EARLIER_FAILED_GATES": "tflint"}, fail_on="terraform/main.tf"
    )
    assert run.returncode == 0, run.stdout
    assert "::warning file=terraform/main.tf::state-secrets: a hit" in run.stdout
    assert "::error " not in run.stdout
    assert "set state-secrets: enforce" in run.stdout
    assert run.outputs == {"failed-gates": "tflint"}


def test_enforce_fails_the_gate_after_every_directory_runs(tmp_path: Path) -> None:
    """In enforce mode a hit is an error, the rest still run, and the gate is added."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    run = run_state_step(
        root,
        {"STATE_SECRETS": "enforce", "EARLIER_FAILED_GATES": "tflint"},
        fail_on="terraform/main.tf",
    )
    assert run.returncode == 1
    assert "::error file=terraform/main.tf::state-secrets: a hit" in run.stdout
    assert len(run.calls) == 2
    assert run.outputs == {"failed-gates": "tflint state-secrets"}


def test_enforce_passes_a_clean_repository(tmp_path: Path) -> None:
    """In enforce mode no hit means no failure."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    run = run_state_step(root, {"STATE_SECRETS": "enforce"})
    assert run.returncode == 0, run.stdout
    assert run.outputs == {"failed-gates": ""}


def test_an_invalid_exceptions_file_fails_only_when_enforcing(tmp_path: Path) -> None:
    """A bad exceptions file warns in warn mode and fails in enforce mode."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    (root / ".github").mkdir()
    (root / ".github" / "terraform-policy-exceptions.yaml").write_text(
        "policy_exceptions: []\n", encoding="utf-8"
    )
    warned = run_state_step(root, fail_on="--parser yaml")
    assert warned.returncode == 0, warned.stdout
    enforced = run_state_step(
        root, {"STATE_SECRETS": "enforce"}, fail_on="--parser yaml"
    )
    assert enforced.returncode == 1
    assert enforced.outputs == {"failed-gates": "state-secrets"}


def test_an_unknown_mode_fails_before_running_conftest(tmp_path: Path) -> None:
    """A mode other than enforce, warn or off is an error, not a silent pass."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    run = run_state_step(root, {"STATE_SECRETS": "strict"})
    assert run.returncode == 1
    assert 'state-secrets "strict" is not one of enforce, warn or off.' in run.stdout
    assert run.calls == []
    assert run.outputs == {"failed-gates": "state-secrets"}
