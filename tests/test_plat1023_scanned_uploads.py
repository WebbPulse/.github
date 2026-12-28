"""Test output uploads go through the scan, and CodeArtifact tokens stay in the install step (PLAT-1023)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
UPLOAD_ACTION = "actions/upload-artifact"
SCANNED_SUFFIX = "/actions/scanned-upload"
CREDENTIAL_TO_ENV = re.compile(r"(?i)(?:password|token|secret)[a-z0-9_]*\}?=.*(?<!\\)\$\{?GITHUB_ENV\b")


def load(path: Path) -> dict[str, object]:
    """Load one workflow or action file.

    Args:
        path: The file.

    Returns:
        The parsed document.
    """
    return cast("dict[str, object]", yaml.safe_load(path.read_text(encoding="utf-8")))


def job_steps(workflow: str, job: str) -> list[dict[str, object]]:
    """Return the steps of one job.

    Args:
        workflow: The workflow file name.
        job: The job id.

    Returns:
        The job's steps.
    """
    jobs = cast("dict[str, dict[str, object]]", load(WORKFLOWS / workflow)["jobs"])
    return cast("list[dict[str, object]]", jobs[job]["steps"])


def named(steps: list[dict[str, object]], name: str) -> dict[str, object]:
    """Return the one step with the given name.

    Args:
        steps: The steps to search.
        name: The step name.

    Returns:
        The step.
    """
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, name
    return matches[0]


def inputs(step: dict[str, object]) -> dict[str, object]:
    """Return a step's `with` mapping.

    Args:
        step: The step.

    Returns:
        Its inputs, empty when it has none.
    """
    return cast("dict[str, object]", step.get("with") or {})


RAW_UPLOAD_ALLOWLIST: dict[tuple[str, str, str], str] = {}


@pytest.mark.parametrize("workflow", ["e2e.yml", "e2e-local.yml", "python-ci.yml", "typescript-ci.yml"])
def test_no_test_output_is_uploaded_directly(workflow: str) -> None:
    """Every upload in the shared test workflows goes through the scan.

    A raw upload is allowed only for pure JSON metadata the workflow writes itself, and only as an
    entry in RAW_UPLOAD_ALLOWLIST keyed by workflow, job and step name, whose value says why.
    """
    jobs = cast("dict[str, dict[str, object]]", load(WORKFLOWS / workflow)["jobs"])
    direct = [
        f"{job}: {step.get('name')}"
        for job, body in jobs.items()
        for step in cast("list[dict[str, object]]", body.get("steps") or [])
        if str(step.get("uses", "")).startswith(UPLOAD_ACTION)
        and (workflow, job, str(step.get("name"))) not in RAW_UPLOAD_ALLOWLIST
    ]
    assert direct == []
    assert all(reason.strip() for reason in RAW_UPLOAD_ALLOWLIST.values())


@pytest.mark.parametrize(
    ("workflow", "setup"),
    [
        ("python-ci.yml", "./.python-ci-tooling/actions/python-ci-setup"),
        ("typescript-ci.yml", "./.typescript-ci-tooling/actions/typescript-ci-setup"),
    ],
)
def test_ci_uploads_scan_for_the_setup_credentials(workflow: str, setup: str) -> None:
    """In a job that reaches CodeArtifact, each upload scans for the token and the role's keys by value."""
    jobs = cast("dict[str, dict[str, object]]", load(WORKFLOWS / workflow)["jobs"])
    wired = 0
    for body in jobs.values():
        steps = cast("list[dict[str, object]]", body.get("steps") or [])
        setups = [step for step in steps if step.get("uses") == setup]
        uploads = [step for step in steps if str(step.get("uses", "")).endswith(SCANNED_SUFFIX)]
        if not setups or not uploads:
            continue
        assert setups[0]["id"] == "ci-setup"
        for step in uploads:
            environment = cast("dict[str, str]", step["env"])
            known = str(inputs(step)["known-secret-env"])
            for name, output in (
                ("SCAN_CODEARTIFACT_TOKEN", "codeartifact-token"),
                ("SCAN_AWS_ACCESS_KEY_ID", "aws-access-key-id"),
                ("SCAN_AWS_SECRET_ACCESS_KEY", "aws-secret-access-key"),
                ("SCAN_AWS_SESSION_TOKEN", "aws-session-token"),
            ):
                assert environment[name] == f"${{{{ steps.ci-setup.outputs.{output} }}}}"
                assert f"'{name}'" in known
            wired += 1
    assert wired > 0


@pytest.mark.parametrize("path", ["actions/python-ci-setup/action.yml", "actions/typescript-ci-setup/action.yml"])
def test_the_setup_actions_expose_their_credentials_for_the_scan(path: str) -> None:
    """Each setup action outputs the masked token and the role's keys so the caller's uploads can scan for them."""
    outputs = cast("dict[str, dict[str, str]]", load(ROOT / path)["outputs"])
    assert set(outputs) == {"codeartifact-token", "aws-access-key-id", "aws-secret-access-key", "aws-session-token"}
    for name in ("aws-access-key-id", "aws-secret-access-key", "aws-session-token"):
        assert outputs[name]["value"] == f"${{{{ steps.codeartifact-aws.outputs.{name} }}}}"
    step = outputs["codeartifact-token"]["value"].split(".")[1]
    producer = next(item for item in action_steps(path) if item.get("id") == step)
    run = str(producer["run"])
    assert run.index('echo "::add-mask::$TOKEN"') < run.index('echo "codeartifact-token=$TOKEN" >> "$GITHUB_OUTPUT"')


def test_e2e_local_clears_the_npm_token_after_the_frontend_install() -> None:
    """The npm token stays for the frontend install, is gone before the build and suite, and is scanned for."""
    steps = job_steps("e2e-local.yml", "e2e-local")
    login = named(steps, "Log in to CodeArtifact for npm")
    assert login["id"] == "codeartifact-npm"
    assert str(login["run"]).index('echo "::add-mask::$TOKEN"') < str(login["run"]).index('echo "token=$TOKEN"')
    order = [str(step.get("name")) for step in steps]
    assert ":_authToken=/d" in str(named(steps, "Remove the npm login")["run"])
    assert order.index("Remove the npm login") == order.index("Install the frontend dependencies") + 1
    assert order.index("Remove the npm login") < order.index("Build the SPA") < order.index("Run the suite")
    for name in (
        "Upload the affected test report",
        "Upload the browser artifacts",
        "Upload the junit report",
        "Upload the stack logs",
    ):
        step = named(steps, name)
        assert cast("dict[str, str]", step["env"])["SCAN_CODEARTIFACT_NPM_TOKEN"] == (
            "${{ steps.codeartifact-npm.outputs.token }}"
        )
        assert "'SCAN_CODEARTIFACT_NPM_TOKEN'" in str(inputs(step)["known-secret-env"])


@pytest.mark.parametrize(
    ("workflow", "job", "name"),
    [
        ("python-ci.yml", "discover", "Share the planned durations with the shards"),
        ("python-ci.yml", "domain-tests", "Upload the coverage report"),
        ("python-ci.yml", "shared-tests", "Upload the coverage report"),
        ("typescript-ci.yml", "vitest-plan", "Upload the shard plan"),
        ("typescript-ci.yml", "vitest-shards", "Upload the shard report"),
    ],
)
def test_an_artifact_a_later_job_needs_fails_closed(workflow: str, job: str, name: str) -> None:
    """A withheld coverage or shard artifact fails its job, so the gate downstream never passes on it."""
    step = named(job_steps(workflow, job), name)
    assert str(step["uses"]).endswith(SCANNED_SUFFIX)
    assert inputs(step)["enforce"] == "true"
    assert "scanned-upload-tooling" not in str(step.get("if", ""))


@pytest.mark.parametrize(
    ("workflow", "job", "names"),
    [
        ("e2e.yml", "e2e", ["Upload the browser artifacts", "Upload the junit report"]),
        (
            "e2e-local.yml",
            "e2e-local",
            [
                "Upload the affected test report",
                "Upload the browser artifacts",
                "Upload the junit report",
                "Upload the stack logs",
            ],
        ),
    ],
)
def test_e2e_uploads_scan_for_the_codeartifact_token(workflow: str, job: str, names: list[str]) -> None:
    """The install step hands its token to the uploads only, which scan for it by value."""
    steps = job_steps(workflow, job)
    install = named(steps, "Install the e2e dependency group")
    assert install["id"] == "e2e-install"
    assert 'echo "codeartifact-token=$TOKEN" >> "$GITHUB_OUTPUT"' in str(install["run"])
    for name in names:
        step = named(steps, name)
        environment = cast("dict[str, str]", step["env"])
        assert environment["SCAN_CODEARTIFACT_TOKEN"] == "${{ steps.e2e-install.outputs.codeartifact-token }}"
        known = str(inputs(step)["known-secret-env"])
        assert "'SCAN_CODEARTIFACT_TOKEN'" in known
        prefix = "SCAN_" if workflow == "e2e-local.yml" else ""
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
            assert f"'{prefix}{name}'" in known


@pytest.mark.parametrize(
    ("job", "name"),
    [
        ("e2e", "Upload the browser artifacts"),
        ("e2e", "Upload the junit report"),
        ("zap-baseline", "Upload the ZAP reports"),
    ],
)
def test_e2e_uploads_still_scan_for_the_environment_role(job: str, name: str) -> None:
    """The deployed suite keeps its AWS credentials, so each upload names them."""
    known = str(inputs(named(job_steps("e2e.yml", job), name))["known-secret-env"])
    assert "'AWS_ACCESS_KEY_ID'" in known
    assert "'AWS_SECRET_ACCESS_KEY'" in known
    assert "'AWS_SESSION_TOKEN'" in known


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/e2e.yml",
        ".github/workflows/e2e-local.yml",
        ".github/workflows/mutation.yml",
        ".github/workflows/container-image.yml",
        "actions/python-ci-setup/action.yml",
        "actions/typescript-ci-setup/action.yml",
    ],
)
def test_no_credential_is_written_to_the_job_environment(path: str) -> None:
    """No script hands a password or token to every later step through `$GITHUB_ENV`."""
    lines = (ROOT / path).read_text(encoding="utf-8").splitlines()
    assert [line.strip() for line in lines if CREDENTIAL_TO_ENV.search(line)] == []


def codeartifact_configure(steps: list[dict[str, object]]) -> dict[str, object]:
    """Return the step that assumes the CodeArtifact role.

    Args:
        steps: The steps to search.

    Returns:
        The step with id `codeartifact-aws`.
    """
    matches = [step for step in steps if step.get("id") == "codeartifact-aws"]
    assert len(matches) == 1
    return matches[0]


def action_steps(path: str) -> list[dict[str, object]]:
    """Return the steps of one composite action.

    Args:
        path: The action file, relative to the repository root.

    Returns:
        The action's steps.
    """
    runs = cast("dict[str, object]", load(ROOT / path)["runs"])
    return cast("list[dict[str, object]]", runs["steps"])


@pytest.mark.parametrize(
    ("source", "consumers"),
    [
        ("e2e-local.yml", ["Log in to CodeArtifact for npm", "Install the e2e dependency group"]),
        ("mutation.yml", ["Log in to CodeArtifact for npm", "Install the project"]),
        ("actions/python-ci-setup/action.yml", ["Install dependencies"]),
        ("actions/typescript-ci-setup/action.yml", ["Log in to CodeArtifact for npm"]),
    ],
)
def test_the_codeartifact_role_reaches_only_its_consumers(
    source: str, consumers: list[str]
) -> None:
    """The role's credentials are step outputs passed to the login and install steps, not job env."""
    if source.startswith("actions/"):
        steps = action_steps(source)
    else:
        jobs = cast("dict[str, dict[str, object]]", load(WORKFLOWS / source)["jobs"])
        steps = next(
            cast("list[dict[str, object]]", body["steps"])
            for body in jobs.values()
            if any(step.get("id") == "codeartifact-aws" for step in cast("list[dict[str, object]]", body.get("steps") or []))
        )
    configure = inputs(codeartifact_configure(steps))
    assert configure["output-credentials"] is True
    assert configure["output-env-credentials"] is False
    for name in consumers:
        environment = cast("dict[str, str]", named(steps, name)["env"])
        assert environment["AWS_SESSION_TOKEN"] == "${{ steps.codeartifact-aws.outputs.aws-session-token }}"


@pytest.mark.parametrize(
    ("workflow", "job", "suite"),
    [
        ("typescript-ci.yml", "typescript-ci", "Unit tests"),
        ("typescript-ci.yml", "playwright", "Run Playwright tests"),
        ("typescript-ci.yml", "playwright-report", "Merge the Playwright reports"),
        ("typescript-ci.yml", "property-tests", "Run the property tests"),
        ("typescript-ci.yml", "vitest-shards", "Unit tests"),
        ("typescript-ci.yml", "vitest-report", "Merge the unit test reports"),
        ("mutation.yml", "mutation", "Run Stryker"),
    ],
)
def test_the_npm_login_is_gone_before_the_tests_run(workflow: str, job: str, suite: str) -> None:
    """The npm token leaves the npm config between the install and the first test step."""
    order = [str(step.get("name")) for step in job_steps(workflow, job)]
    assert ":_authToken=/d" in str(named(job_steps(workflow, job), "Remove the npm login")["run"])
    install = "Install the project" if workflow == "mutation.yml" else "Set up Node.js and install dependencies"
    assert order.index(install) < order.index("Remove the npm login") < order.index(suite)
