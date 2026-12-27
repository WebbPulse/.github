"""lambda-api-deploy.yml's CodeDeploy canary: its inputs, their validation and the alias move."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "lambda-api-deploy.yml"
VALIDATE_STEP = "Resolve and validate the inputs"
MOVE_STEP = "Move the aliases"
CANARY = {
    "application_name": "app-production-api",
    "deployment_group_name": "live",
    "deployment_config_name": "app-production-api-canary",
    "function_name": "app-production-api",
    "alias_name": "live",
    "alarm_names": ["app-production-api-live-canary-errors"],
}
TARGETS = {"app-production-api": ["live"], "app-production-worker": ["live"]}
STUB = """#!{python}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
log = Path(os.environ["STUB_LOG"])
with log.open("a") as handle:
    handle.write(json.dumps(args) + "\\n")
command = args[:2]
if command == ["lambda", "get-alias"]:
    print(os.environ.get("STUB_CURRENT", "4"))
elif command == ["deploy", "create-deployment"]:
    if os.environ.get("STUB_CREATE_FAIL"):
        sys.exit(254)
    print("d-TEST123")
elif command == ["deploy", "get-deployment"]:
    counter = Path(os.environ["STUB_LOG"] + ".polls")
    polls = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(polls + 1))
    statuses = os.environ.get("STUB_STATUSES", "Succeeded").split(",")
    print(statuses[min(polls, len(statuses) - 1)])
"""


def steps() -> list[dict[str, object]]:
    """Return the deploy job's steps.

    Returns:
        The step mappings in order.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    found = document["jobs"]["deploy"]["steps"]
    assert isinstance(found, list)
    return found


def named_step(name: str) -> dict[str, object]:
    """Return the deploy step with a given name.

    Args:
        name: The step's name.

    Returns:
        The step mapping.
    """
    return next(step for step in steps() if step.get("name") == name)


def workflow_inputs() -> dict[str, dict[str, object]]:
    """Return the workflow_call inputs.

    Returns:
        Each input's definition keyed by its name.
    """
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    on = document[True] if True in document else document["on"]
    inputs = on["workflow_call"]["inputs"]
    assert isinstance(inputs, dict)
    return inputs


def run_script(name: str, tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run one step's script under bash, with a stub aws on PATH that records each call.

    Args:
        name: The step's name.
        tmp_path: The directory holding the stub, its log and RUNNER_TEMP.
        env: Step environment variables.

    Returns:
        The finished bash process.
    """
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "aws"
    stub.write_text(STUB.format(python=sys.executable), encoding="utf-8")
    stub.chmod(0o755)
    jq = shutil.which("jq")
    bash = shutil.which("bash")
    assert jq is not None
    assert bash is not None
    script = named_step(name)["run"]
    assert isinstance(script, str)
    (tmp_path / "output").touch()
    return subprocess.run(  # noqa: S603
        [bash, "-c", script],
        env={
            "PATH": f"{stub_dir}:{Path(jq).parent}:/usr/bin:/bin",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "STUB_LOG": str(tmp_path / "aws.log"),
            "AWS_REGION_INPUT": "us-west-2",
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )


def aws_calls(tmp_path: Path) -> list[list[str]]:
    """Read the calls the stub aws recorded.

    Args:
        tmp_path: The directory holding the stub's log.

    Returns:
        The arguments of each call, in order.
    """
    log = tmp_path / "aws.log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def validate(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """Run the validation step with a valid deploy, overriding its environment.

    Args:
        tmp_path: The working directory.
        **env: Step environment variables to set over the defaults.

    Returns:
        The finished bash process.
    """
    base = {
        "ENVIRONMENT": "production",
        "BUCKET": "artifacts",
        "KEY": "lambda/app/abc.zip",
        "REQUIRE_DEPLOY": "false",
        "ALLOW_UNPROVISIONED": "false",
        "TARGETS_INPUT": json.dumps(TARGETS),
        "TARGETS_VARIABLE": "LAMBDA_DEPLOY_TARGETS",
        "TARGETS_FROM_VARIABLE": "",
        "SMOKE_URL_INPUT": "",
        "SMOKE_URL_VARIABLE": "",
        "SMOKE_URL_FROM_VARIABLE": "",
        "SMOKE_INVOKE_FUNCTION": "",
        "SMOKE_INVOKE_PATH": "/health",
        "ROLE_INPUT": "arn:aws:iam::123456789012:role/deploy",
        "ROLE_VARIABLE": "AWS_DEPLOY_ROLE_ARN",
        "ROLE_FROM_VARIABLE": "",
        "CANARY_INPUT": "",
        "CANARY_VARIABLE": "",
        "CANARY_FROM_VARIABLE": "",
        "CANARY_WAIT_MINUTES": "15",
        "TIMEOUT_MINUTES": "20",
    }
    declared = named_step(VALIDATE_STEP)["env"]
    assert isinstance(declared, dict)
    assert set(base) == set(declared)
    return run_script(VALIDATE_STEP, tmp_path, {**base, **env})


def move(
    tmp_path: Path,
    *,
    canary: dict[str, object] | None,
    action: str = "code",
    **env: str,
) -> subprocess.CompletedProcess[str]:
    """Run the alias move step over a published api and worker version.

    Args:
        tmp_path: The working directory.
        canary: The validated canary file's content, or None for no canary.
        action: The publish decision for both functions.
        **env: Step environment variables to set over the defaults.

    Returns:
        The finished bash process.
    """
    state = tmp_path / "lambda-api-deploy"
    state.mkdir(exist_ok=True)
    plan = [
        {"function": "app-production-api", "alias": "live", "from": "4"},
        {"function": "app-production-worker", "alias": "live", "from": "7"},
    ]
    (state / "plan.jsonl").write_text("".join(json.dumps(p) + "\n" for p in plan), encoding="utf-8")
    published = {
        "app-production-api": {"version": "5", "code_sha256": "x"},
        "app-production-worker": {"version": "8", "code_sha256": "x"},
    }
    (state / "published.json").write_text(json.dumps(published), encoding="utf-8")
    decisions = {name: {"action": action} for name in published}
    (state / "decisions.json").write_text(json.dumps(decisions), encoding="utf-8")
    if canary is not None:
        (state / "canary.json").write_text(json.dumps(canary), encoding="utf-8")
    base = {"CANARY_WAIT_MINUTES": "15", "CANARY_POLL_SECONDS": "0"}
    declared = named_step(MOVE_STEP)["env"]
    assert isinstance(declared, dict)
    assert set(base) == set(declared)
    return run_script(MOVE_STEP, tmp_path, {**base, **env})


def outputs(tmp_path: Path) -> dict[str, str]:
    """Parse the step's GITHUB_OUTPUT file.

    Args:
        tmp_path: The working directory.

    Returns:
        Each output keyed by its name.
    """
    lines = (tmp_path / "output").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


VALIDATED_CANARY = {key: value for key, value in CANARY.items() if key != "alarm_names"}


def test_the_canary_inputs_default_off() -> None:
    """Existing callers pass nothing new: no canary, and the job keeps its 20 minute bound."""
    inputs = workflow_inputs()
    assert inputs["canary"]["default"] == ""
    assert inputs["canary-variable"]["default"] == ""
    assert inputs["canary-wait-minutes"]["default"] == 15
    assert inputs["timeout-minutes"]["default"] == 20
    for name in ("canary", "canary-variable", "canary-wait-minutes", "timeout-minutes"):
        assert inputs[name].get("required") is False


def test_the_canary_inputs_reach_scripts_only_through_env() -> None:
    """No run script inlines a canary input, so its value is never parsed as shell."""
    for step in steps():
        run = step.get("run")
        if isinstance(run, str):
            assert "inputs.canary" not in run
            assert "inputs.timeout-minutes" not in run


def test_no_canary_writes_no_canary_file(tmp_path: Path) -> None:
    """Without a canary the validation leaves the alias move on its update-alias path."""
    process = validate(tmp_path)
    assert process.returncode == 0, process.stdout + process.stderr
    assert not (tmp_path / "lambda-api-deploy" / "canary.json").exists()


@pytest.mark.parametrize("source", ["CANARY_INPUT", "CANARY_FROM_VARIABLE"])
def test_the_module_output_is_accepted_from_the_input_or_the_variable(tmp_path: Path, source: str) -> None:
    """The module's canary output, extra keys and all, is narrowed to the names the deploy needs."""
    process = validate(tmp_path, **{source: json.dumps(CANARY)})
    assert process.returncode == 0, process.stdout + process.stderr
    written = json.loads((tmp_path / "lambda-api-deploy" / "canary.json").read_text(encoding="utf-8"))
    assert written == VALIDATED_CANARY


def test_a_null_canary_input_means_off(tmp_path: Path) -> None:
    """The module's output is null when canary_enabled is off; passing it through runs no canary."""
    process = validate(tmp_path, CANARY_INPUT="null")
    assert process.returncode == 0, process.stdout + process.stderr
    assert not (tmp_path / "lambda-api-deploy" / "canary.json").exists()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"CANARY_INPUT": json.dumps({**CANARY, "application_name": None})}, "must be the lambda-api module's canary output"),
        ({"CANARY_INPUT": json.dumps({**CANARY, "alias_name": "a b"})}, "must be the lambda-api module's canary output"),
        ({"CANARY_INPUT": "[1]"}, "must be the lambda-api module's canary output"),
        ({"CANARY_INPUT": json.dumps({**CANARY, "alias_name": "blue"})}, "is not one of the deploy targets"),
        ({"CANARY_INPUT": json.dumps(CANARY), "CANARY_WAIT_MINUTES": "20"}, "less than timeout-minutes"),
        ({"CANARY_INPUT": json.dumps(CANARY), "CANARY_WAIT_MINUTES": "0"}, "less than timeout-minutes"),
    ],
)
def test_a_bad_canary_fails_before_any_aws_call(tmp_path: Path, overrides: dict[str, str], message: str) -> None:
    """A malformed canary, one naming an alias the deploy does not move, or a wait past the job timeout fails."""
    process = validate(tmp_path, **overrides)
    assert process.returncode == 1
    assert message in process.stdout
    assert aws_calls(tmp_path) == []


def test_without_a_canary_every_alias_moves_by_update_alias(tmp_path: Path) -> None:
    """The default path is unchanged: one update-alias per alias and no CodeDeploy call."""
    process = move(tmp_path, canary=None)
    assert process.returncode == 0, process.stdout + process.stderr
    calls = aws_calls(tmp_path)
    assert [call[:2] for call in calls] == [["lambda", "update-alias"], ["lambda", "update-alias"]]
    assert json.loads(outputs(tmp_path)["alias-moves"]) == [
        {"function": "app-production-api", "alias": "live", "from": "4", "to": "5"},
        {"function": "app-production-worker", "alias": "live", "from": "7", "to": "8"},
    ]


def test_the_canary_alias_moves_through_codedeploy(tmp_path: Path) -> None:
    """The canary alias is shifted by a CodeDeploy deployment; the worker alias still moves directly."""
    process = move(tmp_path, canary=VALIDATED_CANARY, STUB_CURRENT="4", STUB_STATUSES="InProgress,Succeeded")
    assert process.returncode == 0, process.stdout + process.stderr
    calls = aws_calls(tmp_path)
    assert [call[:2] for call in calls] == [
        ["lambda", "get-alias"],
        ["deploy", "create-deployment"],
        ["deploy", "get-deployment"],
        ["deploy", "get-deployment"],
        ["lambda", "update-alias"],
    ]
    create = calls[1]
    assert create[create.index("--application-name") + 1] == "app-production-api"
    assert create[create.index("--deployment-group-name") + 1] == "live"
    assert create[create.index("--deployment-config-name") + 1] == "app-production-api-canary"
    revision = json.loads(create[create.index("--revision") + 1])
    assert revision["revisionType"] == "AppSpecContent"
    appspec = json.loads(revision["appSpecContent"]["content"])
    assert appspec["Resources"][0]["api"] == {
        "Type": "AWS::Lambda::Function",
        "Properties": {"Name": "app-production-api", "Alias": "live", "CurrentVersion": "4", "TargetVersion": "5"},
    }
    update = calls[4]
    assert update[update.index("--function-name") + 1] == "app-production-worker"
    moves = json.loads(outputs(tmp_path)["alias-moves"])
    assert {"function": "app-production-api", "alias": "live", "from": "4", "to": "5"} in moves
    assert "shifted app-production-api:live from 4 to 5" in (tmp_path / "lambda-api-deploy" / "canary.txt").read_text(
        encoding="utf-8"
    )


def test_an_empty_config_name_uses_the_groups_config(tmp_path: Path) -> None:
    """Without deployment_config_name the deployment group's own config applies."""
    process = move(tmp_path, canary={**VALIDATED_CANARY, "deployment_config_name": ""})
    assert process.returncode == 0, process.stdout + process.stderr
    create = next(call for call in aws_calls(tmp_path) if call[:2] == ["deploy", "create-deployment"])
    assert "--deployment-config-name" not in create


def test_a_canary_alias_already_on_the_target_starts_no_deployment(tmp_path: Path) -> None:
    """CurrentVersion equal to TargetVersion skips CodeDeploy, which would refuse it."""
    process = move(tmp_path, canary=VALIDATED_CANARY, STUB_CURRENT="5")
    assert process.returncode == 0, process.stdout + process.stderr
    assert [call[:2] for call in aws_calls(tmp_path)] == [["lambda", "get-alias"], ["lambda", "update-alias"]]
    assert "no canary deployment was started" in process.stdout


def test_an_unchanged_function_starts_no_deployment(tmp_path: Path) -> None:
    """When nothing was published the canary alias is left alone like any other."""
    process = move(tmp_path, canary=VALIDATED_CANARY, action="none")
    assert process.returncode == 0, process.stdout + process.stderr
    assert aws_calls(tmp_path) == []


@pytest.mark.parametrize("status", ["Failed", "Stopped"])
def test_a_rolled_back_canary_fails_the_job(tmp_path: Path, status: str) -> None:
    """A deployment that ends Failed or Stopped was rolled back, so the job fails and moves nothing after it."""
    process = move(tmp_path, canary=VALIDATED_CANARY, STUB_STATUSES=f"InProgress,{status}")
    assert process.returncode == 1
    assert f"ended {status}; CodeDeploy rolled the alias back to 4" in process.stdout
    assert ["lambda", "update-alias"] not in [call[:2] for call in aws_calls(tmp_path)]
    assert json.loads(outputs(tmp_path)["alias-moves"]) == []


def test_a_canary_past_its_wait_is_stopped_with_rollback(tmp_path: Path) -> None:
    """A deployment still running at canary-wait-minutes is stopped with auto-rollback and the job fails."""
    process = move(tmp_path, canary=VALIDATED_CANARY, STUB_STATUSES="InProgress", CANARY_WAIT_MINUTES="0")
    assert process.returncode == 1
    stop = next(call for call in aws_calls(tmp_path) if call[:2] == ["deploy", "stop-deployment"])
    assert "--auto-rollback-enabled" in stop
    assert stop[stop.index("--deployment-id") + 1] == "d-TEST123"
    assert "so it was stopped and rolled back to 4" in process.stdout


def test_a_failed_create_deployment_fails_the_job(tmp_path: Path) -> None:
    """CreateDeployment failing leaves the alias where it was and fails the job."""
    process = move(tmp_path, canary=VALIDATED_CANARY, STUB_CREATE_FAIL="1")
    assert process.returncode == 1
    assert "CreateDeployment failed for the canary of app-production-api:live" in process.stdout
    assert ["deploy", "get-deployment"] not in [call[:2] for call in aws_calls(tmp_path)]


def outputs_file(tmp_path: Path) -> list[str]:
    """Read the raw lines the validation step wrote to GITHUB_OUTPUT.

    Args:
        tmp_path: The working directory.

    Returns:
        The output lines.
    """
    return (tmp_path / "output").read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("overrides", "source"),
    [
        ({"ROLE_INPUT": "", "ROLE_FROM_VARIABLE": "unpublished"}, "vars.AWS_DEPLOY_ROLE_ARN"),
        ({"ROLE_INPUT": "unpublished"}, "role-to-assume"),
        ({"BUCKET": "unpublished"}, "s3-bucket"),
        ({"TARGETS_INPUT": "", "TARGETS_FROM_VARIABLE": "unpublished"}, "vars.LAMBDA_DEPLOY_TARGETS"),
        ({"SMOKE_URL_VARIABLE": "API_URL", "SMOKE_URL_FROM_VARIABLE": "unpublished"}, "vars.API_URL"),
        ({"CANARY_VARIABLE": "LAMBDA_CANARY", "CANARY_FROM_VARIABLE": "unpublished"}, "vars.LAMBDA_CANARY"),
    ],
)
def test_an_unpublished_value_fails_naming_it(tmp_path: Path, overrides: dict[str, str], source: str) -> None:
    """A value Platform still holds as "unpublished" fails before any AWS call, naming where it came from."""
    process = validate(tmp_path, **overrides)
    assert process.returncode == 1
    assert f"::error::{source} is unpublished on production: apply the workspace, then re-run Platform." in process.stdout
    assert aws_calls(tmp_path) == []


@pytest.mark.parametrize("role", ["deploy", "arn:aws:iam::1:role/deploy", "arn:aws:sts::123456789012:assumed-role/x"])
def test_a_role_that_is_not_an_arn_fails(tmp_path: Path, role: str) -> None:
    """A role that is not an IAM role ARN fails before configure-aws-credentials sees it."""
    process = validate(tmp_path, ROLE_INPUT=role)
    assert process.returncode == 1
    assert "::error::role-to-assume on production is not an IAM role ARN" in process.stdout


def test_a_role_arn_from_the_variable_passes(tmp_path: Path) -> None:
    """The role variable's ARN is accepted and written out."""
    role = "arn:aws:iam::123456789012:role/app-production-deploy"
    process = validate(tmp_path, ROLE_INPUT="", ROLE_FROM_VARIABLE=role)
    assert process.returncode == 0, process.stdout + process.stderr
    assert f"role={role}" in outputs_file(tmp_path)


def test_unpublished_targets_skip_when_unprovisioned_is_allowed(tmp_path: Path) -> None:
    """allow-unprovisioned skips unpublished targets as not provisioned yet, with a notice naming the variable."""
    process = validate(tmp_path, ALLOW_UNPROVISIONED="true", TARGETS_INPUT="", TARGETS_FROM_VARIABLE="unpublished")
    assert process.returncode == 0, process.stdout + process.stderr
    assert "::notice::vars.LAMBDA_DEPLOY_TARGETS is unpublished on production" in process.stdout
    assert "skipped=true" in outputs_file(tmp_path)


PREFLIGHT_STEP = "Check the new version before any alias moves"
ROLLBACK_STEP = "Roll back the moved aliases"
SUMMARY_STEP = "Summarise the deploy"


def step_names() -> list[str]:
    """Return the deploy job's step names in order.

    Returns:
        Each step's name.
    """
    return [str(step.get("name")) for step in steps()]


def test_the_pre_shift_check_runs_after_publishing_and_before_any_alias_moves() -> None:
    """The published version is invoked by number between the publish and the first alias move."""
    names = step_names()
    assert names.index("Publish a version of each function") < names.index(PREFLIGHT_STEP) < names.index(MOVE_STEP)
    step = named_step(PREFLIGHT_STEP)
    assert step["if"] == "inputs.smoke-invoke-function != '' && steps.presence.outputs.any-present == 'true'"
    script = step["run"]
    assert isinstance(script, str)
    assert "deploy_targets.py preflight" in script
    assert '--published "$STATE_DIR/published.json"' in script


def test_the_rollback_runs_after_every_post_shift_check_on_failure() -> None:
    """The rollback follows the verify and both smokes, and runs only when the job failed or was cancelled."""
    names = step_names()
    for check in ("Verify the aliases serve the published code", "Smoke the published alias by invoke", "Smoke check"):
        assert names.index(check) < names.index(ROLLBACK_STEP)
    assert names.index(ROLLBACK_STEP) < names.index(SUMMARY_STEP)
    step = named_step(ROLLBACK_STEP)
    assert step["if"] == "(failure() || cancelled()) && steps.presence.outputs.any-present == 'true'"
    script = step["run"]
    assert isinstance(script, str)
    assert "deploy_targets.py rollback" in script
    assert "canary-deployment.json" in script


def in_flight_file(tmp_path: Path) -> Path:
    """Return where the move step records a canary deployment still in flight.

    Args:
        tmp_path: The working directory.

    Returns:
        The canary-deployment.json path.
    """
    return tmp_path / "lambda-api-deploy" / "canary-deployment.json"


@pytest.mark.parametrize("status", ["Succeeded", "Failed", "Stopped"])
def test_a_canary_that_ended_leaves_nothing_in_flight(tmp_path: Path, status: str) -> None:
    """Once CodeDeploy reports an end state the in-flight record is gone, so the rollback does not stop it."""
    move(tmp_path, canary=VALIDATED_CANARY, STUB_STATUSES=f"InProgress,{status}")
    assert not in_flight_file(tmp_path).exists()


def test_a_canary_past_its_wait_stays_recorded_for_the_rollback(tmp_path: Path) -> None:
    """A deployment the step gave up on stays recorded with both versions, so the rollback pins the alias back."""
    move(tmp_path, canary=VALIDATED_CANARY, STUB_STATUSES="InProgress", CANARY_WAIT_MINUTES="0")
    assert json.loads(in_flight_file(tmp_path).read_text(encoding="utf-8")) == {
        "deployment_id": "d-TEST123",
        "function": "app-production-api",
        "alias": "live",
        "from": "4",
        "to": "5",
    }


def summarise(tmp_path: Path, *, rollback_line: str | None, rolled: list[dict[str, str]]) -> str:
    """Run the summary step over a run that moved the api alias from 4 to 5.

    Args:
        tmp_path: The working directory.
        rollback_line: The rollback step's result line, or None when it did not run.
        rolled: The rolled-back.jsonl entries.

    Returns:
        The job summary written.
    """
    state = tmp_path / "lambda-api-deploy"
    state.mkdir(exist_ok=True)
    (state / "plan.jsonl").write_text(json.dumps({"function": "app-api", "alias": "live", "from": "4"}) + "\n")
    (state / "moved.jsonl").write_text(
        json.dumps({"function": "app-api", "alias": "live", "from": "4", "to": "5"}) + "\n", encoding="utf-8"
    )
    (state / "published.json").write_text(json.dumps({"app-api": {"version": "5", "code_sha256": "x"}}))
    (state / "decisions.json").write_text(json.dumps({"app-api": {"action": "code", "drift": []}}))
    (state / "preflight.txt").write_text("preflight=app-api version 5 answered GET /health with 200\n")
    (state / "rolled-back.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rolled))
    if rollback_line is not None:
        (state / "rollback.txt").write_text(f"rollback={rollback_line}\n")
    summary = tmp_path / "summary.md"
    env = {
        "ENVIRONMENT": "staging",
        "BUCKET": "artifacts",
        "KEY": "lambda/app.zip",
        "OBJECT_VERSION": "",
        "SOURCE_CODE_HASH": "",
        "SKIPPED": "false",
        "SKIP_REASON": "",
        "REQUIRE_DEPLOY": "false",
        "TARGETS_VARIABLE": "LAMBDA_DEPLOY_TARGETS",
        "SKIPPED_FUNCTIONS": "[]",
        "ANY_PRESENT": "true",
    }
    declared = named_step(SUMMARY_STEP)["env"]
    assert isinstance(declared, dict)
    assert set(env) == set(declared)
    process = run_script(SUMMARY_STEP, tmp_path, {**env, "GITHUB_STEP_SUMMARY": str(summary)})
    assert process.returncode == 0, process.stdout + process.stderr
    return summary.read_text(encoding="utf-8")


def test_a_rolled_back_deploy_says_so_and_drops_the_manual_commands(tmp_path: Path) -> None:
    """After a full rollback the table and the summary say rolled back, from which version to which."""
    text = summarise(
        tmp_path,
        rollback_line="rolled back, The deploy failed after the shift, so it was rolled back: app-api:live v5 to v4",
        rolled=[{"function": "app-api", "alias": "live", "to": "4"}],
    )
    assert "moved, then **rolled back** to 4" in text
    assert "Rollback: rolled back, The deploy failed after the shift" in text
    assert "Pre-shift health: app-api version 5 answered GET /health with 200" in text
    assert "### Rollback" not in text


def test_a_healthy_deploy_keeps_the_manual_rollback_commands(tmp_path: Path) -> None:
    """With no rollback the summary is as before: the move, and the commands to undo it by hand."""
    text = summarise(tmp_path, rollback_line=None, rolled=[])
    assert "| `app-api` | `live` | 4 | 5 | moved |" in text
    assert "### Rollback" in text
    assert "--function-name app-api --name live --function-version 4" in text


def test_an_incomplete_rollback_keeps_the_manual_commands(tmp_path: Path) -> None:
    """When the rollback could not restore an alias the summary still carries the commands."""
    text = summarise(tmp_path, rollback_line="FAILED, NOT rolled back: app-api:live", rolled=[])
    assert "Rollback: FAILED" in text
    assert "### Rollback" in text
