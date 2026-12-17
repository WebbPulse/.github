"""Behaviour of tools/lambda-api-deploy/live_alias.py, the live alias check e2e.yml runs before the suite."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "lambda-api-deploy"))

import live_alias as subject  # noqa: E402

NOT_FOUND = "An error occurred (ResourceNotFoundException) when calling the GetAlias operation: not found"
ACCESS_DENIED = "An error occurred (AccessDeniedException) when calling the GetIntegrations operation: denied"
PRECONDITION = "An error occurred (PreconditionFailedException) when calling the PublishVersion operation: revision"
ACCOUNT = "1" * 12


def configuration(code: str = "code-a", issuer: str = "new", revision: str = "rev-latest") -> dict[str, object]:
    """Build a GetFunctionConfiguration answer.

    Args:
        code: The CodeSha256.
        issuer: The IDENTITY_ISSUER environment value.
        revision: The RevisionId.

    Returns:
        The configuration.
    """
    return {
        "CodeSha256": code,
        "Environment": {"Variables": {"IDENTITY_ISSUER": issuer}},
        "MemorySize": 512,
        "RevisionId": revision,
        "LastUpdateStatus": "Successful",
    }


class FakeLambda:
    """A Lambda function with versions and aliases, answering the AWS CLI commands the tool runs."""

    def __init__(
        self,
        latest: dict[str, object],
        versions: dict[str, dict[str, object]],
        aliases: dict[str, tuple[str, bool]],
        integrations: list[dict[str, object]] | None = None,
    ) -> None:
        """Store the function's state.

        Args:
            latest: The configuration of $LATEST.
            versions: Published version mapped to its configuration.
            aliases: Alias name mapped to its version and whether a canary weights it.
            integrations: The API's integrations; None makes get-integrations fail with access denied.
        """
        self.latest = latest
        self.versions = versions
        self.aliases = aliases
        self.integrations = integrations
        self.calls: list[list[str]] = []
        self.publish_error = ""

    def __call__(self, command: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        """Answer one command.

        Args:
            command: The AWS CLI command.

        Returns:
            The process result.
        """
        arguments = list(command)
        self.calls.append(arguments)
        operation = arguments[2]

        def flag(name: str) -> str:
            return arguments[arguments.index(name) + 1]

        def ok(answer: object) -> "subprocess.CompletedProcess[str]":
            return subprocess.CompletedProcess(arguments, 0, stdout=json.dumps(answer), stderr="")

        def fail(stderr: str) -> "subprocess.CompletedProcess[str]":
            return subprocess.CompletedProcess(arguments, 254, stdout="", stderr=stderr)

        if operation == "get-integrations":
            return fail(ACCESS_DENIED) if self.integrations is None else ok({"Items": self.integrations})
        if operation == "wait":
            return ok({})
        if operation == "get-function-configuration":
            qualifier = flag("--qualifier")
            if qualifier == "$LATEST":
                return ok(self.latest)
            return ok(self.versions[qualifier]) if qualifier in self.versions else fail(NOT_FOUND)
        if operation == "get-alias":
            name = flag("--name")
            if name not in self.aliases:
                return fail(NOT_FOUND)
            version, weighted = self.aliases[name]
            routing = {"AdditionalVersionWeights": {"9": 0.1}} if weighted else {}
            return ok(
                {
                    "FunctionVersion": version,
                    "RoutingConfig": routing,
                    "RevisionId": f"alias-{version}",
                }
            )
        if operation == "publish-version":
            if self.publish_error:
                return fail(self.publish_error)
            version = str(max([int(v) for v in self.versions] or [0]) + 1)
            self.versions[version] = dict(self.latest)
            return ok({"Version": version})
        if operation == "update-alias":
            name = flag("--name")
            self.aliases[name] = (flag("--function-version"), False)
            return ok({})
        raise AssertionError(f"unexpected command {arguments}")

    def operations(self) -> list[str]:
        """List the operations run, in order.

        Returns:
            The operation names.
        """
        return [call[2] for call in self.calls]


def reconciler(fake: FakeLambda, reconcile: bool = True) -> subject.Reconciler:
    """Build a reconciler over a fake.

    Args:
        fake: The fake Lambda.
        reconcile: Whether configuration-only lag is published.

    Returns:
        The reconciler.
    """
    return subject.Reconciler(region="us-west-2", reconcile=reconcile, runner=fake)


class CheckTests(unittest.TestCase):
    """Reconciler.check."""

    def test_in_sync_alias_is_left_alone(self) -> None:
        """An alias whose version matches $LATEST is in sync and nothing is written."""
        fake = FakeLambda(configuration(), {"1": configuration(revision="r1")}, {"live": ("1", False)})
        result = reconciler(fake).check("app-api", "live")
        self.assertEqual(result.status, "in-sync")
        self.assertNotIn("publish-version", fake.operations())
        self.assertNotIn("update-alias", fake.operations())

    def test_configuration_only_lag_is_published_and_the_alias_moved(self) -> None:
        """A Terraform-only change is published pinned to $LATEST's code and revision, and the alias moved."""
        fake = FakeLambda(
            configuration(issuer="https://issuer.example"),
            {"1": configuration(issuer="https://stale.example")},
            {"live": ("1", False)},
        )
        result = reconciler(fake).check("app-api", "live")
        self.assertEqual(result.status, "reconciled")
        self.assertIn("Environment", result.detail)
        self.assertNotIn("example", result.detail)
        self.assertEqual(fake.aliases["live"], ("2", False))
        publish = next(call for call in fake.calls if call[2] == "publish-version")
        self.assertEqual(publish[publish.index("--code-sha256") + 1], "code-a")
        self.assertEqual(publish[publish.index("--revision-id") + 1], "rev-latest")
        update = next(call for call in fake.calls if call[2] == "update-alias")
        self.assertEqual(update[update.index("--revision-id") + 1], "alias-1")

    def test_check_only_mode_reports_lag_without_writing(self) -> None:
        """With reconcile off, configuration lag fails and nothing is published."""
        fake = FakeLambda(
            configuration(issuer="new"),
            {"1": configuration(issuer="old")},
            {"live": ("1", False)},
        )
        result = reconciler(fake, reconcile=False).check("app-api", "live")
        self.assertEqual(result.status, "lagging")
        self.assertNotIn("publish-version", fake.operations())

    def test_code_lag_is_never_promoted(self) -> None:
        """When the code differs too, the alias is not moved: $LATEST may hold a rolled-back build."""
        fake = FakeLambda(
            configuration(code="code-b"),
            {"1": configuration(code="code-a")},
            {"live": ("1", False)},
        )
        result = reconciler(fake).check("app-api", "live")
        self.assertEqual(result.status, "lagging")
        self.assertIn("CodeSha256", result.detail)
        self.assertNotIn("publish-version", fake.operations())

    def test_canary_in_flight_is_not_interrupted(self) -> None:
        """An alias with weighted routing is reported, not moved."""
        fake = FakeLambda(
            configuration(issuer="new"),
            {"1": configuration(issuer="old")},
            {"live": ("1", True)},
        )
        result = reconciler(fake).check("app-api", "live")
        self.assertEqual(result.status, "lagging")
        self.assertIn("canary", result.detail)
        self.assertNotIn("update-alias", fake.operations())

    def test_missing_alias_is_skipped(self) -> None:
        """An alias that does not exist serves nothing and is skipped."""
        fake = FakeLambda(configuration(), {}, {})
        self.assertEqual(reconciler(fake).check("app-api", "live").status, "skipped")

    def test_alias_on_latest_is_in_sync(self) -> None:
        """An alias on $LATEST always serves the current configuration."""
        fake = FakeLambda(configuration(), {}, {"live": ("$LATEST", False)})
        self.assertEqual(reconciler(fake).check("app-api", "live").status, "in-sync")

    def test_a_concurrent_deploy_fails_the_publish(self) -> None:
        """A publish rejected because $LATEST changed since it was read raises instead of moving anything."""
        fake = FakeLambda(
            configuration(issuer="new"),
            {"1": configuration(issuer="old")},
            {"live": ("1", False)},
        )
        fake.publish_error = PRECONDITION
        with self.assertRaisesRegex(subject.LiveAliasError, "PreconditionFailedException"):
            reconciler(fake).check("app-api", "live")
        self.assertEqual(fake.aliases["live"], ("1", False))

    def test_two_aliases_share_one_publish(self) -> None:
        """Two lagging aliases of one function move to the same newly published version."""
        fake = FakeLambda(
            configuration(issuer="new"),
            {"1": configuration(issuer="old")},
            {"live": ("1", False), "warm": ("1", False)},
        )
        checker = reconciler(fake)
        checker.check("app-api", "live")
        checker.check("app-api", "warm")
        self.assertEqual(fake.operations().count("publish-version"), 1)
        self.assertEqual(fake.aliases["warm"], ("2", False))

    def test_update_in_progress_is_waited_out(self) -> None:
        """A $LATEST still updating is waited for before it is compared."""
        latest = configuration()
        latest["LastUpdateStatus"] = "InProgress"
        fake = FakeLambda(latest, {"1": configuration()}, {"live": ("1", False)})
        reconciler(fake).check("app-api", "live")
        self.assertIn("wait", fake.operations())


class TargetTests(unittest.TestCase):
    """Target resolution."""

    def test_integration_aliases_are_found_in_both_uri_forms(self) -> None:
        """Alias-qualified Lambda ARNs are read from plain and invoke-path integration URIs."""
        items: list[object] = [
            {"IntegrationUri": f"arn:aws:lambda:us-west-2:{ACCOUNT}:function:app-api:live"},
            {
                "IntegrationUri": "arn:aws:apigateway:us-west-2:lambda:path/2015-03-31/functions/"
                f"arn:aws:lambda:us-west-2:{ACCOUNT}:function:app-other:live/invocations"
            },
            {"IntegrationUri": "https://example.com"},
        ]
        targets, notes = subject.integration_targets(items)
        self.assertEqual(targets, {"app-api": ["live"], "app-other": ["live"]})
        self.assertEqual(notes, [])

    def test_unqualified_and_numeric_integrations_are_noted(self) -> None:
        """Integrations on $LATEST or a fixed version are not checked, with a note."""
        items: list[object] = [
            {"IntegrationUri": f"arn:aws:lambda:us-west-2:{ACCOUNT}:function:app-api"},
            {"IntegrationUri": f"arn:aws:lambda:us-west-2:{ACCOUNT}:function:app-old:7"},
        ]
        targets, notes = subject.integration_targets(items)
        self.assertEqual(targets, {})
        self.assertEqual(len(notes), 2)

    def test_targets_parse_and_merge(self) -> None:
        """Explicit, variable and discovered targets are unioned; empty and the placeholder are none."""
        self.assertEqual(subject.parse_targets("", "x"), {})
        self.assertEqual(subject.parse_targets("unpublished", "x"), {})
        merged = subject.merge_targets(
            subject.parse_targets('{"app-worker": ["live"]}', "x"),
            {"app-api": ["live"]},
            {"app-api": ["live", "warm"]},
        )
        self.assertEqual(merged, {"app-worker": ["live"], "app-api": ["live", "warm"]})

    def test_malformed_targets_fail(self) -> None:
        """Targets that are not an object of string lists raise."""
        for text in ("[]", '{"a": "live"}', "{"):
            with self.subTest(text=text), self.assertRaises(subject.LiveAliasError):
                subject.parse_targets(text, "x")


class MainTests(unittest.TestCase):
    """main, end to end over the fake."""

    def run_main(self, fake: FakeLambda, *extra: str) -> tuple[int, str, str]:
        """Run main with a temporary step summary.

        Args:
            fake: The fake Lambda.
            extra: Extra arguments.

        Returns:
            The exit code, stderr, and the summary written.
        """
        with tempfile.TemporaryDirectory() as directory:
            summary_path = Path(directory) / "summary.md"
            err = io.StringIO()
            env = {**os.environ, "GITHUB_STEP_SUMMARY": str(summary_path)}
            with (
                unittest.mock.patch.dict(os.environ, env, clear=True),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(err),
            ):
                code = subject.main(["--region", "us-west-2", "--api-id", "abc", *extra], runner=fake)
            return (
                code,
                err.getvalue(),
                summary_path.read_text() if summary_path.exists() else "",
            )

    def test_reconciled_run_passes(self) -> None:
        """A discovered alias with configuration-only lag is reconciled and the run passes."""
        fake = FakeLambda(
            configuration(issuer="new"),
            {"1": configuration(issuer="old")},
            {"live": ("1", False)},
            [{"IntegrationUri": f"arn:aws:lambda:us-west-2:{ACCOUNT}:function:app-api:live"}],
        )
        code, _, summary = self.run_main(fake, "--reconcile")
        self.assertEqual(code, 0)
        self.assertIn("reconciled", summary)

    def test_lag_fails_the_run(self) -> None:
        """Lag left after the check fails the run with an error annotation."""
        fake = FakeLambda(
            configuration(issuer="new"),
            {"1": configuration(issuer="old")},
            {"live": ("1", False)},
            [{"IntegrationUri": f"arn:aws:lambda:us-west-2:{ACCOUNT}:function:app-api:live"}],
        )
        code, err, _ = self.run_main(fake)
        self.assertEqual(code, 1)
        self.assertIn("::error::app-api:live lagging", err)

    def test_unreadable_gateway_fails_the_run(self) -> None:
        """An access-denied integration read fails rather than passing unchecked."""
        fake = FakeLambda(configuration(), {}, {}, None)
        code, err, _ = self.run_main(fake, "--reconcile")
        self.assertEqual(code, 1)
        self.assertIn("apigateway:GET", err)


if __name__ == "__main__":
    unittest.main()
