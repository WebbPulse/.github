"""Plan, health-check, verify, smoke and roll back a lambda-api deploy's targets and aliases."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

NOT_FOUND_MARKER = "(ResourceNotFoundException)"
ACCESS_DENIED_MARKER = "(AccessDeniedException)"
CONFLICT_MARKER = "(ResourceConflictException)"
PUBLISH_ATTEMPTS = 6
PUBLISH_RETRY_SECONDS = 5.0

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
Sleeper = Callable[[float], None]

SMOKE_USER_AGENT = "webbpulse-lambda-api-deploy-smoke"
SMOKE_HOST = "smoke.invoke.local"


class PresenceError(Exception):
    """A function's presence could not be decided, reported to the workflow as an annotation."""


class VerifyError(Exception):
    """The aliases could not be checked, or do not serve what this run published."""


class PublishPlanError(Exception):
    """What a function needs published could not be decided, reported to the workflow as an annotation."""


class SmokeError(Exception):
    """The invoke smoke could not run, or an alias did not answer it with 200."""


class PreflightError(Exception):
    """The newly published version could not be checked, or did not answer /health with 200, so no alias moves."""


class PublishError(Exception):
    """A function did not settle, or its new version could not be published."""


class RollbackError(Exception):
    """The moved aliases could not be read for a rollback."""


IN_FLIGHT_STATUSES: frozenset[str] = frozenset({"Created", "Queued", "InProgress", "Baking", "Ready"})


@dataclass(frozen=True)
class AliasMove:
    """One alias this run moved, or started moving through CodeDeploy: where it was and where it went."""

    function: str
    alias: str
    from_version: str
    to_version: str


@dataclass(frozen=True)
class InvokeResult:
    """One invoke of an alias: whether it passed, and what it answered or why it failed."""

    passed: bool
    detail: str
    denied: bool = False


@dataclass(frozen=True)
class Published:
    """The version a run published for one function, and the CodeSha256 Lambda reported for it."""

    version: str
    code_sha256: str


PublishAction = Literal["code", "config", "none"]

CONFIGURATION_FIELDS: tuple[str, ...] = (
    "Role",
    "Handler",
    "Runtime",
    "MemorySize",
    "Timeout",
    "Environment",
    "Layers",
    "Architectures",
    "EphemeralStorage",
    "TracingConfig",
    "VpcConfig",
    "DeadLetterConfig",
    "KMSKeyArn",
    "FileSystemConfigs",
    "LoggingConfig",
    "SnapStart",
    "PackageType",
)


@dataclass(frozen=True)
class PublishDecision:
    """What one function needs this run to publish, and why.

    Attributes:
        action: code runs UpdateFunctionCode with publish, config publishes $LATEST as it stands,
            none publishes nothing and leaves the aliases where they are.
        version: The version every alias already serves when action is none, otherwise empty.
        code_sha256: The CodeSha256 of $LATEST, which PublishVersion is pinned to under config.
        drift: The configuration fields, and CodeSha256, in which $LATEST differs from an alias's
            version. Names only: environment values are never reported.
    """

    action: PublishAction
    version: str
    code_sha256: str
    drift: tuple[str, ...]

    def as_json(self) -> dict[str, object]:
        """Render the decision as the JSON object the workflow reads.

        Returns:
            The decision's fields, with drift as a list.
        """
        return {
            "action": self.action,
            "version": self.version,
            "code_sha256": self.code_sha256,
            "drift": list(self.drift),
        }

    def describe(self, function: str) -> str:
        """Say in one line what the run will do for the function and why.

        Args:
            function: The function name.

        Returns:
            The line, for the job log and summary.
        """
        if self.action == "code":
            return f"{function}: publishing the new code."
        if self.action == "config":
            return f"{function}: the code is unchanged, but $LATEST differs from live in {', '.join(self.drift)}; publishing it."
        return f"{function}: code and configuration unchanged; every alias stays on version {self.version}."


@dataclass(frozen=True)
class PresencePlan:
    """Which target functions exist and are deployed, and which are skipped because they do not."""

    deployed: tuple[str, ...]
    skipped: tuple[str, ...]

    def outputs(self) -> dict[str, str]:
        """Render the plan as GitHub step outputs.

        Returns:
            The output names mapped to their string values.
        """
        return {
            "deployed-functions": json.dumps(list(self.deployed), separators=(",", ":")),
            "skipped-functions": json.dumps(list(self.skipped), separators=(",", ":")),
            "any-present": "true" if self.deployed else "false",
        }

    def notices(self, region: str, environment: str) -> list[str]:
        """Render a notice for every skipped function, and one more when nothing is left to deploy.

        Args:
            region: Region the functions were looked up in.
            environment: GitHub Environment the deploy is bound to.

        Returns:
            The notice messages, without the ::notice:: prefix.
        """
        messages = [
            f"Function {name} does not exist in {region} yet, so the deploy to {environment} skips it."
            " The first deploy after the Terraform apply that creates it will ship it."
            for name in self.skipped
        ]
        if not self.deployed:
            messages.append(
                f"None of the target functions exist in {region} yet, so nothing was published and no alias"
                f" moved in {environment}. The job succeeds; deploy again after the apply."
            )
        return messages


def aws_runner(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run an AWS CLI command and capture its output.

    Args:
        command: The command and its arguments.

    Returns:
        The completed process, whatever its exit code.
    """
    return subprocess.run(list(command), capture_output=True, text=True, check=False)


def function_exists(function: str, region: str, runner: Runner) -> bool:
    """Look a function up with GetFunction.

    Args:
        function: The function name.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        True when the function exists, False when Lambda answers ResourceNotFoundException.

    Raises:
        PresenceError: The lookup failed for any other reason, such as access denied or throttling.
    """
    result = runner(
        [
            "aws",
            "lambda",
            "get-function",
            "--region",
            region,
            "--function-name",
            function,
            "--query",
            "Configuration.FunctionName",
            "--output",
            "text",
        ]
    )
    if result.returncode == 0:
        return True
    if NOT_FOUND_MARKER in result.stderr:
        return False
    detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
    raise PresenceError(f"Could not check whether {function} exists: {detail}. Nothing has been published or moved.")


def plan_presence(functions: Sequence[str], region: str, runner: Runner) -> PresencePlan:
    """Sort the target functions into those that exist and those that do not yet.

    Args:
        functions: The target function names, in deploy order.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        The presence plan.

    Raises:
        PresenceError: A lookup failed for a reason other than the function not existing.
    """
    deployed: list[str] = []
    skipped: list[str] = []
    for function in functions:
        (deployed if function_exists(function, region, runner) else skipped).append(function)
    return PresencePlan(deployed=tuple(deployed), skipped=tuple(skipped))


def load_targets(path: Path) -> dict[str, list[str]]:
    """Read the normalised deploy targets the workflow wrote.

    Args:
        path: The targets file, a JSON object of function name to alias list.

    Returns:
        The targets.

    Raises:
        PresenceError: The file is not a JSON object of string lists.
    """
    targets: object = json.loads(path.read_text())
    if not isinstance(targets, dict):
        raise PresenceError(f"{path} is not a JSON object.")
    checked: dict[str, list[str]] = {}
    for name, aliases in targets.items():
        if not isinstance(name, str) or not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
            raise PresenceError(f"{path} must map each function name to a list of alias names.")
        checked[name] = [str(alias) for alias in aliases]
    return checked


def write_outputs(outputs: dict[str, str]) -> None:
    """Append outputs to $GITHUB_OUTPUT when it is set, and print them.

    Args:
        outputs: Output names mapped to values.
    """
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with Path(target).open("a") as handle:
            handle.writelines(f"{key}={value}\n" for key, value in outputs.items())
    print(json.dumps(outputs, indent=2))


def presence(args: argparse.Namespace, runner: Runner) -> PresencePlan:
    """Check the targets, narrow the targets file to the functions that exist, and print notices.

    Args:
        args: Parsed presence arguments.
        runner: Runs the AWS CLI command.

    Returns:
        The presence plan.

    Raises:
        PresenceError: The targets file is malformed, a lookup failed (access denied included, whatever
            allow_unprovisioned says), or require_deploy is set and a function does not exist while
            allow_unprovisioned is not.
    """
    targets_path = Path(args.targets)
    targets = load_targets(targets_path)
    plan = plan_presence(list(targets), args.region, runner)
    if args.require_deploy and plan.skipped and not args.allow_unprovisioned:
        names = ", ".join(plan.skipped)
        raise PresenceError(
            f"require-deploy is true, but {names} does not exist in {args.region}, so the deploy to"
            f" {args.environment} would skip it. Nothing has been published or moved."
        )
    Path(args.requested_out).write_text(json.dumps(targets, separators=(",", ":")))
    targets_path.write_text(json.dumps({name: targets[name] for name in plan.deployed}, separators=(",", ":")))
    for message in plan.notices(args.region, args.environment):
        print(f"::notice::{message}")
    return plan


def load_published(path: Path) -> dict[str, Published]:
    """Read the versions the publish step recorded.

    Args:
        path: The published file, a JSON object of function name to {version, code_sha256}.

    Returns:
        The published version and CodeSha256 of each function.

    Raises:
        VerifyError: The file is not a JSON object of {version, code_sha256} string pairs.
    """
    published: object = json.loads(path.read_text())
    if not isinstance(published, dict):
        raise VerifyError(f"{path} is not a JSON object.")
    checked: dict[str, Published] = {}
    for name, entry in published.items():
        version = entry.get("version") if isinstance(entry, dict) else None
        code_sha256 = entry.get("code_sha256") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not isinstance(version, str) or not isinstance(code_sha256, str):
            raise VerifyError(f"{path} must map each function name to its version and code_sha256.")
        checked[name] = Published(version=version, code_sha256=code_sha256)
    return checked


def read_lambda_field(command: Sequence[str], what: str, runner: Runner) -> str:
    """Run an AWS CLI read that prints one text field, and return the field.

    Args:
        command: The AWS CLI command, ending in --query <field> --output text.
        what: What is being read, for the error message.
        runner: Runs the AWS CLI command.

    Returns:
        The field, stripped.

    Raises:
        VerifyError: The command failed.
    """
    result = runner(command)
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
        raise VerifyError(f"Could not read {what}: {detail}.")
    return result.stdout.strip()


def check_alias(
    function: str,
    alias: str,
    published: Published,
    expected_sha256: str,
    region: str,
    runner: Runner,
) -> str | None:
    """Check that one alias points at the version this run published and that the version holds the expected code.

    Args:
        function: The function name.
        alias: The alias name.
        published: What this run published for the function.
        expected_sha256: The CodeSha256 the version must have.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        None when the alias is right, otherwise a message saying what is wrong.

    Raises:
        VerifyError: GetAlias or GetFunctionConfiguration failed.
    """
    version = read_lambda_field(
        [
            "aws",
            "lambda",
            "get-alias",
            "--region",
            region,
            "--function-name",
            function,
            "--name",
            alias,
            "--query",
            "FunctionVersion",
            "--output",
            "text",
        ],
        f"alias {alias} of {function}",
        runner,
    )
    if version != published.version:
        return f"{function}:{alias} is on version {version}, not version {published.version} that this run published."
    code_sha256 = read_lambda_field(
        [
            "aws",
            "lambda",
            "get-function-configuration",
            "--region",
            region,
            "--function-name",
            function,
            "--qualifier",
            version,
            "--query",
            "CodeSha256",
            "--output",
            "text",
        ],
        f"the configuration of {function} version {version}",
        runner,
    )
    if code_sha256 != expected_sha256:
        return (
            f"{function}:{alias} is on version {version} with CodeSha256 {code_sha256},"
            f" not the expected {expected_sha256}."
        )
    return None


def verify_aliases(
    targets: dict[str, list[str]],
    published: dict[str, Published],
    source_code_hash: str,
    region: str,
    runner: Runner,
) -> list[str]:
    """Check every alias of every deployed function against what this run published.

    Args:
        targets: The deployed functions mapped to their aliases.
        published: What this run published for each function.
        source_code_hash: The expected CodeSha256 of every version; empty checks each against the
            CodeSha256 recorded when it was published.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        One message per alias that is wrong, empty when every alias is right.

    Raises:
        VerifyError: A function has no published version, or a read failed.
    """
    problems: list[str] = []
    for function, aliases in targets.items():
        if function not in published:
            raise VerifyError(f"{function} is a deploy target, but this run published no version of it.")
        expected = source_code_hash or published[function].code_sha256
        for alias in aliases:
            problem = check_alias(function, alias, published[function], expected, region, runner)
            if problem is None:
                print(f"{function}:{alias} serves version {published[function].version}, CodeSha256 {expected}.")
            else:
                problems.append(problem)
    return problems


def verify(args: argparse.Namespace, runner: Runner) -> None:
    """Check that every alias this run moved serves the version it published, with the expected code.

    Args:
        args: Parsed verify arguments.
        runner: Runs the AWS CLI command.

    Raises:
        VerifyError: A file is malformed, a read failed, or an alias does not serve what was published.
    """
    try:
        targets = load_targets(Path(args.targets))
    except PresenceError as error:
        raise VerifyError(str(error)) from error
    published = load_published(Path(args.published))
    problems = verify_aliases(targets, published, args.source_code_hash, args.region, runner)
    for problem in problems:
        print(f"::error::{problem}", file=sys.stderr)
    if problems:
        raise VerifyError(
            f"{len(problems)} alias(es) do not serve what this run published."
            " The job summary has the rollback commands."
        )


def read_lambda_json(command: Sequence[str], what: str, runner: Runner) -> dict[str, object]:
    """Run an AWS CLI read that prints a JSON object, and return the object.

    Args:
        command: The AWS CLI command, ending in --output json.
        what: What is being read, for the error message.
        runner: Runs the AWS CLI command.

    Returns:
        The parsed object.

    Raises:
        PublishPlanError: The command failed or did not print a JSON object.
    """
    result = runner(command)
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
        raise PublishPlanError(f"Could not read {what}: {detail}. Nothing has been published or moved.")
    try:
        parsed: object = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise PublishPlanError(f"Could not read {what}: the answer is not JSON.") from error
    if not isinstance(parsed, dict):
        raise PublishPlanError(f"Could not read {what}: the answer is not a JSON object.")
    return {str(key): value for key, value in parsed.items()}


def function_configuration(function: str, qualifier: str, region: str, runner: Runner) -> dict[str, object]:
    """Read one version's configuration with GetFunctionConfiguration.

    Args:
        function: The function name.
        qualifier: The version; empty reads the unqualified function, which is $LATEST.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        The configuration as Lambda reports it.

    Raises:
        PublishPlanError: The read failed.
    """
    qualifier_args = ["--qualifier", qualifier] if qualifier else []
    return read_lambda_json(
        [
            "aws",
            "lambda",
            "get-function-configuration",
            "--region",
            region,
            "--function-name",
            function,
            *qualifier_args,
            "--output",
            "json",
        ],
        f"the configuration of {function} {qualifier or '$LATEST'}",
        runner,
    )


def comparable(field: str, value: object) -> object:
    """Normalise one configuration field so equal settings compare equal whatever order Lambda lists them in.

    Args:
        field: The GetFunctionConfiguration field name.
        value: Its value, or None when Lambda left it out.

    Returns:
        A value that compares equal exactly when the settings are the same.
    """
    if field == "Layers" and isinstance(value, list):
        return sorted(str(layer.get("Arn", "")) if isinstance(layer, dict) else str(layer) for layer in value) or None
    if field == "Environment" and isinstance(value, dict):
        variables = value.get("Variables")
        return variables if isinstance(variables, dict) and variables else None
    if field == "VpcConfig" and isinstance(value, dict):
        settings = {
            key: sorted(str(item) for item in entry) if isinstance(entry, list) else entry
            for key, entry in value.items()
            if key != "VpcId" and entry not in (None, "", False, [])
        }
        return settings or None
    if value in (None, {}, []):
        return None
    return value


def configuration_drift(latest: dict[str, object], served: dict[str, object]) -> list[str]:
    """Name the fields in which a version's configuration and code differ from $LATEST.

    Args:
        latest: The configuration of $LATEST.
        served: The configuration of the version an alias points at.

    Returns:
        The differing field names, CodeSha256 first, in a fixed order; empty when they match.
    """
    fields = ("CodeSha256", *CONFIGURATION_FIELDS)
    return [field for field in fields if comparable(field, latest.get(field)) != comparable(field, served.get(field))]


def alias_target(function: str, alias: str, region: str, runner: Runner) -> tuple[str, bool]:
    """Read where an alias points, and whether it splits traffic with another version.

    Args:
        function: The function name.
        alias: The alias name.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        The alias's version, and True when its routing config weights another version.

    Raises:
        PublishPlanError: The read failed or named no version.
    """
    answer = read_lambda_json(
        [
            "aws",
            "lambda",
            "get-alias",
            "--region",
            region,
            "--function-name",
            function,
            "--name",
            alias,
            "--output",
            "json",
        ],
        f"alias {alias} of {function}",
        runner,
    )
    version = answer.get("FunctionVersion")
    if not isinstance(version, str) or not version:
        raise PublishPlanError(f"Alias {alias} of {function} names no version. Nothing has been published or moved.")
    routing = answer.get("RoutingConfig")
    weights = routing.get("AdditionalVersionWeights") if isinstance(routing, dict) else None
    return version, bool(weights)


def decide_publish(
    function: str,
    aliases: Sequence[str],
    source_code_hash: str,
    region: str,
    runner: Runner,
) -> PublishDecision:
    """Decide whether a function needs its new code published, only its configuration, or nothing.

    Without source_code_hash the zip cannot be compared with $LATEST, so the code is always
    published, as before; Lambda then publishes $LATEST's configuration along with it.

    Args:
        function: The function name.
        aliases: The aliases this run moves.
        source_code_hash: The zip's base64 sha256, empty when the caller did not give it.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        The decision.

    Raises:
        PublishPlanError: A read failed.
    """
    if not source_code_hash:
        return PublishDecision(action="code", version="", code_sha256="", drift=())
    latest = function_configuration(function, "", region, runner)
    latest_sha = str(latest.get("CodeSha256", ""))
    if latest_sha != source_code_hash:
        return PublishDecision(action="code", version="", code_sha256=latest_sha, drift=("CodeSha256",))
    drift: list[str] = []
    versions: set[str] = set()
    for alias in aliases:
        version, weighted = alias_target(function, alias, region, runner)
        versions.add(version)
        if weighted and "RoutingConfig" not in drift:
            drift.append("RoutingConfig")
        if version == "$LATEST":
            continue
        for field in configuration_drift(latest, function_configuration(function, version, region, runner)):
            if field not in drift:
                drift.append(field)
    if drift or len(versions) != 1 or versions == {"$LATEST"}:
        return PublishDecision(
            action="config",
            version="",
            code_sha256=latest_sha,
            drift=tuple(drift) or ("FunctionVersion",),
        )
    return PublishDecision(action="none", version=versions.pop(), code_sha256=latest_sha, drift=())


def publish_plan(args: argparse.Namespace, runner: Runner) -> dict[str, PublishDecision]:
    """Decide what every deployed function needs published, and write the decisions for the workflow.

    Args:
        args: Parsed publish-plan arguments.
        runner: Runs the AWS CLI command.

    Returns:
        Each deployed function mapped to its decision.

    Raises:
        PublishPlanError: The targets file is malformed or a read failed.
    """
    try:
        targets = load_targets(Path(args.targets))
    except PresenceError as error:
        raise PublishPlanError(str(error)) from error
    decisions = {
        function: decide_publish(function, aliases, args.source_code_hash, args.region, runner)
        for function, aliases in targets.items()
    }
    Path(args.out).write_text(
        json.dumps(
            {function: decision.as_json() for function, decision in decisions.items()},
            separators=(",", ":"),
        )
    )
    for function, decision in decisions.items():
        print(decision.describe(function))
    return decisions


def smoke_event(path: str) -> dict[str, object]:
    """Build an API Gateway HTTP API payload v2 GET event for a path, as the Lambda Web Adapter accepts it.

    Args:
        path: The request path, optionally with a query string, starting with /.

    Returns:
        The event.
    """
    raw_path, _, query = path.partition("?")
    headers = {"accept": "application/json", "host": SMOKE_HOST, "user-agent": SMOKE_USER_AGENT}
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": raw_path,
        "rawQueryString": query,
        "headers": headers,
        "requestContext": {
            "accountId": "anonymous",
            "apiId": "smoke",
            "domainName": SMOKE_HOST,
            "http": {
                "method": "GET",
                "path": raw_path,
                "protocol": "HTTP/1.1",
                "sourceIp": "127.0.0.1",
                "userAgent": SMOKE_USER_AGENT,
            },
            "requestId": "smoke",
            "routeKey": "$default",
            "stage": "$default",
            "time": "01/Jan/2026:00:00:00 +0000",
            "timeEpoch": 1767225600000,
        },
        "isBase64Encoded": False,
    }


def invoke_alias(function: str, alias: str, path: str, region: str, runner: Runner) -> InvokeResult:
    """Invoke function:alias once with a GET event for path, and judge the answer.

    Args:
        function: The function name.
        alias: The alias to invoke.
        path: The request path.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        Passed when the invoke succeeded without a function error and the response's statusCode is 200.
    """
    with tempfile.TemporaryDirectory() as scratch:
        response_path = Path(scratch) / "response.json"
        result = runner(
            [
                "aws",
                "lambda",
                "invoke",
                "--region",
                region,
                "--function-name",
                function,
                "--qualifier",
                alias,
                "--cli-binary-format",
                "raw-in-base64-out",
                "--payload",
                json.dumps(smoke_event(path), separators=(",", ":")),
                "--cli-read-timeout",
                "60",
                str(response_path),
            ]
        )
        if result.returncode != 0:
            detail = (
                result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
            )
            return InvokeResult(
                passed=False, detail=f"invoke failed: {detail}", denied=ACCESS_DENIED_MARKER in result.stderr
            )
        try:
            metadata: object = json.loads(result.stdout or "{}")
        except json.JSONDecodeError:
            metadata = {}
        function_error = metadata.get("FunctionError") if isinstance(metadata, dict) else None
        body = response_path.read_text() if response_path.exists() else ""
    if function_error:
        return InvokeResult(passed=False, detail=f"function error {function_error}: {body[:500]}")
    try:
        response: object = json.loads(body)
    except json.JSONDecodeError:
        return InvokeResult(passed=False, detail=f"a response that is not JSON: {body[:500]}")
    status = response.get("statusCode") if isinstance(response, dict) else None
    if status == 200:
        return InvokeResult(passed=True, detail="200")
    return InvokeResult(passed=False, detail=f"statusCode {status}: {body[:500]}")


def smoke_alias(
    function: str,
    alias: str,
    path: str,
    region: str,
    attempts: int,
    runner: Runner,
    sleeper: Sleeper,
    interval: float = 5.0,
) -> InvokeResult:
    """Invoke function:alias until it answers 200, up to attempts times, interval seconds apart.

    An AccessDeniedException is returned at once without retrying, since waiting does not grant access.

    Args:
        function: The function name.
        alias: The alias to invoke.
        path: The request path.
        region: The AWS region.
        attempts: How many times to try.
        runner: Runs the AWS CLI command.
        sleeper: Waits between attempts.
        interval: Seconds between attempts.

    Returns:
        The first passing result, or the last failing one.
    """
    result = InvokeResult(passed=False, detail="not invoked")
    for attempt in range(1, attempts + 1):
        result = invoke_alias(function, alias, path, region, runner)
        if result.passed:
            print(f"{function}:{alias} answered GET {path} with 200 on attempt {attempt}.")
            return result
        print(f"{function}:{alias} answered GET {path} with {result.detail} on attempt {attempt} of {attempts}.")
        if result.denied:
            return result
        if attempt < attempts:
            sleeper(interval)
    return result


def smoke(args: argparse.Namespace, runner: Runner, sleeper: Sleeper) -> str:
    """Smoke every alias of the named function this run deployed, by direct invoke.

    Args:
        args: Parsed smoke arguments.
        runner: Runs the AWS CLI command.
        sleeper: Waits between attempts.

    Returns:
        A one-line result for the job summary.

    Raises:
        SmokeError: The function is not a deploy target, or an alias did not answer 200.
    """
    if not args.path.startswith("/"):
        raise SmokeError(f"smoke-invoke-path must start with /, not {args.path!r}.")
    try:
        requested = load_targets(Path(args.requested))
        deployed = load_targets(Path(args.targets))
    except PresenceError as error:
        raise SmokeError(str(error)) from error
    if args.function not in requested:
        raise SmokeError(f"smoke-invoke-function {args.function} is not one of the deploy targets.")
    if args.function not in deployed:
        message = f"{args.function} was not deployed by this run, so the invoke smoke is skipped."
        print(f"::notice::{message}")
        return f"skipped, {message}"
    passed: list[str] = []
    for alias in deployed[args.function]:
        result = smoke_alias(args.function, alias, args.path, args.region, args.attempts, runner, sleeper)
        if result.passed:
            passed.append(f"{args.function}:{alias}")
            continue
        if result.denied:
            raise SmokeError(
                f"The deploy role may not invoke {args.function}:{alias}: {result.detail}."
                " Grant it lambda:InvokeFunction on the alias. The aliases have already moved."
            )
        raise SmokeError(
            f"{args.function}:{alias} did not answer GET {args.path} with 200: {result.detail}."
            " The aliases have already moved, so the rollback step moves them back."
        )
    return f"{', '.join(passed)} answered GET {args.path} with 200"


def load_publish_actions(path: Path) -> dict[str, str]:
    """Read the action each function's publish decision chose.

    Args:
        path: The decisions file publish-plan wrote.

    Returns:
        Each function name mapped to code, config or none.

    Raises:
        PreflightError: The file is not a JSON object of decisions with a string action.
    """
    document: object = json.loads(path.read_text())
    if not isinstance(document, dict):
        raise PreflightError(f"{path} is not a JSON object.")
    actions: dict[str, str] = {}
    for name, decision in document.items():
        action = decision.get("action") if isinstance(decision, dict) else None
        if not isinstance(name, str) or not isinstance(action, str):
            raise PreflightError(f"{path} must map each function name to a decision with an action.")
        actions[name] = action
    return actions


def preflight(args: argparse.Namespace, runner: Runner, sleeper: Sleeper) -> str:
    """Invoke the version this run published, by its number, before any alias moves to it.

    The event is the same GET the invoke smoke sends. The live alias is never invoked here, so a
    version that fails at startup or answers anything but 200 is caught while every alias still
    serves the previous version.

    Args:
        args: Parsed preflight arguments.
        runner: Runs the AWS CLI command.
        sleeper: Waits between attempts.

    Returns:
        A one-line result for the job summary.

    Raises:
        PreflightError: The inputs are malformed, or the published version did not answer 200.
    """
    if not args.path.startswith("/"):
        raise PreflightError(f"smoke-invoke-path must start with /, not {args.path!r}. No alias has moved.")
    try:
        requested = load_targets(Path(args.requested))
        deployed = load_targets(Path(args.targets))
        published = load_published(Path(args.published))
    except (PresenceError, VerifyError) as error:
        raise PreflightError(f"{error} No alias has moved.") from error
    if args.function not in requested:
        raise PreflightError(
            f"smoke-invoke-function {args.function} is not one of the deploy targets. No alias has moved."
        )
    if args.function not in deployed:
        message = f"{args.function} was not deployed by this run, so the pre-shift check is skipped."
        print(f"::notice::{message}")
        return f"skipped, {message}"
    if load_publish_actions(Path(args.decisions)).get(args.function) == "none":
        return f"skipped, {args.function} published nothing new, so none of its aliases move"
    if args.function not in published:
        raise PreflightError(f"{args.function} has no published version recorded. No alias has moved.")
    version = published[args.function].version
    result = smoke_alias(args.function, version, args.path, args.region, args.attempts, runner, sleeper)
    if result.passed:
        return f"{args.function} version {version} answered GET {args.path} with 200 before any alias moved"
    if result.denied:
        message = (
            f"The deploy role may not invoke {args.function} version {version}, so the pre-shift health check"
            f" did not run and the aliases move unchecked, as before 3.165.0. Grant it lambda:InvokeFunction on"
            f" {args.function}:* to turn the check on."
        )
        print(f"::warning::{message}")
        return f"NOT RUN, {message}"
    raise PreflightError(
        f"{args.function} version {version} did not answer GET {args.path} with 200: {result.detail}."
        f" The alias did not move: {', '.join(deployed[args.function])} still serve the previous version."
    )


def propagation_probe(args: argparse.Namespace, runner: Runner, sleeper: Sleeper) -> int:
    """Give an apply on the same commit time to reach the published version, before any alias moves.

    A policy attachment takes a while to reach a running function, so the version this run
    published is invoked until it answers 200. Only an enforced probe stops the deploy.

    Args:
        args: Parsed propagation-probe arguments.
        runner: Runs the AWS CLI command.
        sleeper: Waits between attempts.

    Returns:
        The process exit code.
    """
    try:
        line = preflight(args, runner, sleeper)
    except PreflightError as error:
        level = "error" if args.enforce else "warning"
        message = f"{error} The Terraform apply on this commit may not have propagated yet."
        print(f"::{level}::{message}", file=sys.stderr)
        return 1 if args.enforce else 0
    print(f"Propagation probe: {line}.")
    return 0


def settle_function(function: str, region: str, runner: Runner) -> None:
    """Wait until no update of the function is in progress.

    Args:
        function: The function name.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Raises:
        PublishError: The function did not settle.
    """
    waiter = ["aws", "lambda", "wait", "function-updated-v2", "--region", region, "--function-name", function]
    result = runner(waiter)
    if result.returncode != 0:
        raise PublishError(f"{function} did not settle: {' '.join(result.stderr.split())}")


def publish(args: argparse.Namespace, runner: Runner, sleeper: Sleeper) -> str:
    """Publish a version of one function, waiting out updates another writer has in flight.

    A Terraform apply on the same commit can start an update between the wait and the publish.
    Lambda refuses the publish with ResourceConflictException and changes nothing, so only that
    refusal is retried, after the function has settled again.

    Args:
        args: Parsed publish arguments. A code_sha256 publishes $LATEST as it is, and the S3
            object is published otherwise.
        runner: Runs the AWS CLI command.
        sleeper: Waits between attempts.

    Returns:
        The published version.

    Raises:
        PublishError: The function did not settle, or the publish was refused for another reason
            or on every attempt.
    """
    target = ["--region", args.region, "--function-name", args.function]
    if args.code_sha256:
        command = ["aws", "lambda", "publish-version", *target, "--code-sha256", args.code_sha256]
    else:
        command = ["aws", "lambda", "update-function-code", *target]
        command += ["--s3-bucket", args.s3_bucket, "--s3-key", args.s3_key]
        if args.s3_object_version:
            command += ["--s3-object-version", args.s3_object_version]
        command.append("--publish")
    command += ["--query", "Version", "--output", "text"]
    for attempt in range(1, PUBLISH_ATTEMPTS + 1):
        settle_function(args.function, args.region, runner)
        result = runner(command)
        if result.returncode == 0:
            return result.stdout.strip()
        reason = " ".join(result.stderr.split())
        if CONFLICT_MARKER not in reason:
            raise PublishError(reason)
        if attempt < PUBLISH_ATTEMPTS:
            print(
                f"Another update of {args.function} is in progress, on attempt {attempt} of {PUBLISH_ATTEMPTS}."
                " Waiting and retrying.",
                file=sys.stderr,
            )
            sleeper(attempt * PUBLISH_RETRY_SECONDS)
    raise PublishError(f"{args.function} still had another update in progress after {PUBLISH_ATTEMPTS} attempts.")


def load_moves(path: Path) -> list[AliasMove]:
    """Read the aliases a run moved, one JSON object per line.

    Args:
        path: The moved.jsonl file; a missing file means nothing moved.

    Returns:
        The moves, in the order they happened, each alias once.

    Raises:
        RollbackError: A line is not an object with function, alias, from and to strings.
    """
    if not path.exists():
        return []
    moves: list[AliasMove] = []
    seen: set[tuple[str, str]] = set()
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        entry: object = json.loads(line)
        fields = (
            [entry.get("function"), entry.get("alias"), entry.get("from"), entry.get("to")]
            if isinstance(entry, dict)
            else []
        )
        values = [value for value in fields if isinstance(value, str)]
        if len(values) != 4:
            raise RollbackError(f"{path} has a line that is not a move with function, alias, from and to.")
        function, alias, from_version, to_version = values
        if (function, alias) in seen:
            continue
        seen.add((function, alias))
        moves.append(AliasMove(function, alias, from_version, to_version))
    return moves


def load_in_flight(path: Path) -> tuple[str, AliasMove] | None:
    """Read the CodeDeploy deployment the move step left in flight, if any.

    Args:
        path: The canary-deployment.json file; a missing file means no deployment is in flight.

    Returns:
        The deployment id and the move it was making, or None.

    Raises:
        RollbackError: The file is not an object with deployment_id, function, alias, from and to strings.
    """
    if not path.exists():
        return None
    entry: object = json.loads(path.read_text())
    keys = ("deployment_id", "function", "alias", "from", "to")
    values = [entry.get(key) for key in keys] if isinstance(entry, dict) else []
    checked = [value for value in values if isinstance(value, str)]
    if len(checked) != len(keys):
        raise RollbackError(f"{path} is not a deployment with deployment_id, function, alias, from and to.")
    deployment_id, function, alias, from_version, to_version = checked
    return deployment_id, AliasMove(function, alias, from_version, to_version)


def stop_deployment(deployment_id: str, region: str, runner: Runner, sleeper: Sleeper, polls: int) -> str:
    """Stop a CodeDeploy deployment that is still running, with auto-rollback, and wait for it to end.

    Args:
        deployment_id: The deployment id.
        region: The AWS region.
        runner: Runs the AWS CLI command.
        sleeper: Waits between polls.
        polls: How many times to read the status after stopping, ten seconds apart.

    Returns:
        The deployment's last status read.
    """
    status_command = [
        "aws",
        "deploy",
        "get-deployment",
        "--region",
        region,
        "--deployment-id",
        deployment_id,
        "--query",
        "deploymentInfo.status",
        "--output",
        "text",
    ]
    first = runner(status_command)
    status = first.stdout.strip() if first.returncode == 0 else "Unknown"
    if status not in IN_FLIGHT_STATUSES and status != "Unknown":
        return status
    runner(
        [
            "aws",
            "deploy",
            "stop-deployment",
            "--region",
            region,
            "--deployment-id",
            deployment_id,
            "--auto-rollback-enabled",
            "--output",
            "json",
        ]
    )
    print(f"Stopped CodeDeploy deployment {deployment_id}, which was {status}, with auto-rollback.")
    for _ in range(polls):
        result = runner(status_command)
        status = result.stdout.strip() if result.returncode == 0 else "Unknown"
        if status not in IN_FLIGHT_STATUSES and status != "Unknown":
            return status
        sleeper(10.0)
    return status


def restore_alias(move: AliasMove, region: str, runner: Runner) -> str | None:
    """Point an alias back at the version it served before this run, with no weighted routing.

    Args:
        move: The move to undo.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        None when the alias reads back on its previous version, else why it does not.
    """
    update = runner(
        [
            "aws",
            "lambda",
            "update-alias",
            "--region",
            region,
            "--function-name",
            move.function,
            "--name",
            move.alias,
            "--function-version",
            move.from_version,
            "--routing-config",
            '{"AdditionalVersionWeights":{}}',
            "--output",
            "json",
        ]
    )
    if update.returncode != 0:
        detail = update.stderr.strip().splitlines()[-1] if update.stderr.strip() else f"exit code {update.returncode}"
        return f"UpdateAlias failed: {detail}"
    read = runner(
        [
            "aws",
            "lambda",
            "get-alias",
            "--region",
            region,
            "--function-name",
            move.function,
            "--name",
            move.alias,
            "--query",
            "FunctionVersion",
            "--output",
            "text",
        ]
    )
    served = read.stdout.strip() if read.returncode == 0 else ""
    if served != move.from_version:
        return f"it reads back as version {served or 'unknown'}"
    return None


def rollback(args: argparse.Namespace, runner: Runner, sleeper: Sleeper) -> tuple[int, str]:
    """Move every alias this run moved back to its previous version, stopping a canary still in flight.

    Args:
        args: Parsed rollback arguments.
        runner: Runs the AWS CLI command.
        sleeper: Waits between deployment polls.

    Returns:
        The exit code, 0 only when nothing had moved, and a one-line result for the job summary.

    Raises:
        RollbackError: The moved aliases or the in-flight deployment could not be read.
    """
    moves = load_moves(Path(args.moved))
    in_flight = load_in_flight(Path(args.canary_deployment)) if args.canary_deployment else None
    stopped = ""
    if in_flight is not None:
        deployment_id, move = in_flight
        status = stop_deployment(deployment_id, args.region, runner, sleeper, args.deployment_polls)
        stopped = f"CodeDeploy deployment {deployment_id} ended {status}; "
        if all((m.function, m.alias) != (move.function, move.alias) for m in moves):
            moves.append(move)
    if not moves:
        return 0, f"{stopped}no alias had moved, so nothing was rolled back"
    restored: list[AliasMove] = []
    failed: list[str] = []
    for move in moves:
        problem = restore_alias(move, args.region, runner)
        if problem is None:
            restored.append(move)
        else:
            failed.append(
                f"{move.function}:{move.alias} (from v{move.to_version} back to v{move.from_version}): {problem}"
            )
    if args.rolled_back_out:
        Path(args.rolled_back_out).write_text(
            "".join(
                json.dumps({"function": m.function, "alias": m.alias, "to": m.from_version}, separators=(",", ":"))
                + "\n"
                for m in restored
            )
        )
    done = "; ".join(f"{m.function}:{m.alias} from v{m.to_version} to v{m.from_version}" for m in restored)
    if failed:
        message = (
            f"The deploy failed after the shift and the rollback is incomplete. {stopped}"
            f"Rolled back: {done or 'none'}. NOT rolled back: {'; '.join(failed)}."
            " Run the rollback commands in the job summary."
        )
        print(f"::error::{message}")
        return 1, f"FAILED, {message}"
    message = (
        f"The deploy failed after the shift, so it was rolled back: {stopped}{done}."
        " The run fails; the rolled-back version never stays live."
    )
    print(f"::error::{message}")
    return 1, f"rolled back, {message}"


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Arguments after the program name.

    Returns:
        The parsed namespace, with command set to the subcommand that was given.
    """
    parser = argparse.ArgumentParser(description="Plan and verify a lambda-api deploy.")
    commands = parser.add_subparsers(dest="command", required=True)

    presence_parser = commands.add_parser("presence")
    presence_parser.add_argument("--targets", required=True)
    presence_parser.add_argument("--requested-out", required=True)
    presence_parser.add_argument("--region", required=True)
    presence_parser.add_argument("--environment", default="")
    presence_parser.add_argument("--require-deploy", action="store_true")
    presence_parser.add_argument("--allow-unprovisioned", action="store_true")

    verify_parser = commands.add_parser("verify")
    verify_parser.add_argument("--targets", required=True)
    verify_parser.add_argument("--published", required=True)
    verify_parser.add_argument("--region", required=True)
    verify_parser.add_argument("--source-code-hash", default="")

    publish_plan_parser = commands.add_parser("publish-plan")
    publish_plan_parser.add_argument("--targets", required=True)
    publish_plan_parser.add_argument("--region", required=True)
    publish_plan_parser.add_argument("--source-code-hash", default="")
    publish_plan_parser.add_argument("--out", required=True)

    smoke_parser = commands.add_parser("smoke")
    smoke_parser.add_argument("--targets", required=True)
    smoke_parser.add_argument("--requested", required=True)
    smoke_parser.add_argument("--function", required=True)
    smoke_parser.add_argument("--path", default="/health")
    smoke_parser.add_argument("--region", required=True)
    smoke_parser.add_argument("--attempts", type=int, default=6)
    smoke_parser.add_argument("--result-out", default="")

    preflight_parser = commands.add_parser("preflight")
    probe_parser = commands.add_parser("propagation-probe")
    for version_parser in (preflight_parser, probe_parser):
        version_parser.add_argument("--targets", required=True)
        version_parser.add_argument("--requested", required=True)
        version_parser.add_argument("--published", required=True)
        version_parser.add_argument("--decisions", required=True)
        version_parser.add_argument("--function", required=True)
        version_parser.add_argument("--path", default="/health")
        version_parser.add_argument("--region", required=True)
        version_parser.add_argument("--attempts", type=int, default=6)
    preflight_parser.add_argument("--result-out", default="")
    probe_parser.add_argument("--enforce", action="store_true")

    publish_parser = commands.add_parser("publish")
    publish_parser.add_argument("--function", required=True)
    publish_parser.add_argument("--region", required=True)
    publish_parser.add_argument("--code-sha256", default="")
    publish_parser.add_argument("--s3-bucket", default="")
    publish_parser.add_argument("--s3-key", default="")
    publish_parser.add_argument("--s3-object-version", default="")

    rollback_parser = commands.add_parser("rollback")
    rollback_parser.add_argument("--moved", required=True)
    rollback_parser.add_argument("--canary-deployment", default="")
    rollback_parser.add_argument("--region", required=True)
    rollback_parser.add_argument("--deployment-polls", type=int, default=30)
    rollback_parser.add_argument("--rolled-back-out", default="")
    rollback_parser.add_argument("--result-out", default="")

    return parser.parse_args(argv)


def main(argv: list[str], runner: Runner = aws_runner, sleeper: Sleeper = time.sleep) -> int:
    """Run one subcommand.

    Args:
        argv: Arguments after the program name.
        runner: Runs the AWS CLI command.
        sleeper: Waits between smoke attempts and deployment polls.

    Returns:
        The process exit code.
    """
    args = parse_args(argv)
    if args.command == "publish":
        try:
            print(publish(args, runner, sleeper))
        except PublishError as error:
            print(f"::error::{error}", file=sys.stderr)
            return 1
        return 0
    if args.command == "propagation-probe":
        return propagation_probe(args, runner, sleeper)
    if args.command == "preflight":
        code = 0
        try:
            line = preflight(args, runner, sleeper)
        except PreflightError as error:
            code = 1
            line = f"FAILED, {error}"
            print(f"::error::{error}", file=sys.stderr)
        if args.result_out:
            Path(args.result_out).write_text(f"preflight={line}\n")
        return code
    if args.command == "rollback":
        try:
            code, line = rollback(args, runner, sleeper)
        except RollbackError as error:
            code = 1
            line = f"FAILED, {error} Run the rollback commands in the job summary."
            print(f"::error::{line}", file=sys.stderr)
        if args.result_out:
            Path(args.result_out).write_text(f"rollback={line}\n")
        return code
    if args.command == "smoke":
        code = 0
        try:
            line = smoke(args, runner, sleeper)
        except SmokeError as error:
            code = 1
            line = f"FAILED, {error}"
            print(f"::error::{error}", file=sys.stderr)
        if args.result_out:
            Path(args.result_out).write_text(f"invoke={line}\n")
        return code
    if args.command in {"publish-plan", "verify"}:
        try:
            if args.command == "publish-plan":
                publish_plan(args, runner)
            else:
                verify(args, runner)
        except (PublishPlanError, VerifyError) as error:
            print(f"::error::{error}", file=sys.stderr)
            return 1
        return 0
    try:
        plan = presence(args, runner)
    except PresenceError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    write_outputs(plan.outputs())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
