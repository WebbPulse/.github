"""Behaviour of tools/lambda-api-deploy/deploy_targets.py, the planner and checker behind lambda-api-deploy.yml."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "lambda-api-deploy"))

import deploy_targets as subject  # noqa: E402

NOT_FOUND = (
    "An error occurred (ResourceNotFoundException) when calling the GetFunction operation:"
    " Function not found: arn:aws:lambda:us-west-2:1:function:app-staging-worker"
)
ACCESS_DENIED = (
    "An error occurred (AccessDeniedException) when calling the GetFunction operation:"
    " User is not authorized to perform: lambda:GetFunction"
)


class FakeAws:
    """Answers get-function calls from a table of function name to (exit code, stderr)."""

    def __init__(self, answers: dict[str, tuple[int, str]]) -> None:
        """Store the answers.

        Args:
            answers: Function name mapped to the exit code and stderr its lookup returns.
        """
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        """Answer one command.

        Args:
            command: The AWS CLI command.

        Returns:
            The canned process result for the function named after --function-name.
        """
        arguments = list(command)
        self.calls.append(arguments)
        function = arguments[arguments.index("--function-name") + 1]
        code, stderr = self.answers[function]
        return subprocess.CompletedProcess(arguments, code, stdout=function if code == 0 else "", stderr=stderr)


class FunctionExistsTests(unittest.TestCase):
    """function_exists."""

    def test_present_function(self) -> None:
        """It is True when GetFunction succeeds, and calls GetFunction in the given region."""
        fake = FakeAws({"app-api": (0, "")})
        self.assertTrue(subject.function_exists("app-api", "us-west-2", fake))
        self.assertEqual(fake.calls[0][:3], ["aws", "lambda", "get-function"])
        self.assertIn("us-west-2", fake.calls[0])

    def test_absent_function(self) -> None:
        """It is False when Lambda answers ResourceNotFoundException."""
        self.assertFalse(subject.function_exists("app-api", "us-west-2", FakeAws({"app-api": (254, NOT_FOUND)})))

    def test_other_errors_fail(self) -> None:
        """It raises on any other error, naming the function and the error."""
        with self.assertRaisesRegex(subject.PresenceError, "app-api.*AccessDeniedException"):
            subject.function_exists("app-api", "us-west-2", FakeAws({"app-api": (254, ACCESS_DENIED)}))

    def test_a_failure_with_no_stderr_fails(self) -> None:
        """It raises with the exit code when the CLI fails silently."""
        with self.assertRaisesRegex(subject.PresenceError, "exit code 255"):
            subject.function_exists("app-api", "us-west-2", FakeAws({"app-api": (255, "")}))


class PlanPresenceTests(unittest.TestCase):
    """plan_presence and PresencePlan."""

    def test_splits_present_and_absent(self) -> None:
        """It deploys the functions that exist and skips the rest, keeping their order."""
        fake = FakeAws({"a-api": (0, ""), "a-worker": (254, NOT_FOUND), "a-cron": (0, "")})
        plan = subject.plan_presence(["a-api", "a-worker", "a-cron"], "us-west-2", fake)
        self.assertEqual(
            plan.outputs(),
            {"deployed-functions": '["a-api","a-cron"]', "skipped-functions": '["a-worker"]', "any-present": "true"},
        )

    def test_all_present_has_no_notices(self) -> None:
        """It prints nothing when every function exists, as before the change."""
        plan = subject.plan_presence(["a-api"], "us-west-2", FakeAws({"a-api": (0, "")}))
        self.assertEqual(plan.notices("us-west-2", "staging"), [])
        self.assertEqual(plan.outputs()["skipped-functions"], "[]")

    def test_none_present(self) -> None:
        """It reports nothing to deploy, with a notice per function and one for the whole run."""
        fake = FakeAws({"a-api": (254, NOT_FOUND), "a-worker": (254, NOT_FOUND)})
        plan = subject.plan_presence(["a-api", "a-worker"], "us-west-2", fake)
        self.assertEqual(plan.outputs()["any-present"], "false")
        self.assertEqual(plan.outputs()["deployed-functions"], "[]")
        notices = plan.notices("us-west-2", "staging")
        self.assertEqual(len(notices), 3)
        self.assertIn("a-api", notices[0])
        self.assertIn("after the Terraform apply", notices[0])
        self.assertIn("None of the target functions", notices[2])

    def test_an_error_stops_the_plan(self) -> None:
        """It raises on the first lookup that fails for another reason."""
        fake = FakeAws({"a-api": (254, NOT_FOUND), "a-worker": (254, ACCESS_DENIED)})
        with self.assertRaises(subject.PresenceError):
            subject.plan_presence(["a-api", "a-worker"], "us-west-2", fake)


class PresenceCommandTests(unittest.TestCase):
    """The presence command."""

    def run_command(self, targets: object, fake: FakeAws, *extra: str) -> tuple[int, Path, str]:
        """Run presence against a targets file in a scratch directory.

        Args:
            targets: The JSON written to the targets file.
            fake: The AWS CLI stand-in.
            *extra: More presence arguments.

        Returns:
            The exit code, the scratch directory and what was printed to stdout.
        """
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (scratch / "targets.json").write_text(json.dumps(targets))
        os.environ["GITHUB_OUTPUT"] = str(scratch / "output")
        stdout = io.StringIO()
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                code = subject.main(
                    [
                        "presence",
                        "--targets",
                        str(scratch / "targets.json"),
                        "--requested-out",
                        str(scratch / "requested.json"),
                        "--region",
                        "us-west-2",
                        "--environment",
                        "staging",
                        *extra,
                    ],
                    runner=fake,
                )
        finally:
            del os.environ["GITHUB_OUTPUT"]
        return code, scratch, stdout.getvalue()

    def test_narrows_the_targets_and_writes_outputs(self) -> None:
        """It keeps only present functions in the targets file, saves the request, and writes outputs."""
        targets = {"a-api": ["live"], "a-worker": ["live", "canary"]}
        code, scratch, stdout = self.run_command(targets, FakeAws({"a-api": (0, ""), "a-worker": (254, NOT_FOUND)}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((scratch / "targets.json").read_text()), {"a-api": ["live"]})
        self.assertEqual(json.loads((scratch / "requested.json").read_text()), targets)
        lines = (scratch / "output").read_text().splitlines()
        self.assertIn('deployed-functions=["a-api"]', lines)
        self.assertIn('skipped-functions=["a-worker"]', lines)
        self.assertIn("any-present=true", lines)
        self.assertIn("::notice::Function a-worker does not exist", stdout)

    def test_succeeds_when_nothing_exists(self) -> None:
        """It exits zero with an empty targets file when no function exists yet."""
        code, scratch, _ = self.run_command({"a-api": ["live"]}, FakeAws({"a-api": (254, NOT_FOUND)}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((scratch / "targets.json").read_text()), {})
        self.assertIn("any-present=false", (scratch / "output").read_text().splitlines())

    def test_fails_on_other_errors(self) -> None:
        """It exits non-zero and leaves the targets file alone when a lookup is denied."""
        code, scratch, _ = self.run_command({"a-api": ["live"]}, FakeAws({"a-api": (254, ACCESS_DENIED)}))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((scratch / "targets.json").read_text()), {"a-api": ["live"]})

    def test_fails_on_a_malformed_targets_file(self) -> None:
        """It exits non-zero when the targets file is not a map of alias lists."""
        code, _, _ = self.run_command({"a-api": "live"}, FakeAws({}))
        self.assertEqual(code, 1)

    def test_require_deploy_fails_on_a_missing_function(self) -> None:
        """With --require-deploy it exits non-zero, naming the function, and leaves the targets file alone."""
        targets = {"a-api": ["live"], "a-worker": ["live"]}
        fake = FakeAws({"a-api": (0, ""), "a-worker": (254, NOT_FOUND)})
        code, scratch, _ = self.run_command(targets, fake, "--require-deploy")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((scratch / "targets.json").read_text()), targets)
        self.assertFalse((scratch / "output").exists())

    def test_allow_unprovisioned_overrides_require_deploy_for_missing_functions(self) -> None:
        """With both switches a function that does not exist is skipped with a notice, not failed."""
        code, scratch, stdout = self.run_command(
            {"a-api": ["live"], "a-worker": ["live"]},
            FakeAws({"a-api": (0, ""), "a-worker": (254, NOT_FOUND)}),
            "--require-deploy",
            "--allow-unprovisioned",
        )
        self.assertEqual(code, 0)
        self.assertIn('skipped-functions=["a-worker"]', (scratch / "output").read_text().splitlines())
        self.assertIn("::notice::Function a-worker does not exist", stdout)

    def test_allow_unprovisioned_never_skips_access_denied(self) -> None:
        """With --allow-unprovisioned an AccessDeniedException still fails and leaves the targets file alone."""
        for extra in (("--allow-unprovisioned",), ("--allow-unprovisioned", "--require-deploy")):
            with self.subTest(extra=extra):
                code, scratch, _ = self.run_command(
                    {"a-api": ["live"]}, FakeAws({"a-api": (254, ACCESS_DENIED)}), *extra
                )
                self.assertEqual(code, 1)
                self.assertEqual(json.loads((scratch / "targets.json").read_text()), {"a-api": ["live"]})

    def test_require_deploy_passes_when_every_function_exists(self) -> None:
        """With --require-deploy it behaves as before when nothing is skipped."""
        code, scratch, _ = self.run_command({"a-api": ["live"]}, FakeAws({"a-api": (0, "")}), "--require-deploy")
        self.assertEqual(code, 0)
        self.assertIn("any-present=true", (scratch / "output").read_text().splitlines())


SHA_NEW = "bmV3LWNvZGUtc2hhMjU2LWJhc2U2NC1lbmNvZGVkLXZhbHVlMTI="
SHA_OLD = "b2xkLWNvZGUtc2hhMjU2LWJhc2U2NC1lbmNvZGVkLXZhbHVlMTI="


class FakeLambda:
    """Answers get-alias and get-function-configuration calls from tables of alias versions and code hashes."""

    def __init__(
        self,
        aliases: dict[tuple[str, str], str],
        hashes: dict[tuple[str, str], str],
        failures: dict[str, str] | None = None,
    ) -> None:
        """Store the answers.

        Args:
            aliases: (function, alias) mapped to the version the alias points at.
            hashes: (function, version) mapped to that version's CodeSha256.
            failures: AWS CLI operation mapped to the stderr it fails with.
        """
        self.aliases = aliases
        self.hashes = hashes
        self.failures = failures or {}
        self.calls: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        """Answer one command.

        Args:
            command: The AWS CLI command.

        Returns:
            The canned process result.
        """
        arguments = list(command)
        self.calls.append(arguments)
        operation = arguments[2]
        if operation in self.failures:
            return subprocess.CompletedProcess(arguments, 254, stdout="", stderr=self.failures[operation])
        function = arguments[arguments.index("--function-name") + 1]
        if operation == "get-alias":
            answer = self.aliases[(function, arguments[arguments.index("--name") + 1])]
        else:
            answer = self.hashes[(function, arguments[arguments.index("--qualifier") + 1])]
        return subprocess.CompletedProcess(arguments, 0, stdout=answer + "\n", stderr="")


class VerifyAliasesTests(unittest.TestCase):
    """verify_aliases."""

    published = {"a-api": subject.Published(version="7", code_sha256=SHA_NEW)}

    def verify(self, fake: FakeLambda, source_code_hash: str = SHA_NEW) -> list[str]:
        """Verify a single api:live target against the fake.

        Args:
            fake: The AWS CLI stand-in.
            source_code_hash: The expected CodeSha256.

        Returns:
            The problems found.
        """
        with contextlib.redirect_stdout(io.StringIO()):
            return subject.verify_aliases({"a-api": ["live"]}, self.published, source_code_hash, "us-west-2", fake)

    def test_alias_on_the_published_version_with_the_expected_hash(self) -> None:
        """It finds nothing wrong, reading the alias and then the configuration of its version."""
        fake = FakeLambda({("a-api", "live"): "7"}, {("a-api", "7"): SHA_NEW})
        self.assertEqual(self.verify(fake), [])
        self.assertEqual([call[2] for call in fake.calls], ["get-alias", "get-function-configuration"])
        self.assertIn("7", fake.calls[1])

    def test_alias_on_another_version(self) -> None:
        """It reports an alias that is not on the version this run published."""
        fake = FakeLambda({("a-api", "live"): "6"}, {("a-api", "6"): SHA_NEW})
        problems = self.verify(fake)
        self.assertEqual(len(problems), 1)
        self.assertIn("a-api:live is on version 6, not version 7", problems[0])

    def test_hash_mismatch(self) -> None:
        """It reports a version whose CodeSha256 is not source-code-hash."""
        fake = FakeLambda({("a-api", "live"): "7"}, {("a-api", "7"): SHA_OLD})
        problems = self.verify(fake)
        self.assertEqual(len(problems), 1)
        self.assertIn(f"CodeSha256 {SHA_OLD}, not the expected {SHA_NEW}", problems[0])

    def test_without_source_code_hash_checks_the_published_hash(self) -> None:
        """It compares against the CodeSha256 recorded at publish when source-code-hash is empty."""
        self.assertEqual(self.verify(FakeLambda({("a-api", "live"): "7"}, {("a-api", "7"): SHA_NEW}), ""), [])
        self.assertEqual(len(self.verify(FakeLambda({("a-api", "live"): "7"}, {("a-api", "7"): SHA_OLD}), "")), 1)

    def test_reports_every_wrong_alias(self) -> None:
        """It checks every alias of every function and reports each wrong one."""
        fake = FakeLambda(
            {("a-api", "live"): "6", ("a-api", "canary"): "7", ("a-worker", "live"): "3"},
            {("a-api", "7"): SHA_NEW, ("a-worker", "3"): SHA_OLD},
        )
        published = {**self.published, "a-worker": subject.Published(version="3", code_sha256=SHA_NEW)}
        with contextlib.redirect_stdout(io.StringIO()):
            problems = subject.verify_aliases(
                {"a-api": ["live", "canary"], "a-worker": ["live"]}, published, SHA_NEW, "us-west-2", fake
            )
        self.assertEqual(len(problems), 2)
        self.assertIn("a-api:live", problems[0])
        self.assertIn("a-worker:live", problems[1])

    def test_a_failed_read_raises(self) -> None:
        """It raises when GetAlias fails."""
        fake = FakeLambda({}, {}, {"get-alias": "An error occurred (AccessDeniedException) when calling GetAlias"})
        with self.assertRaisesRegex(subject.VerifyError, "alias live of a-api.*AccessDeniedException"):
            self.verify(fake)

    def test_an_unpublished_target_raises(self) -> None:
        """It raises when a deployed function has no published version."""
        with self.assertRaisesRegex(subject.VerifyError, "a-worker"):
            subject.verify_aliases({"a-worker": ["live"]}, self.published, SHA_NEW, "us-west-2", FakeLambda({}, {}))


class VerifyCommandTests(unittest.TestCase):
    """The verify command."""

    def run_command(self, published: object, fake: FakeLambda) -> int:
        """Run verify against files in a scratch directory.

        Args:
            published: The JSON written to the published file.
            fake: The AWS CLI stand-in.

        Returns:
            The exit code.
        """
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (scratch / "targets.json").write_text(json.dumps({"a-api": ["live"]}))
        (scratch / "published.json").write_text(json.dumps(published))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return subject.main(
                [
                    "verify",
                    "--targets",
                    str(scratch / "targets.json"),
                    "--published",
                    str(scratch / "published.json"),
                    "--region",
                    "us-west-2",
                    "--source-code-hash",
                    SHA_NEW,
                ],
                runner=fake,
            )

    def test_passes_when_the_alias_is_right(self) -> None:
        """It exits zero when the alias serves what was published."""
        fake = FakeLambda({("a-api", "live"): "7"}, {("a-api", "7"): SHA_NEW})
        self.assertEqual(self.run_command({"a-api": {"version": "7", "code_sha256": SHA_NEW}}, fake), 0)

    def test_fails_when_the_alias_is_wrong(self) -> None:
        """It exits non-zero when the alias is on another version."""
        fake = FakeLambda({("a-api", "live"): "6"}, {("a-api", "6"): SHA_NEW})
        self.assertEqual(self.run_command({"a-api": {"version": "7", "code_sha256": SHA_NEW}}, fake), 1)

    def test_fails_on_a_malformed_published_file(self) -> None:
        """It exits non-zero when the published file is not a map of version records."""
        self.assertEqual(self.run_command({"a-api": "7"}, FakeLambda({}, {})), 1)


INVOKE_DENIED = (
    "An error occurred (AccessDeniedException) when calling the Invoke operation:"
    " User is not authorized to perform: lambda:InvokeFunction"
)


class FakeInvoke:
    """Answers lambda invoke calls in order from a list of (exit code, metadata, response body, stderr)."""

    def __init__(self, answers: list[tuple[int, dict[str, object], str, str]]) -> None:
        """Store the answers.

        Args:
            answers: One answer per invoke, in order.
        """
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        """Answer one invoke, writing the response body to the outfile.

        Args:
            command: The AWS CLI command.

        Returns:
            The canned process result.
        """
        arguments = list(command)
        self.calls.append(arguments)
        code, metadata, body, stderr = self.answers[len(self.calls) - 1]
        if code == 0:
            Path(arguments[-1]).write_text(body)
        return subprocess.CompletedProcess(arguments, code, stdout=json.dumps(metadata), stderr=stderr)


OK_BODY = json.dumps({"statusCode": 200, "body": "{}"})
OK: tuple[int, dict[str, object], str, str] = (0, {"StatusCode": 200}, OK_BODY, "")


class SmokeEventTests(unittest.TestCase):
    """smoke_event."""

    def test_builds_a_v2_get_event(self) -> None:
        """It builds an HTTP API v2 GET event for the path, splitting off the query string."""
        event = subject.smoke_event("/health?deep=1")
        self.assertEqual(event["version"], "2.0")
        self.assertEqual(event["rawPath"], "/health")
        self.assertEqual(event["rawQueryString"], "deep=1")
        context = event["requestContext"]
        assert isinstance(context, dict)
        self.assertEqual(context["http"]["method"], "GET")
        self.assertEqual(context["http"]["path"], "/health")


class InvokeAliasTests(unittest.TestCase):
    """invoke_alias."""

    def test_passes_on_200(self) -> None:
        """It passes on statusCode 200, invoking the alias as the qualifier with the event inline."""
        fake = FakeInvoke([OK])
        self.assertTrue(subject.invoke_alias("a-api", "live", "/health", "us-west-2", fake).passed)
        call = fake.calls[0]
        self.assertEqual(call[:3], ["aws", "lambda", "invoke"])
        self.assertEqual(call[call.index("--qualifier") + 1], "live")
        self.assertEqual(json.loads(call[call.index("--payload") + 1])["rawPath"], "/health")

    def test_fails_on_another_status(self) -> None:
        """It fails on any statusCode other than 200."""
        fake = FakeInvoke([(0, {"StatusCode": 200}, json.dumps({"statusCode": 503}), "")])
        result = subject.invoke_alias("a-api", "live", "/health", "us-west-2", fake)
        self.assertFalse(result.passed)
        self.assertIn("statusCode 503", result.detail)

    def test_fails_on_a_function_error(self) -> None:
        """It fails when Lambda reports a function error, even with a 200 invoke."""
        fake = FakeInvoke([(0, {"StatusCode": 200, "FunctionError": "Unhandled"}, '{"errorMessage":"boom"}', "")])
        result = subject.invoke_alias("a-api", "live", "/health", "us-west-2", fake)
        self.assertFalse(result.passed)
        self.assertIn("Unhandled", result.detail)

    def test_fails_on_a_body_that_is_not_json(self) -> None:
        """It fails when the response is not JSON."""
        result = subject.invoke_alias("a-api", "live", "/health", "us-west-2", FakeInvoke([(0, {}, "oops", "")]))
        self.assertFalse(result.passed)

    def test_marks_access_denied(self) -> None:
        """It fails and marks an AccessDeniedException from the invoke."""
        result = subject.invoke_alias(
            "a-api", "live", "/health", "us-west-2", FakeInvoke([(254, {}, "", INVOKE_DENIED)])
        )
        self.assertFalse(result.passed)
        self.assertTrue(result.denied)


class SmokeAliasTests(unittest.TestCase):
    """smoke_alias."""

    def run_smoke(self, fake: FakeInvoke, attempts: int = 3) -> tuple[subject.InvokeResult, list[float]]:
        """Smoke a-api:live against the fake.

        Args:
            fake: The AWS CLI stand-in.
            attempts: How many tries.

        Returns:
            The result and the waits taken.
        """
        waits: list[float] = []
        with contextlib.redirect_stdout(io.StringIO()):
            result = subject.smoke_alias("a-api", "live", "/health", "us-west-2", attempts, fake, waits.append)
        return result, waits

    def test_retries_until_200(self) -> None:
        """It retries a failing answer and passes on a later 200."""
        fake = FakeInvoke([(0, {}, json.dumps({"statusCode": 502}), ""), OK])
        result, waits = self.run_smoke(fake)
        self.assertTrue(result.passed)
        self.assertEqual(waits, [5.0])

    def test_gives_up_after_the_attempts(self) -> None:
        """It returns the last failure after every attempt fails, without waiting after the last."""
        bad = (0, {}, json.dumps({"statusCode": 500}), "")
        result, waits = self.run_smoke(FakeInvoke([bad, bad, bad]))
        self.assertFalse(result.passed)
        self.assertEqual(len(waits), 2)

    def test_does_not_retry_access_denied(self) -> None:
        """It stops at once on AccessDeniedException."""
        fake = FakeInvoke([(254, {}, "", INVOKE_DENIED)])
        result, waits = self.run_smoke(fake)
        self.assertTrue(result.denied)
        self.assertEqual((len(fake.calls), waits), (1, []))


class SmokeCommandTests(unittest.TestCase):
    """The smoke command."""

    def run_command(
        self, fake: FakeInvoke, *extra: str, deployed: object = None, function: str = "a-api"
    ) -> tuple[int, str]:
        """Run smoke against files in a scratch directory.

        Args:
            fake: The AWS CLI stand-in.
            *extra: More smoke arguments.
            deployed: The narrowed targets; defaults to every requested target.
            function: The function to smoke.

        Returns:
            The exit code and the result line written for the summary.
        """
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        requested = {"a-api": ["live"], "a-worker": ["live"]}
        (scratch / "requested.json").write_text(json.dumps(requested))
        (scratch / "targets.json").write_text(json.dumps(requested if deployed is None else deployed))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = subject.main(
                [
                    "smoke",
                    "--targets",
                    str(scratch / "targets.json"),
                    "--requested",
                    str(scratch / "requested.json"),
                    "--function",
                    function,
                    "--region",
                    "us-west-2",
                    "--attempts",
                    "2",
                    "--result-out",
                    str(scratch / "result.txt"),
                    *extra,
                ],
                runner=fake,
                sleeper=lambda _: None,
            )
        return code, (scratch / "result.txt").read_text()

    def test_passes_on_200(self) -> None:
        """It exits zero and records the pass."""
        code, line = self.run_command(FakeInvoke([OK]))
        self.assertEqual(code, 0)
        self.assertIn("a-api:live answered GET /health with 200", line)

    def test_fails_on_a_bad_status(self) -> None:
        """It exits non-zero and records the failure."""
        bad = (0, {}, json.dumps({"statusCode": 500}), "")
        code, line = self.run_command(FakeInvoke([bad, bad]))
        self.assertEqual(code, 1)
        self.assertTrue(line.startswith("invoke=FAILED"))

    def test_fails_on_access_denied(self) -> None:
        """It exits non-zero after one try when the role may not invoke the alias, naming the grant."""
        fake = FakeInvoke([(254, {}, "", INVOKE_DENIED)])
        code, line = self.run_command(fake)
        self.assertEqual((code, len(fake.calls)), (1, 1))
        self.assertIn("lambda:InvokeFunction", line)

    def test_skips_a_function_this_run_did_not_deploy(self) -> None:
        """It skips without invoking when the function was skipped as not provisioned."""
        fake = FakeInvoke([])
        code, line = self.run_command(fake, deployed={"a-worker": ["live"]})
        self.assertEqual((code, fake.calls), (0, []))
        self.assertIn("skipped", line)

    def test_fails_on_a_function_that_is_not_a_target(self) -> None:
        """It exits non-zero when the function is not one of the deploy targets."""
        code, line = self.run_command(FakeInvoke([]), function="a-cron")
        self.assertEqual(code, 1)
        self.assertIn("not one of the deploy targets", line)

    def test_fails_on_a_relative_path(self) -> None:
        """It exits non-zero when the path does not start with /."""
        code, _ = self.run_command(FakeInvoke([]), "--path", "health")
        self.assertEqual(code, 1)


BASE_CONFIG: dict[str, object] = {
    "CodeSha256": SHA_NEW,
    "Role": "arn:aws:iam::1:role/a-api",
    "Handler": "run.sh",
    "Runtime": "python3.13",
    "MemorySize": 1024,
    "Timeout": 30,
    "Environment": {"Variables": {"READINESS_CHECK_PATH": "/health", "TOKEN": "s3cr3t-value"}},
    "Layers": [{"Arn": "arn:aws:lambda:us-west-2:1:layer:adapter:3", "CodeSize": 10}],
    "Architectures": ["arm64"],
    "EphemeralStorage": {"Size": 512},
    "TracingConfig": {"Mode": "PassThrough"},
    "VpcConfig": {"SubnetIds": [], "SecurityGroupIds": [], "VpcId": ""},
    "LastModified": "2026-12-10T00:00:00.000+0000",
    "Version": "$LATEST",
}


def config(**changes: object) -> dict[str, object]:
    """Copy the base configuration with some fields changed.

    Args:
        **changes: Field names mapped to their new values.

    Returns:
        The changed copy.
    """
    return {**BASE_CONFIG, **changes}


class FakeConfigs:
    """Answers get-alias and get-function-configuration with JSON, as publish-plan reads them."""

    def __init__(
        self,
        aliases: dict[tuple[str, str], str],
        configs: dict[tuple[str, str], dict[str, object]],
        weighted: frozenset[tuple[str, str]] = frozenset(),
        failures: dict[str, str] | None = None,
    ) -> None:
        """Store the answers.

        Args:
            aliases: (function, alias) mapped to the version the alias points at.
            configs: (function, qualifier) mapped to that version's configuration; $LATEST is the
                unqualified read.
            weighted: (function, alias) pairs whose routing config weights another version.
            failures: AWS CLI operation mapped to the stderr it fails with.
        """
        self.aliases = aliases
        self.configs = configs
        self.weighted = weighted
        self.failures = failures or {}
        self.calls: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        """Answer one command.

        Args:
            command: The AWS CLI command.

        Returns:
            The canned process result.
        """
        arguments = list(command)
        self.calls.append(arguments)
        operation = arguments[2]
        if operation in self.failures:
            return subprocess.CompletedProcess(arguments, 254, stdout="", stderr=self.failures[operation])
        function = arguments[arguments.index("--function-name") + 1]
        if operation == "get-alias":
            alias = arguments[arguments.index("--name") + 1]
            weights = {"AdditionalVersionWeights": {"1": 0.1}} if (function, alias) in self.weighted else {}
            answer: dict[str, object] = {
                "Name": alias,
                "FunctionVersion": self.aliases[(function, alias)],
                "RoutingConfig": weights,
            }
        else:
            qualifier = arguments[arguments.index("--qualifier") + 1] if "--qualifier" in arguments else "$LATEST"
            answer = self.configs[(function, qualifier)]
        return subprocess.CompletedProcess(arguments, 0, stdout=json.dumps(answer), stderr="")


class DecidePublishTests(unittest.TestCase):
    """decide_publish."""

    def decide(
        self,
        fake: FakeConfigs,
        aliases: Sequence[str] = ("live",),
        source: str = SHA_NEW,
    ) -> subject.PublishDecision:
        """Decide for function a-api against the fake.

        Args:
            fake: The AWS CLI stand-in.
            aliases: The aliases the run moves.
            source: The source-code-hash input.

        Returns:
            The decision.
        """
        return subject.decide_publish("a-api", aliases, source, "us-west-2", fake)

    def test_new_code_publishes_the_code(self) -> None:
        """It publishes the code when $LATEST does not hold the zip, without reading the aliases."""
        fake = FakeConfigs({}, {("a-api", "$LATEST"): config(CodeSha256=SHA_OLD)})
        decision = self.decide(fake)
        self.assertEqual((decision.action, decision.drift), ("code", ("CodeSha256",)))
        self.assertEqual([call[2] for call in fake.calls], ["get-function-configuration"])
        self.assertNotIn("--qualifier", fake.calls[0])

    def test_without_a_source_hash_it_always_publishes_the_code(self) -> None:
        """It keeps the old behaviour, publishing the code with no reads, when source-code-hash is empty."""
        fake = FakeConfigs({}, {})
        self.assertEqual(self.decide(fake, source="").action, "code")
        self.assertEqual(fake.calls, [])

    def test_unchanged_code_and_configuration_publishes_nothing(self) -> None:
        """It publishes nothing and names the served version when live already matches $LATEST."""
        fake = FakeConfigs(
            {("a-api", "live"): "9"},
            {
                ("a-api", "$LATEST"): config(),
                ("a-api", "9"): config(LastModified="earlier", Version="9"),
            },
        )
        decision = self.decide(fake)
        self.assertEqual((decision.action, decision.version, decision.drift), ("none", "9", ()))

    def test_a_configuration_only_change_publishes_the_configuration(self) -> None:
        """It republishes $LATEST when only an environment variable differs from live, as in PORT-53."""
        live = config(Environment={"Variables": {"READINESS_CHECK_PATH": "/", "TOKEN": "s3cr3t-value"}})
        fake = FakeConfigs(
            {("a-api", "live"): "9"},
            {("a-api", "$LATEST"): config(), ("a-api", "9"): live},
        )
        decision = self.decide(fake)
        self.assertEqual(
            (decision.action, decision.drift, decision.code_sha256),
            ("config", ("Environment",), SHA_NEW),
        )

    def test_each_compared_field_is_detected(self) -> None:
        """It detects memory, timeout, layers, runtime, architectures, storage and role changes."""
        changes: dict[str, object] = {
            "MemorySize": 2048,
            "Timeout": 60,
            "Layers": [{"Arn": "arn:aws:lambda:us-west-2:1:layer:adapter:4"}],
            "Runtime": "python3.14",
            "Architectures": ["x86_64"],
            "EphemeralStorage": {"Size": 1024},
            "Role": "arn:aws:iam::1:role/other",
        }
        for field, value in changes.items():
            with self.subTest(field=field):
                fake = FakeConfigs(
                    {("a-api", "live"): "9"},
                    {
                        ("a-api", "$LATEST"): config(**{field: value}),
                        ("a-api", "9"): config(),
                    },
                )
                self.assertEqual(self.decide(fake).drift, (field,))

    def test_live_on_old_code_with_latest_on_the_zip_publishes(self) -> None:
        """It republishes when $LATEST already holds the zip but live serves older code."""
        fake = FakeConfigs(
            {("a-api", "live"): "9"},
            {
                ("a-api", "$LATEST"): config(),
                ("a-api", "9"): config(CodeSha256=SHA_OLD),
            },
        )
        decision = self.decide(fake)
        self.assertEqual((decision.action, decision.drift), ("config", ("CodeSha256",)))

    def test_order_and_bookkeeping_fields_do_not_count(self) -> None:
        """It ignores LastModified, Version, layer sizes and the order of VPC lists."""
        latest = config(VpcConfig={"SubnetIds": ["b", "a"], "SecurityGroupIds": ["s"], "VpcId": "v"})
        served = config(
            VpcConfig={
                "SubnetIds": ["a", "b"],
                "SecurityGroupIds": ["s"],
                "VpcId": "v",
            },
            Layers=[{"Arn": "arn:aws:lambda:us-west-2:1:layer:adapter:3", "CodeSize": 99}],
            LastModified="earlier",
            Version="9",
        )
        fake = FakeConfigs(
            {("a-api", "live"): "9"},
            {("a-api", "$LATEST"): latest, ("a-api", "9"): served},
        )
        self.assertEqual(self.decide(fake).action, "none")

    def test_empty_and_missing_settings_compare_equal(self) -> None:
        """It treats an empty environment, layer list or VPC config the same as one Lambda leaves out."""
        latest = config(Environment={"Variables": {}}, Layers=[], VpcConfig={"SubnetIds": [], "VpcId": ""})
        served = {key: value for key, value in BASE_CONFIG.items() if key not in {"Environment", "Layers", "VpcConfig"}}
        fake = FakeConfigs({("a-api", "live"): "9"}, {("a-api", "$LATEST"): latest, ("a-api", "9"): served})
        self.assertEqual(self.decide(fake).action, "none")

    def test_aliases_on_different_versions_converge(self) -> None:
        """It publishes when the aliases serve different versions, even if each matches $LATEST."""
        fake = FakeConfigs(
            {("a-api", "live"): "9", ("a-api", "next"): "8"},
            {
                ("a-api", "$LATEST"): config(),
                ("a-api", "9"): config(),
                ("a-api", "8"): config(),
            },
        )
        decision = self.decide(fake, aliases=("live", "next"))
        self.assertEqual((decision.action, decision.drift), ("config", ("FunctionVersion",)))

    def test_a_weighted_alias_is_moved(self) -> None:
        """It publishes when an alias splits traffic, so the move clears the weights."""
        fake = FakeConfigs(
            {("a-api", "live"): "9"},
            {("a-api", "$LATEST"): config(), ("a-api", "9"): config()},
            weighted=frozenset({("a-api", "live")}),
        )
        self.assertEqual(self.decide(fake).drift, ("RoutingConfig",))

    def test_an_alias_on_latest_is_moved_to_a_version(self) -> None:
        """It publishes when the alias points at $LATEST."""
        fake = FakeConfigs({("a-api", "live"): "$LATEST"}, {("a-api", "$LATEST"): config()})
        self.assertEqual(self.decide(fake).action, "config")

    def test_a_failed_read_fails(self) -> None:
        """It raises, naming the read and saying nothing has moved."""
        fake = FakeConfigs({}, {}, failures={"get-function-configuration": ACCESS_DENIED})
        with self.assertRaisesRegex(
            subject.PublishPlanError,
            "AccessDeniedException.*Nothing has been published",
        ):
            self.decide(fake)


class PublishPlanCommandTests(unittest.TestCase):
    """The publish-plan command."""

    def test_writes_the_decisions_without_environment_values(self) -> None:
        """It writes each function's decision for the workflow and never prints an environment value."""
        live = config(Environment={"Variables": {"READINESS_CHECK_PATH": "/", "TOKEN": "old-s3cr3t"}})
        fake = FakeConfigs(
            {("a-api", "live"): "9", ("a-worker", "live"): "4"},
            {
                ("a-api", "$LATEST"): config(),
                ("a-api", "9"): live,
                ("a-worker", "$LATEST"): config(),
                ("a-worker", "4"): config(),
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            targets = Path(tmp) / "targets.json"
            targets.write_text(json.dumps({"a-api": ["live"], "a-worker": ["live"]}))
            out = Path(tmp) / "decisions.json"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = subject.main(
                    [
                        "publish-plan",
                        "--targets",
                        str(targets),
                        "--region",
                        "us-west-2",
                        "--source-code-hash",
                        SHA_NEW,
                        "--out",
                        str(out),
                    ],
                    runner=fake,
                )
            decisions = json.loads(out.read_text())
        self.assertEqual(code, 0)
        self.assertEqual(
            decisions,
            {
                "a-api": {
                    "action": "config",
                    "version": "",
                    "code_sha256": SHA_NEW,
                    "drift": ["Environment"],
                },
                "a-worker": {
                    "action": "none",
                    "version": "4",
                    "code_sha256": SHA_NEW,
                    "drift": [],
                },
            },
        )
        self.assertIn("differs from live in Environment", stdout.getvalue())
        self.assertNotIn("s3cr3t", stdout.getvalue())

    def test_a_failed_read_exits_non_zero(self) -> None:
        """It exits non-zero with an error annotation when a read fails."""
        fake = FakeConfigs({}, {}, failures={"get-function-configuration": ACCESS_DENIED})
        with tempfile.TemporaryDirectory() as tmp:
            targets = Path(tmp) / "targets.json"
            targets.write_text(json.dumps({"a-api": ["live"]}))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = subject.main(
                    [
                        "publish-plan",
                        "--targets",
                        str(targets),
                        "--region",
                        "us-west-2",
                        "--source-code-hash",
                        SHA_NEW,
                        "--out",
                        str(Path(tmp) / "d.json"),
                    ],
                    runner=fake,
                )
        self.assertEqual(code, 1)
        self.assertIn("::error::", stderr.getvalue())


class PreflightCommandTests(unittest.TestCase):
    """The preflight command, run before any alias moves."""

    def run_command(
        self,
        fake: FakeInvoke,
        *,
        action: str = "code",
        deployed: object = None,
        function: str = "a-api",
    ) -> tuple[int, str, str]:
        """Run preflight against files in a scratch directory, with a-api published as version 5.

        Args:
            fake: The AWS CLI stand-in.
            action: The publish decision for a-api.
            deployed: The narrowed targets; defaults to every requested target.
            function: The function to check.

        Returns:
            The exit code, the result line written for the summary, and what was printed.
        """
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        requested = {"a-api": ["live", "beta"], "a-worker": ["live"]}
        (scratch / "requested.json").write_text(json.dumps(requested))
        (scratch / "targets.json").write_text(json.dumps(requested if deployed is None else deployed))
        published = {"a-api": {"version": "5", "code_sha256": "x"}, "a-worker": {"version": "8", "code_sha256": "x"}}
        (scratch / "published.json").write_text(json.dumps(published))
        decisions = {"a-api": {"action": action}, "a-worker": {"action": "code"}}
        (scratch / "decisions.json").write_text(json.dumps(decisions))
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            code = subject.main(
                [
                    "preflight",
                    "--targets",
                    str(scratch / "targets.json"),
                    "--requested",
                    str(scratch / "requested.json"),
                    "--published",
                    str(scratch / "published.json"),
                    "--decisions",
                    str(scratch / "decisions.json"),
                    "--function",
                    function,
                    "--region",
                    "us-west-2",
                    "--attempts",
                    "2",
                    "--result-out",
                    str(scratch / "result.txt"),
                ],
                runner=fake,
                sleeper=lambda _: None,
            )
        return code, (scratch / "result.txt").read_text(), printed.getvalue()

    def test_invokes_the_published_version_not_the_alias(self) -> None:
        """It invokes the version number just published, once for the function, with the smoke event."""
        fake = FakeInvoke([OK])
        code, line, _ = self.run_command(fake)
        self.assertEqual((code, len(fake.calls)), (0, 1))
        call = fake.calls[0]
        self.assertEqual(call[call.index("--qualifier") + 1], "5")
        self.assertEqual(json.loads(call[call.index("--payload") + 1]), subject.smoke_event("/health"))
        self.assertIn("a-api version 5 answered GET /health with 200 before any alias moved", line)

    def test_fails_when_the_version_does_not_answer_200(self) -> None:
        """A version answering anything but 200 fails the command, saying the alias did not move."""
        bad = (0, {}, json.dumps({"statusCode": 500}), "")
        code, line, _ = self.run_command(FakeInvoke([bad, bad]))
        self.assertEqual(code, 1)
        self.assertTrue(line.startswith("preflight=FAILED"))
        self.assertIn("a-api version 5 did not answer GET /health with 200", line)
        self.assertIn("The alias did not move", line)

    def test_fails_on_a_startup_crash(self) -> None:
        """A version whose runtime fails to start, a FunctionError, fails the command."""
        crash = (0, {"StatusCode": 200, "FunctionError": "Unhandled"}, '{"errorType":"Runtime.ExitError"}', "")
        code, line, _ = self.run_command(FakeInvoke([crash, crash]))
        self.assertEqual(code, 1)
        self.assertIn("function error Unhandled", line)

    def test_passes_once_a_cold_start_answers(self) -> None:
        """It retries, so a first slow answer followed by a 200 passes."""
        code, _, _ = self.run_command(FakeInvoke([(0, {}, json.dumps({"statusCode": 502}), ""), OK]))
        self.assertEqual(code, 0)

    def test_warns_and_passes_when_the_role_may_not_invoke_versions(self) -> None:
        """Without invoke on versions it warns once, naming the grant, and lets the deploy go on as before."""
        fake = FakeInvoke([(254, {}, "", INVOKE_DENIED)])
        code, line, printed = self.run_command(fake)
        self.assertEqual((code, len(fake.calls)), (0, 1))
        self.assertTrue(line.startswith("preflight=NOT RUN"))
        self.assertIn("::warning::", printed)
        self.assertIn("a-api:*", line)

    def test_skips_a_function_that_published_nothing(self) -> None:
        """An unchanged function moves no alias, so nothing is invoked."""
        fake = FakeInvoke([])
        code, line, _ = self.run_command(fake, action="none")
        self.assertEqual((code, fake.calls), (0, []))
        self.assertIn("skipped", line)

    def test_skips_a_function_this_run_did_not_deploy(self) -> None:
        """A function skipped as not provisioned is not invoked."""
        fake = FakeInvoke([])
        code, line, _ = self.run_command(fake, deployed={"a-worker": ["live"]})
        self.assertEqual((code, fake.calls), (0, []))
        self.assertIn("skipped", line)

    def test_fails_on_a_function_that_is_not_a_target(self) -> None:
        """A function outside the deploy targets fails before any invoke."""
        code, line, _ = self.run_command(FakeInvoke([]), function="a-cron")
        self.assertEqual(code, 1)
        self.assertIn("not one of the deploy targets", line)


class FakeRollbackAws:
    """Answers update-alias, get-alias and CodeDeploy calls, keeping each alias's version as Lambda would."""

    def __init__(
        self,
        aliases: dict[tuple[str, str], str],
        *,
        statuses: Sequence[str] = ("Succeeded",),
        failing_updates: frozenset[tuple[str, str]] = frozenset(),
    ) -> None:
        """Store the starting state.

        Args:
            aliases: (function, alias) mapped to the version it serves now.
            statuses: Deployment statuses get-deployment answers in order, the last repeating.
            failing_updates: Aliases whose update-alias fails.
        """
        self.aliases = dict(aliases)
        self.statuses = list(statuses)
        self.failing_updates = failing_updates
        self.calls: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        """Answer one command.

        Args:
            command: The AWS CLI command.

        Returns:
            The canned process result.
        """
        arguments = list(command)
        self.calls.append(arguments)
        operation = arguments[1:3]
        if operation == ["deploy", "get-deployment"]:
            polls = sum(1 for call in self.calls if call[1:3] == ["deploy", "get-deployment"]) - 1
            status = self.statuses[min(polls, len(self.statuses) - 1)]
            return subprocess.CompletedProcess(arguments, 0, stdout=f"{status}\n", stderr="")
        if operation == ["deploy", "stop-deployment"]:
            return subprocess.CompletedProcess(arguments, 0, stdout="{}", stderr="")
        key = (arguments[arguments.index("--function-name") + 1], arguments[arguments.index("--name") + 1])
        if operation == ["lambda", "update-alias"]:
            if key in self.failing_updates:
                return subprocess.CompletedProcess(arguments, 254, stdout="", stderr="An error occurred (Throttled)")
            self.aliases[key] = arguments[arguments.index("--function-version") + 1]
            return subprocess.CompletedProcess(arguments, 0, stdout="{}", stderr="")
        return subprocess.CompletedProcess(arguments, 0, stdout=f"{self.aliases[key]}\n", stderr="")


class RollbackCommandTests(unittest.TestCase):
    """The rollback command, run when a check after the shift fails."""

    def run_command(
        self, fake: FakeRollbackAws, moves: list[dict[str, str]], in_flight: dict[str, str] | None = None
    ) -> tuple[int, str, str, str]:
        """Run rollback against files in a scratch directory.

        Args:
            fake: The AWS CLI stand-in.
            moves: The moved.jsonl entries.
            in_flight: The canary deployment left in flight, or None.

        Returns:
            The exit code, the summary line, the rolled-back file and what was printed.
        """
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (scratch / "moved.jsonl").write_text("".join(json.dumps(m) + "\n" for m in moves))
        if in_flight is not None:
            (scratch / "canary-deployment.json").write_text(json.dumps(in_flight))
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            code = subject.main(
                [
                    "rollback",
                    "--moved",
                    str(scratch / "moved.jsonl"),
                    "--canary-deployment",
                    str(scratch / "canary-deployment.json"),
                    "--region",
                    "us-west-2",
                    "--deployment-polls",
                    "3",
                    "--rolled-back-out",
                    str(scratch / "rolled-back.jsonl"),
                    "--result-out",
                    str(scratch / "result.txt"),
                ],
                runner=fake,
                sleeper=lambda _: None,
            )
        rolled = (scratch / "rolled-back.jsonl").read_text() if (scratch / "rolled-back.jsonl").exists() else ""
        return code, (scratch / "result.txt").read_text(), rolled, printed.getvalue()

    def test_restores_every_moved_alias_and_still_fails(self) -> None:
        """Each moved alias goes back to its previous version with weights cleared, and the run stays red."""
        fake = FakeRollbackAws({("a-api", "live"): "5", ("a-worker", "live"): "8"})
        moves = [
            {"function": "a-api", "alias": "live", "from": "4", "to": "5"},
            {"function": "a-worker", "alias": "live", "from": "7", "to": "8"},
        ]
        code, line, rolled, printed = self.run_command(fake, moves)
        self.assertEqual(code, 1)
        self.assertEqual(fake.aliases, {("a-api", "live"): "4", ("a-worker", "live"): "7"})
        self.assertTrue(line.startswith("rollback=rolled back"))
        self.assertIn("a-api:live from v5 to v4", line)
        self.assertIn("a-worker:live from v8 to v7", line)
        self.assertIn("::error::", printed)
        self.assertEqual(
            [json.loads(entry) for entry in rolled.splitlines()],
            [{"function": "a-api", "alias": "live", "to": "4"}, {"function": "a-worker", "alias": "live", "to": "7"}],
        )
        update = next(call for call in fake.calls if call[1:3] == ["lambda", "update-alias"])
        self.assertEqual(update[update.index("--routing-config") + 1], '{"AdditionalVersionWeights":{}}')

    def test_nothing_moved_rolls_nothing_back(self) -> None:
        """When no alias had moved, as after a failed pre-shift check, it touches nothing and exits zero."""
        fake = FakeRollbackAws({})
        code, line, rolled, _ = self.run_command(fake, [])
        self.assertEqual((code, fake.calls, rolled), (0, [], ""))
        self.assertIn("nothing was rolled back", line)

    def test_stops_a_canary_still_in_flight_and_restores_its_alias(self) -> None:
        """A CodeDeploy deployment still running is stopped with auto-rollback and its alias pinned back."""
        fake = FakeRollbackAws({("a-api", "live"): "5"}, statuses=("InProgress", "InProgress", "Stopped"))
        in_flight = {"deployment_id": "d-1", "function": "a-api", "alias": "live", "from": "4", "to": "5"}
        code, line, _, _ = self.run_command(fake, [], in_flight)
        self.assertEqual(code, 1)
        stop = next(call for call in fake.calls if call[1:3] == ["deploy", "stop-deployment"])
        self.assertIn("--auto-rollback-enabled", stop)
        self.assertEqual(fake.aliases[("a-api", "live")], "4")
        self.assertIn("CodeDeploy deployment d-1 ended Stopped", line)
        self.assertIn("a-api:live from v5 to v4", line)

    def test_does_not_stop_a_deployment_that_already_ended(self) -> None:
        """A deployment that already succeeded is not stopped; its alias is still restored once."""
        fake = FakeRollbackAws({("a-api", "live"): "5"})
        in_flight = {"deployment_id": "d-1", "function": "a-api", "alias": "live", "from": "4", "to": "5"}
        moves = [{"function": "a-api", "alias": "live", "from": "4", "to": "5"}]
        self.run_command(fake, moves, in_flight)
        self.assertFalse(any(call[1:3] == ["deploy", "stop-deployment"] for call in fake.calls))
        self.assertEqual(sum(1 for call in fake.calls if call[1:3] == ["lambda", "update-alias"]), 1)

    def test_reports_an_alias_it_could_not_restore(self) -> None:
        """An alias whose update fails is named as not rolled back, and the others are still restored."""
        fake = FakeRollbackAws(
            {("a-api", "live"): "5", ("a-worker", "live"): "8"}, failing_updates=frozenset({("a-api", "live")})
        )
        moves = [
            {"function": "a-api", "alias": "live", "from": "4", "to": "5"},
            {"function": "a-worker", "alias": "live", "from": "7", "to": "8"},
        ]
        code, line, rolled, _ = self.run_command(fake, moves)
        self.assertEqual(code, 1)
        self.assertTrue(line.startswith("rollback=FAILED"))
        self.assertIn("NOT rolled back: a-api:live", line)
        self.assertEqual(fake.aliases[("a-worker", "live")], "7")
        self.assertEqual([json.loads(entry)["function"] for entry in rolled.splitlines()], ["a-worker"])

    def test_a_malformed_moves_file_fails(self) -> None:
        """A moves line missing its versions fails rather than guessing."""
        code, line, _, _ = self.run_command(FakeRollbackAws({}), [{"function": "a-api", "alias": "live"}])
        self.assertEqual(code, 1)
        self.assertTrue(line.startswith("rollback=FAILED"))


if __name__ == "__main__":
    unittest.main()
