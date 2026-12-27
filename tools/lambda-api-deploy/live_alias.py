"""Check that live Lambda aliases serve the configuration Terraform applied, and publish configuration-only lag.

With the lambda-api module's code_delivery ci, Terraform owns a function's configuration but
updates only $LATEST; an alias keeps serving the last version a deploy published. This tool runs
after the Terraform runs and the deploys on a commit have finished, so nothing else is writing the
function. For each alias it compares the version it serves with $LATEST. When they differ only in
configuration, and no canary is shifting traffic, it publishes $LATEST pinned to the code and
revision it read and moves the alias with the alias's revision, so a concurrent deploy makes it
fail rather than overwrite. Any lag it cannot close fails the run.

A backend deploy can still be in its CodeDeploy canary when the check starts: $LATEST already holds
the new code while the alias serves the old version. Given the lambda-api module's canary output,
the check first waits, up to a bound, for every deployment in flight on that deployment group to
finish, and only then compares. A canary that rolled back leaves the alias on the old code and
still fails.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from deploy_targets import configuration_drift

NOT_FOUND_MARKER = "(ResourceNotFoundException)"
PLACEHOLDER = "unpublished"
PUBLISH_DESCRIPTION = "Terraform configuration published by e2e live alias reconcile"
ACCESS_DENIED_MARKER = "AccessDenied"
ACTIVE_DEPLOYMENT_STATUSES = ("Created", "Queued", "InProgress", "Ready")

LAMBDA_ARN = re.compile(
    r"arn:aws[a-z-]*:lambda:[a-z0-9-]+:[0-9]{12}:function:(?P<name>[A-Za-z0-9_-]+)(?::(?P<qualifier>[A-Za-z0-9_$-]+))?"
)

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
Clock = Callable[[], float]
Sleeper = Callable[[float], None]
Status = Literal["in-sync", "reconciled", "lagging", "skipped"]


class LiveAliasError(Exception):
    """A read or write failed, or an input is malformed, so the aliases could not be checked."""


@dataclass(frozen=True)
class AliasState:
    """Where an alias points.

    Attributes:
        version: The version it serves.
        weighted: True when its routing config sends traffic to another version too.
        revision_id: The alias revision, which UpdateAlias is pinned to.
    """

    version: str
    weighted: bool
    revision_id: str


@dataclass(frozen=True)
class AliasResult:
    """What the check found, and did, for one alias.

    Attributes:
        function: The function name.
        alias: The alias name.
        status: in-sync, reconciled, lagging or skipped.
        detail: One line saying why, naming fields but never their values.
    """

    function: str
    alias: str
    status: Status
    detail: str


@dataclass
class Reconciler:
    """Checks and reconciles aliases, publishing each function at most once per run.

    Attributes:
        region: The AWS region.
        reconcile: False only reports lag; True also publishes configuration-only lag.
        runner: Runs the AWS CLI command.
        published: Function name mapped to the version this run published for it.
    """

    region: str
    reconcile: bool
    runner: Runner
    published: dict[str, str] = field(default_factory=dict)

    def call(self, command: Sequence[str], what: str) -> dict[str, object] | None:
        """Run an AWS CLI command that prints a JSON object.

        Args:
            command: The command after `aws`, without region or output flags.
            what: What is being read or written, for the error message.

        Returns:
            The parsed object, or None when AWS answered ResourceNotFoundException.

        Raises:
            LiveAliasError: The command failed for any other reason or printed no JSON object.
        """
        result = self.runner(["aws", *command, "--region", self.region, "--output", "json"])
        if result.returncode != 0:
            if NOT_FOUND_MARKER in result.stderr:
                return None
            detail = (
                result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
            )
            raise LiveAliasError(f"Could not {what}: {detail}")
        try:
            parsed: object = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as error:
            raise LiveAliasError(f"Could not {what}: the answer is not JSON.") from error
        if not isinstance(parsed, dict):
            raise LiveAliasError(f"Could not {what}: the answer is not a JSON object.")
        return {str(key): value for key, value in parsed.items()}

    def configuration(self, function: str, qualifier: str) -> dict[str, object] | None:
        """Read one version's configuration.

        Args:
            function: The function name.
            qualifier: The version, or $LATEST.

        Returns:
            The configuration, or None when the function or version does not exist.
        """
        return self.call(
            [
                "lambda",
                "get-function-configuration",
                "--function-name",
                function,
                "--qualifier",
                qualifier,
            ],
            f"read the configuration of {function} {qualifier}",
        )

    def settled_latest(self, function: str) -> dict[str, object] | None:
        """Read $LATEST, first waiting out an update still in progress.

        Args:
            function: The function name.

        Returns:
            The configuration of $LATEST, or None when the function does not exist.

        Raises:
            LiveAliasError: The wait failed.
        """
        latest = self.configuration(function, "$LATEST")
        if latest is None or latest.get("LastUpdateStatus") != "InProgress":
            return latest
        result = self.runner(
            [
                "aws",
                "lambda",
                "wait",
                "function-updated-v2",
                "--region",
                self.region,
                "--function-name",
                function,
            ]
        )
        if result.returncode != 0:
            raise LiveAliasError(f"Could not wait for the update of {function} $LATEST to finish.")
        return self.configuration(function, "$LATEST")

    def alias(self, function: str, alias: str) -> AliasState | None:
        """Read where an alias points.

        Args:
            function: The function name.
            alias: The alias name.

        Returns:
            The alias state, or None when the alias does not exist.

        Raises:
            LiveAliasError: The read failed or named no version.
        """
        answer = self.call(
            ["lambda", "get-alias", "--function-name", function, "--name", alias],
            f"read alias {alias} of {function}",
        )
        if answer is None:
            return None
        version = answer.get("FunctionVersion")
        if not isinstance(version, str) or not version:
            raise LiveAliasError(f"Alias {alias} of {function} names no version.")
        routing = answer.get("RoutingConfig")
        weights = routing.get("AdditionalVersionWeights") if isinstance(routing, dict) else None
        return AliasState(
            version=version,
            weighted=bool(weights),
            revision_id=str(answer.get("RevisionId", "")),
        )

    def publish(self, function: str, latest: Mapping[str, object]) -> str:
        """Publish $LATEST as read, once per function, and wait until the version is active.

        Args:
            function: The function name.
            latest: The configuration of $LATEST the decision was made on.

        Returns:
            The published version.

        Raises:
            LiveAliasError: The publish failed, for example because a deploy changed $LATEST since it was read.
        """
        if function in self.published:
            return self.published[function]
        answer = self.call(
            [
                "lambda",
                "publish-version",
                "--function-name",
                function,
                "--code-sha256",
                str(latest.get("CodeSha256", "")),
                "--revision-id",
                str(latest.get("RevisionId", "")),
                "--description",
                PUBLISH_DESCRIPTION,
            ],
            f"publish {function} $LATEST (a deploy may have changed it since it was read)",
        )
        version = answer.get("Version") if answer else None
        if not isinstance(version, str) or not version.isdigit():
            raise LiveAliasError(f"Publishing {function} returned no version number.")
        result = self.runner(
            [
                "aws",
                "lambda",
                "wait",
                "published-version-active",
                "--region",
                self.region,
                "--function-name",
                function,
                "--qualifier",
                version,
            ]
        )
        if result.returncode != 0:
            raise LiveAliasError(f"Version {version} of {function} did not become active.")
        self.published[function] = version
        return version

    def move(self, function: str, alias: str, state: AliasState, version: str) -> None:
        """Point an alias at a version, pinned to the alias revision that was read.

        Args:
            function: The function name.
            alias: The alias name.
            state: The alias as it was read.
            version: The version to serve.

        Raises:
            LiveAliasError: The update failed, for example because a deploy moved the alias since it was read.
        """
        self.call(
            [
                "lambda",
                "update-alias",
                "--function-name",
                function,
                "--name",
                alias,
                "--function-version",
                version,
                "--revision-id",
                state.revision_id,
            ],
            f"move alias {alias} of {function} to version {version} (a deploy may have moved it since it was read)",
        )

    def check(self, function: str, alias: str) -> AliasResult:
        """Check one alias against $LATEST, and publish configuration-only lag when reconciling.

        Args:
            function: The function name.
            alias: The alias name.

        Returns:
            What was found and done.

        Raises:
            LiveAliasError: A read or write failed.
        """
        latest = self.settled_latest(function)
        if latest is None:
            return AliasResult(
                function,
                alias,
                "skipped",
                "the function does not exist, so nothing serves it.",
            )
        state = self.alias(function, alias)
        if state is None:
            return AliasResult(
                function,
                alias,
                "skipped",
                "the alias does not exist, so nothing serves it.",
            )
        if state.version == "$LATEST":
            return AliasResult(function, alias, "in-sync", "serves $LATEST.")
        served = self.configuration(function, state.version)
        if served is None:
            raise LiveAliasError(f"{function}:{alias} points at version {state.version}, which does not exist.")
        drift = configuration_drift(latest, served)
        if not drift:
            return AliasResult(function, alias, "in-sync", f"version {state.version} matches $LATEST.")
        fields = ", ".join(drift)
        lag = f"version {state.version} differs from $LATEST in {fields}"
        if "CodeSha256" in drift:
            return AliasResult(
                function,
                alias,
                "lagging",
                f"{lag}. The code differs, so this is not configuration-only lag: a deploy did not finish, or a"
                " canary rolled back while $LATEST kept the new code. Deploy the intended code; e2e never promotes it.",
            )
        if state.weighted:
            return AliasResult(
                function,
                alias,
                "lagging",
                f"{lag}, and a canary is still shifting traffic. Let it finish, then re-run e2e.",
            )
        if not self.reconcile:
            return AliasResult(
                function,
                alias,
                "lagging",
                f"{lag}. Terraform changed $LATEST but no version carries it; re-run the deploy, or turn"
                " live-alias-reconcile on.",
            )
        version = self.publish(function, latest)
        self.move(function, alias, state, version)
        after = self.alias(function, alias)
        if after is None or after.version != version:
            raise LiveAliasError(f"{function}:{alias} did not move to version {version}.")
        return AliasResult(
            function,
            alias,
            "reconciled",
            f"{lag}; published version {version} and moved the alias from {state.version}.",
        )


@dataclass(frozen=True)
class Canary:
    """The CodeDeploy deployment group that shifts an alias, from the lambda-api module's canary output.

    Attributes:
        application: The CodeDeploy application name.
        deployment_group: The deployment group name.
        function: The function whose alias it shifts.
        alias: The alias it shifts.
    """

    application: str
    deployment_group: str
    function: str
    alias: str


def parse_canary(text: str, source: str) -> Canary | None:
    """Parse the lambda-api module's canary output.

    Args:
        text: The JSON, empty, null or the Platform placeholder for none.
        source: Where it came from, for the error message.

    Returns:
        The canary, or None when there is none.

    Raises:
        LiveAliasError: The text is not a JSON object naming the application, deployment group, function and alias.
    """
    stripped = text.strip()
    if not stripped or stripped in {"null", PLACEHOLDER}:
        return None
    try:
        parsed: object = json.loads(stripped)
    except json.JSONDecodeError as error:
        raise LiveAliasError(f"{source} is not JSON.") from error
    if parsed is None:
        return None
    keys = ("application_name", "deployment_group_name", "function_name", "alias_name")
    if not isinstance(parsed, dict):
        raise LiveAliasError(f"{source} must be the lambda-api module's canary output, a JSON object.")
    values = [parsed.get(key) for key in keys]
    strings = [value for value in values if isinstance(value, str) and value]
    if len(strings) != len(keys):
        raise LiveAliasError(f"{source} must name {', '.join(keys)} as non-empty strings.")
    return Canary(*strings)


@dataclass
class CanaryWaiter:
    """Waits, up to a bound, for the CodeDeploy deployments in flight on a canary's deployment group.

    Attributes:
        region: The AWS region.
        runner: Runs the AWS CLI command.
        reconciler: Reads the alias when the deployments cannot be listed.
        wait_seconds: How long to wait in all before comparing anyway.
        poll_seconds: How long to sleep between reads.
        clock: Monotonic seconds.
        sleep: Sleeps for a number of seconds.
    """

    region: str
    runner: Runner
    reconciler: Reconciler
    wait_seconds: float
    poll_seconds: float
    clock: Clock = time.monotonic
    sleep: Sleeper = time.sleep

    def active(self, canary: Canary) -> list[str] | None:
        """List the deployments in flight on the canary's deployment group.

        Args:
            canary: The canary.

        Returns:
            The deployment ids, or None when the role may not list them.

        Raises:
            LiveAliasError: The list failed for another reason.
        """
        result = self.runner(
            [
                "aws",
                "deploy",
                "list-deployments",
                "--application-name",
                canary.application,
                "--deployment-group-name",
                canary.deployment_group,
                "--include-only-statuses",
                *ACTIVE_DEPLOYMENT_STATUSES,
                "--region",
                self.region,
                "--output",
                "json",
            ]
        )
        if result.returncode != 0:
            if ACCESS_DENIED_MARKER in result.stderr:
                return None
            detail = (
                result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
            )
            raise LiveAliasError(
                f"Could not list the deployments of {canary.application}/{canary.deployment_group}: {detail}"
            )
        try:
            parsed: object = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as error:
            raise LiveAliasError(
                f"Could not list the deployments of {canary.application}/{canary.deployment_group}: the answer is not"
                " JSON."
            ) from error
        ids = parsed.get("deployments") if isinstance(parsed, dict) else None
        return [str(item) for item in ids] if isinstance(ids, list) else []

    def status(self, deployment: str) -> str:
        """Read a deployment's status.

        Args:
            deployment: The deployment id.

        Returns:
            The status, or unknown when the answer names none.
        """
        answer = self.reconciler.call(
            ["deploy", "get-deployment", "--deployment-id", deployment],
            f"read deployment {deployment}",
        )
        info = answer.get("deploymentInfo") if answer else None
        status = info.get("status") if isinstance(info, dict) else None
        return status if isinstance(status, str) and status else "unknown"

    def wait(self, canary: Canary) -> str:
        """Wait for the deployments in flight on the canary's group, or for the alias to stop shifting.

        Args:
            canary: The canary.

        Returns:
            A note saying what was waited for and how it ended.

        Raises:
            LiveAliasError: A read failed.
        """
        group = f"{canary.application}/{canary.deployment_group}"
        started = self.clock()
        deadline = started + self.wait_seconds
        seen: list[str] = []
        while True:
            ids = self.active(canary)
            if ids is None:
                return self.wait_for_alias(canary, group, deadline)
            seen.extend(item for item in ids if item not in seen)
            if not ids:
                if not seen:
                    return f"No CodeDeploy deployment was in flight on {group}."
                ended = ", ".join(f"{item} {self.status(item)}" for item in seen)
                return f"Waited {round(self.clock() - started)}s for the canary on {group}: {ended}."
            if self.clock() >= deadline:
                return (
                    f"CodeDeploy deployment {', '.join(ids)} on {group} was still in flight after"
                    f" {round(self.wait_seconds)}s, so the aliases were compared mid-canary."
                )
            self.sleep(self.poll_seconds)

    def wait_for_alias(self, canary: Canary, group: str, deadline: float) -> str:
        """Wait while the canary's alias routes a share of traffic to another version.

        Args:
            canary: The canary.
            group: The application and deployment group, for the note.
            deadline: Monotonic seconds past which the wait stops.

        Returns:
            A note naming the permission the role lacks, and how the alias wait ended.

        Raises:
            LiveAliasError: The alias read failed.
        """
        denied = (
            f"The e2e role may not call codedeploy:ListDeployments on deployment group {group}, so an in-flight"
            " canary is detected only from the alias's weighted routing."
        )
        while True:
            state = self.reconciler.alias(canary.function, canary.alias)
            if state is None or not state.weighted:
                return denied
            if self.clock() >= deadline:
                return f"{denied} {canary.function}:{canary.alias} was still weighted after {round(self.wait_seconds)}s."
            self.sleep(self.poll_seconds)


def parse_targets(text: str, source: str) -> dict[str, list[str]]:
    """Parse a JSON object of function name to alias list, as the lambda-api module's deploy_targets output renders it.

    Args:
        text: The JSON, empty or the Platform placeholder for none.
        source: Where it came from, for the error message.

    Returns:
        The targets; empty for empty text or the placeholder.

    Raises:
        LiveAliasError: The text is not a JSON object of string lists.
    """
    stripped = text.strip()
    if not stripped or stripped == PLACEHOLDER:
        return {}
    try:
        parsed: object = json.loads(stripped)
    except json.JSONDecodeError as error:
        raise LiveAliasError(f"{source} is not JSON.") from error
    if not isinstance(parsed, dict):
        raise LiveAliasError(f"{source} is not a JSON object of function name to alias list.")
    targets: dict[str, list[str]] = {}
    for name, aliases in parsed.items():
        if not isinstance(name, str) or not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
            raise LiveAliasError(f"{source} must map each function name to a list of alias names.")
        targets[name] = [str(alias) for alias in aliases]
    return targets


def integration_targets(
    integrations: Sequence[object],
) -> tuple[dict[str, list[str]], list[str]]:
    """Find the Lambda aliases an HTTP API's integrations invoke.

    Args:
        integrations: The Items of apigatewayv2 get-integrations.

    Returns:
        The aliases found, as targets, and notes on Lambda integrations that name no alias.
    """
    targets: dict[str, list[str]] = {}
    notes: list[str] = []
    for item in integrations:
        uri = item.get("IntegrationUri") if isinstance(item, dict) else None
        match = LAMBDA_ARN.search(uri) if isinstance(uri, str) else None
        if match is None:
            continue
        name = match.group("name")
        qualifier = match.group("qualifier")
        if not qualifier or qualifier == "$LATEST" or qualifier.isdigit():
            notes.append(
                f"{name} is integrated as {qualifier or '$LATEST'}, not through an alias, so it is not checked."
            )
            continue
        aliases = targets.setdefault(name, [])
        if qualifier not in aliases:
            aliases.append(qualifier)
    return targets, notes


def gateway_targets(api_id: str, region: str, runner: Runner) -> tuple[dict[str, list[str]], list[str]]:
    """Read the aliases the HTTP API routes traffic to.

    Args:
        api_id: The API Gateway v2 api id; empty skips the read.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        The aliases found, as targets, and notes on integrations that name no alias.

    Raises:
        LiveAliasError: The read failed.
    """
    if not api_id:
        return {}, []
    result = runner(
        [
            "aws",
            "apigatewayv2",
            "get-integrations",
            "--api-id",
            api_id,
            "--region",
            region,
            "--output",
            "json",
        ]
    )
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
        raise LiveAliasError(
            f"Could not read the integrations of API {api_id}: {detail}. The e2e role needs apigateway:GET on the API."
        )
    try:
        parsed: object = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as error:
        raise LiveAliasError(f"Could not read the integrations of API {api_id}: the answer is not JSON.") from error
    items = parsed.get("Items") if isinstance(parsed, dict) else None
    return integration_targets(items if isinstance(items, list) else [])


def merge_targets(*sources: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """Union several target maps, keeping first-seen order.

    Args:
        sources: The target maps.

    Returns:
        Every function with every alias any source names.
    """
    merged: dict[str, list[str]] = {}
    for source in sources:
        for function, aliases in source.items():
            known = merged.setdefault(function, [])
            known.extend(alias for alias in aliases if alias not in known)
    return merged


def summary(results: Sequence[AliasResult], notes: Sequence[str]) -> str:
    """Render the results as a markdown job summary.

    Args:
        results: One result per alias.
        notes: Notes on what was not checked.

    Returns:
        The markdown.
    """
    lines = [
        "### Live alias configuration",
        "",
        "| Function | Alias | Result | Detail |",
        "| --- | --- | --- | --- |",
    ]
    lines.extend(f"| `{r.function}` | `{r.alias}` | {r.status} | {r.detail} |" for r in results)
    if not results:
        lines.append("| - | - | - | No Lambda alias was found to check. |")
    lines.extend(["", *[f"- {note}" for note in notes]] if notes else [])
    return "\n".join(lines) + "\n"


def run(
    args: argparse.Namespace,
    runner: Runner,
    clock: Clock = time.monotonic,
    sleep: Sleeper = time.sleep,
) -> tuple[list[AliasResult], list[str]]:
    """Resolve the targets, wait out a canary in flight, then check and reconcile every alias.

    Args:
        args: Parsed arguments.
        runner: Runs the AWS CLI command.
        clock: Monotonic seconds, for the canary wait.
        sleep: Sleeps between canary reads.

    Returns:
        One result per alias, and notes on integrations that were not checked.

    Raises:
        LiveAliasError: An input is malformed or a read or write failed.
    """
    explicit = parse_targets(args.targets, "live-alias-targets")
    variable = parse_targets(args.variable_targets, "vars.LAMBDA_DEPLOY_TARGETS")
    canary = parse_canary(args.canary, "live-alias-canary")
    discovered, notes = gateway_targets(args.api_id, args.region, runner)
    targets = merge_targets(explicit, variable, discovered)
    reconciler = Reconciler(region=args.region, reconcile=args.reconcile, runner=runner)
    if canary is not None:
        waiter = CanaryWaiter(
            region=args.region,
            runner=runner,
            reconciler=reconciler,
            wait_seconds=args.canary_wait_minutes * 60,
            poll_seconds=args.canary_poll_seconds,
            clock=clock,
            sleep=sleep,
        )
        notes.append(waiter.wait(canary))
    results = [reconciler.check(function, alias) for function, aliases in targets.items() for alias in aliases]
    return results, notes


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Arguments after the program name.

    Returns:
        The parsed namespace.
    """
    parser = argparse.ArgumentParser(description="Check, and reconcile, live alias configuration against $LATEST.")
    parser.add_argument("--region", required=True)
    parser.add_argument("--targets", default="")
    parser.add_argument("--variable-targets", default="")
    parser.add_argument("--api-id", default="")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--canary", default="")
    parser.add_argument("--canary-wait-minutes", type=non_negative, default=15)
    parser.add_argument("--canary-poll-seconds", type=non_negative, default=15)
    return parser.parse_args(list(argv))


def non_negative(text: str) -> int:
    """Parse a whole number of at least zero.

    Args:
        text: The argument.

    Returns:
        The number.

    Raises:
        argparse.ArgumentTypeError: The text is not a whole number of at least zero.
    """
    if not text.isdigit():
        raise argparse.ArgumentTypeError(f"must be a whole number of at least 0, got {text!r}")
    return int(text)


def aws_runner(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run an AWS CLI command and capture its output.

    Args:
        command: The command and its arguments.

    Returns:
        The completed process, whatever its exit code.
    """
    return subprocess.run(list(command), capture_output=True, text=True, check=False)


def main(
    argv: Sequence[str],
    runner: Runner = aws_runner,
    clock: Clock = time.monotonic,
    sleep: Sleeper = time.sleep,
) -> int:
    """Run the check, write the job summary, and annotate every alias that still lags.

    Args:
        argv: Arguments after the program name.
        runner: Runs the AWS CLI command.
        clock: Monotonic seconds, for the canary wait.
        sleep: Sleeps between canary reads.

    Returns:
        0 when every alias serves $LATEST's configuration, 1 otherwise.
    """
    args = parse_args(argv)
    try:
        results, notes = run(args, runner, clock, sleep)
    except LiveAliasError as error:
        print(
            f"::error::{error} The live aliases were not all checked, so e2e cannot pass.",
            file=sys.stderr,
        )
        return 1
    for note in notes:
        print(f"::notice::{note}")
    for result in results:
        line = f"{result.function}:{result.alias} {result.status}: {result.detail}"
        if result.status == "lagging":
            print(f"::error::{line}", file=sys.stderr)
        else:
            print(line)
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with Path(target).open("a") as handle:
            handle.write(summary(results, notes))
    return 1 if any(result.status == "lagging" for result in results) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
