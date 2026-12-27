"""Behaviour of the opt-in conftest policy checks in terraform-lint.yml (PLAT-260)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOWS_README = WORKFLOWS / "README.md"
POLICIES = ROOT / "policies"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "terraform-policy"
INSTALL_STEP = "Install conftest"
POLICY_STEP = "Run the conftest policy checks"
STARTER_RULES = (
    "s3-public-acl",
    "iam-wildcard-action",
    "ec2-instance",
    "variable-type-description",
)
LINUX_X86_64_SHA256 = "c3f6b2a753bd56e377a1e51a95ae3e057f926f2e9139f7d5b5dfbbaf810f7985"
LINUX_ARM64_SHA256 = "218c682e110ae7e826dc14a746a6f9b43eb782643dbe730b771fd305634e3f47"

CONFTEST_STUB = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$CONFTEST_LOG"
for needle in ${CONFTEST_FAIL_ON:-}; do
  case "$*" in
    *"$needle"*) exit 1 ;;
  esac
done
exit 0
"""


def load(name: str) -> dict[str, object]:
    """Parse one workflow under .github/workflows.

    Args:
        name: The workflow file name.

    Returns:
        The parsed workflow.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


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


def lint_steps() -> list[dict[str, object]]:
    """Return the steps of the terraform-lint job.

    Returns:
        The step mappings in order.
    """
    jobs = load("terraform-lint.yml")["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["terraform-lint"]
    assert isinstance(job, dict)
    steps = job["steps"]
    assert isinstance(steps, list)
    return [step for step in steps if isinstance(step, dict)]


def step(name: str) -> dict[str, object]:
    """Return the terraform-lint step with this name.

    Args:
        name: The step name.

    Returns:
        The step mapping.
    """
    matches = [candidate for candidate in lint_steps() if candidate.get("name") == name]
    assert len(matches) == 1
    return matches[0]


def test_policy_checks_are_opt_in_with_pinned_conftest() -> None:
    """policy-checks defaults off, and conftest defaults to a version with checksums."""
    inputs = workflow_inputs()
    assert inputs["policy-checks"]["type"] == "boolean"
    assert inputs["policy-checks"]["default"] is False
    assert inputs["org-policies"]["type"] == "boolean"
    assert inputs["org-policies"]["default"] is True
    assert inputs["policy-directory"]["default"] == ""
    assert (
        inputs["policy-exceptions"]["default"]
        == ".github/terraform-policy-exceptions.yaml"
    )
    assert inputs["conftest-version"]["default"] == "0.71.1"
    checksums = str(inputs["conftest-checksums"]["default"]).split()
    assert checksums == [LINUX_X86_64_SHA256, LINUX_ARM64_SHA256]


def test_policy_steps_run_only_when_opted_in_and_take_inputs_through_env() -> None:
    """The policy step is gated on policy-checks, conftest also installs for state-secrets."""
    assert step(POLICY_STEP)["if"] == "${{ !cancelled() && inputs.policy-checks }}"
    assert step(INSTALL_STEP)["if"] == (
        "${{ !cancelled() && (inputs.policy-checks || inputs.state-secrets != 'off') }}"
    )
    for name in (INSTALL_STEP, POLICY_STEP):
        current = step(name)
        assert "${{" not in str(current["run"])
        assert isinstance(current["env"], dict)


def test_conftest_install_verifies_the_archive_checksum() -> None:
    """The archive is checked against conftest-checksums before it is unpacked."""
    install = step(INSTALL_STEP)
    script = str(install["run"])
    assert install["env"] == {
        "CONFTEST_VERSION": "${{ inputs.conftest-version }}",
        "CONFTEST_CHECKSUMS": "${{ inputs.conftest-checksums }}",
    }
    assert "github.com/open-policy-agent/conftest/releases/download/" in script
    assert script.index("sha256sum") < script.index("tar -xzf")


def test_policy_steps_follow_lint_and_precede_the_cache_save() -> None:
    """The policy steps run after the lint gates and before the provider cache is saved."""
    names = [str(current.get("name")) for current in lint_steps()]
    lint = names.index("Run terraform fmt, validate and tflint")
    save = names.index("Save the Terraform provider cache")
    assert lint < names.index(INSTALL_STEP) < names.index(POLICY_STEP) < save


def test_tooling_checkout_includes_the_policies() -> None:
    """The sparse tooling checkout carries the starter set and the exceptions check."""
    checkout = step(
        "Check out the terraform-lint action, tflint preset and starter policies"
    )
    with_ = checkout["with"]
    assert isinstance(with_, dict)
    assert "policies" in str(with_["sparse-checkout"]).split()


def test_failed_gates_output_includes_the_policy_gate() -> None:
    """The job output prefers the latest gate step's list, which carries earlier gates too."""
    jobs = load("terraform-lint.yml")["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["terraform-lint"]
    assert isinstance(job, dict)
    assert job["outputs"] == {
        "failed-gates": (
            "${{ steps.state-secrets.outputs.failed-gates"
            " || steps.policy.outputs.failed-gates"
            " || steps.lint.outputs.failed-gates }}"
        )
    }


def test_calls_with_different_inputs_do_not_share_a_concurrency_group() -> None:
    """Two calls from one caller workflow, with and without policy checks, both run."""
    concurrency = load("terraform-lint.yml")["concurrency"]
    assert isinstance(concurrency, dict)
    group = str(concurrency["group"])
    for part in (
        "github.workflow",
        "github.ref",
        "inputs.working-directories",
        "inputs.policy-checks",
    ):
        assert part in group


@pytest.mark.parametrize("rule", STARTER_RULES)
def test_every_starter_rule_has_a_policy_and_unit_tests(rule: str) -> None:
    """Each rule has a Rego file naming it and a _test.rego beside it."""
    module = rule.replace("-", "_")
    policy = POLICIES / "terraform" / f"{module}.rego"
    assert f'rule := "{rule}"' in policy.read_text(encoding="utf-8")
    assert (POLICIES / "terraform" / f"{module}_test.rego").is_file()


def test_exceptions_check_lives_outside_the_starter_set() -> None:
    """The exceptions file check is kept out of --all-namespaces runs over .tf files."""
    assert not list((POLICIES / "terraform").glob("policy_exceptions*.rego"))
    assert (POLICIES / "terraform-exceptions" / "policy_exceptions.rego").is_file()
    assert (POLICIES / "terraform-exceptions" / "policy_exceptions_test.rego").is_file()


def test_violations_fixture_and_exceptions_cover_every_rule() -> None:
    """The fixture CI fails on carries every rule, and the exceptions file allows each."""
    exceptions = yaml.safe_load(
        (FIXTURES / "exceptions.yaml").read_text(encoding="utf-8")
    )
    assert isinstance(exceptions, dict)
    entries = exceptions["policy_exceptions"]
    assert isinstance(entries, list)
    assert sorted(entry["rule"] for entry in entries) == sorted(STARTER_RULES)
    assert all(entry["ticket"] for entry in entries)


def test_ci_runs_the_policy_checks_and_pins_conftest_like_the_workflow() -> None:
    """CI calls the workflow with policy-checks on and tests the rules with the same pin."""
    jobs = load("ci.yml")["jobs"]
    assert isinstance(jobs, dict)
    clean = jobs["terraform-policy-clean"]
    assert isinstance(clean, dict)
    assert clean["uses"] == "./.github/workflows/terraform-lint.yml"
    assert clean["with"] == {
        "working-directories": "tests/fixtures/terraform-lint/clean",
        "policy-checks": True,
        "policy-directory": "tests/fixtures/terraform-policy/policies",
        "policy-exceptions": "tests/fixtures/terraform-policy/exceptions.yaml",
        "state-secrets": "enforce",
    }
    rules = jobs["terraform-policy-rules"]
    assert isinstance(rules, dict)
    install = next(
        current
        for current in rules["steps"]
        if current.get("name") == "Install conftest"
    )
    assert install["env"] == {
        "CONFTEST_VERSION": workflow_inputs()["conftest-version"]["default"],
        "CONFTEST_SHA256": LINUX_X86_64_SHA256,
    }
    script = "\n".join(str(current.get("run", "")) for current in rules["steps"])
    for rule in STARTER_RULES:
        assert rule in script
    gate = jobs["all-checks-passed"]
    assert isinstance(gate, dict)
    assert {"terraform-policy-clean", "terraform-policy-rules"} <= set(gate["needs"])


def test_readme_documents_the_policy_inputs() -> None:
    """Every new input has a row in the terraform-lint inputs table."""
    text = WORKFLOWS_README.read_text(encoding="utf-8")
    for name in (
        "policy-checks",
        "org-policies",
        "policy-directory",
        "policy-exceptions",
        "conftest-version",
        "conftest-checksums",
    ):
        assert f"| `{name}` |" in text


@dataclass(frozen=True)
class PolicyRun:
    """The outcome of running the policy step script against a stub conftest.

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
    """Lay out a caller repository with roots, modules and directories to skip.

    Args:
        root: The empty directory to fill.
    """
    for directory in ("terraform", "modules/a", "modules/b", ".hidden/x"):
        (root / directory).mkdir(parents=True)
        (root / directory / "main.tf").write_text("", encoding="utf-8")
    (root / "modules" / "empty").mkdir()
    (root / "starter").mkdir()
    (root / "starter" / "rule_test.rego").write_text("", encoding="utf-8")
    (root / "exceptions-check").mkdir()


def run_policy_step(
    root: Path,
    overrides: dict[str, str] | None = None,
    fail_on: str = "",
) -> PolicyRun:
    """Run the workflow's policy step script in a caller tree with a stub conftest.

    Args:
        root: The caller repository, laid out by make_tree.
        overrides: Environment values replacing the defaults below.
        fail_on: Space separated substrings that make the stub conftest exit 1.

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
        "WORKING_DIRECTORIES": "terraform",
        "MODULE_DIRECTORIES": "modules/* .hidden/*",
        "ORG_POLICIES": "true",
        "POLICY_DIRECTORY": "",
        "POLICY_EXCEPTIONS": ".github/terraform-policy-exceptions.yaml",
        "STARTER_POLICIES": str(root / "starter"),
        "EXCEPTIONS_POLICY": str(root / "exceptions-check"),
        "LINT_FAILED_GATES": "",
    }
    environment.update(overrides or {})
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, "-c", str(step(POLICY_STEP)["run"])],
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
    return PolicyRun(result.returncode, result.stdout + result.stderr, calls, outputs)


def test_policy_step_tests_each_directory_once_with_the_starter_set(
    tmp_path: Path,
) -> None:
    """Globs expand to directories holding .tf files, skipping dot and empty ones."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    run = run_policy_step(
        root, {"WORKING_DIRECTORIES": "terraform ./terraform modules/a"}
    )
    assert run.returncode == 0, run.stdout
    starter = str(root / "starter")
    assert run.calls == [
        f"verify --no-color --policy {starter}",
        (
            "test --no-color --output github --parser hcl2 --all-namespaces "
            f"--policy {starter} terraform/main.tf"
        ),
        (
            "test --no-color --output github --parser hcl2 --all-namespaces "
            f"--policy {starter} modules/a/main.tf"
        ),
        (
            "test --no-color --output github --parser hcl2 --all-namespaces "
            f"--policy {starter} modules/b/main.tf"
        ),
    ]
    assert run.outputs == {"failed-gates": ""}


def test_policy_step_checks_the_repository_root_when_named(tmp_path: Path) -> None:
    """A working directory of . is the repository root, not a dot directory."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    (root / "main.tf").write_text("", encoding="utf-8")
    run = run_policy_step(
        root, {"WORKING_DIRECTORIES": ". ./", "MODULE_DIRECTORIES": ""}
    )
    assert run.returncode == 0, run.stdout
    assert [call.split()[-1] for call in run.calls if call.startswith("test ")] == [
        "./main.tf"
    ]


def test_policy_step_adds_the_caller_directory_and_exceptions(tmp_path: Path) -> None:
    """A caller policy directory joins the starter set and an exceptions file is checked."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    (root / "policy").mkdir()
    (root / "policy" / "own.rego").write_text("", encoding="utf-8")
    (root / ".github").mkdir()
    (root / ".github" / "terraform-policy-exceptions.yaml").write_text(
        "policy_exceptions: []\n", encoding="utf-8"
    )
    run = run_policy_step(
        root, {"POLICY_DIRECTORY": "policy", "MODULE_DIRECTORIES": ""}
    )
    assert run.returncode == 0, run.stdout
    starter = str(root / "starter")
    exceptions = ".github/terraform-policy-exceptions.yaml"
    assert run.calls == [
        f"verify --no-color --policy {starter}",
        (
            f"test --no-color --parser yaml --policy {root / 'exceptions-check'} "
            f"--namespace terraform.policy_exceptions {exceptions}"
        ),
        (
            "test --no-color --output github --parser hcl2 --all-namespaces "
            f"--policy {starter} --policy policy --data {exceptions} terraform/main.tf"
        ),
    ]


def test_policy_step_without_the_org_set_uses_only_the_caller_directory(
    tmp_path: Path,
) -> None:
    """org-policies false drops the starter set."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    (root / "policy").mkdir()
    run = run_policy_step(
        root,
        {
            "ORG_POLICIES": "false",
            "POLICY_DIRECTORY": "policy",
            "MODULE_DIRECTORIES": "",
        },
    )
    assert run.returncode == 0, run.stdout
    assert run.calls == [
        (
            "test --no-color --output github --parser hcl2 --all-namespaces "
            "--policy policy terraform/main.tf"
        ),
    ]


def test_a_violation_fails_the_policy_gate_and_keeps_lint_gates(tmp_path: Path) -> None:
    """A failing directory still lets the rest run, then adds policy to failed-gates."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    run = run_policy_step(
        root, {"LINT_FAILED_GATES": "tflint"}, fail_on="terraform/main.tf"
    )
    assert run.returncode == 1
    assert len([call for call in run.calls if call.startswith("test ")]) == 3
    assert run.outputs == {"failed-gates": "tflint policy"}


def test_failing_policy_unit_tests_fail_the_gate(tmp_path: Path) -> None:
    """conftest verify failing fails the gate."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    run = run_policy_step(root, fail_on="verify")
    assert run.returncode == 1
    assert run.outputs == {"failed-gates": "policy"}


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {"POLICY_DIRECTORY": "missing"},
            "policy-directory missing is not a directory",
        ),
        ({"ORG_POLICIES": "false"}, "no policy would run"),
    ],
)
def test_a_misconfigured_policy_source_fails(
    tmp_path: Path, overrides: dict[str, str], message: str
) -> None:
    """A missing caller directory, or no policy at all, is an error, not a silent pass."""
    root = tmp_path / "repo"
    root.mkdir()
    make_tree(root)
    run = run_policy_step(root, overrides)
    assert run.returncode == 1
    assert message in run.stdout
    assert run.outputs == {"failed-gates": "policy"}
