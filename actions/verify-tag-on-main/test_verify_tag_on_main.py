"""The verify-tag-on-main script, run against a stub `gh` on PATH that records its arguments."""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "verify_tag_on_main.sh"
SHA = "0123456789abcdef0123456789abcdef01234567"


@dataclass(frozen=True)
class Harness:
    """Paths for one stubbed run.

    Attributes:
        bin_dir: Directory put first on PATH, holding the stub gh.
        args_log: File the stub writes its arguments to, one per line.
        reply: File whose contents the stub prints.
        exit_code: File holding the status the stub exits with.
    """

    bin_dir: Path
    args_log: Path
    reply: Path
    exit_code: Path


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    """A bin directory holding a stub gh that replays a canned reply and exit status."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    harness = Harness(
        bin_dir=bin_dir,
        args_log=tmp_path / "gh_args",
        reply=tmp_path / "gh_reply",
        exit_code=tmp_path / "gh_exit",
    )
    stub = bin_dir / "gh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" > "{harness.args_log}"\n'
        f'cat "{harness.reply}"\n'
        f'exit "$(cat "{harness.exit_code}")"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return harness


def run(
    harness: Harness, reply: str, exit_code: int = 0, **overrides: str
) -> subprocess.CompletedProcess[str]:
    """Run the script with the action's environment against the stub gh.

    Args:
        harness: The stub's paths.
        reply: What the stub gh prints.
        exit_code: The status the stub gh exits with.
        **overrides: Environment values that replace the defaults.

    Returns:
        The completed process.
    """
    harness.reply.write_text(reply, encoding="utf-8")
    harness.exit_code.write_text(str(exit_code), encoding="utf-8")
    env = {
        "PATH": f"{harness.bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GH_TOKEN": "not-a-real-token",
        "VERIFY_SHA": SHA,
        "VERIFY_BASE": "main",
        "VERIFY_REPOSITORY": "WebbPulse/webbpulse-python",
    }
    env.update(overrides)
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False
    )


def errors(result: subprocess.CompletedProcess[str]) -> list[str]:
    """The `::error` lines the script printed."""
    return [line for line in result.stdout.splitlines() if line.startswith("::error")]


@pytest.mark.parametrize("status", ["identical", "behind"])
def test_commit_on_main_passes(harness: Harness, status: str) -> None:
    """A commit identical to or behind main is on main, so the publish goes ahead."""
    result = run(harness, f"{status}\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert errors(result) == []


@pytest.mark.parametrize("status", ["ahead", "diverged"])
def test_commit_off_main_fails(harness: Harness, status: str) -> None:
    """A commit ahead of or diverged from main is not on main, so the publish fails."""
    result = run(harness, f"{status}\n")
    assert result.returncode == 1
    assert errors(result) == [
        f"::error title=Not on main::{SHA} is {status} relative to main, refusing to publish."
    ]


def test_api_error_fails(harness: Harness) -> None:
    """A compare call that fails, such as a 404 for an unknown sha, fails rather than passing."""
    result = run(harness, "", exit_code=1)
    assert result.returncode == 1
    assert errors(result) == [
        f"::error title=Not on main::Could not compare {SHA} with main in "
        "WebbPulse/webbpulse-python, refusing to publish."
    ]


def test_compares_base_against_sha_in_the_repository(harness: Harness) -> None:
    """The stub sees the compare endpoint for base...sha and the status query."""
    result = run(harness, "behind\n", VERIFY_BASE="release")
    assert result.returncode == 0, result.stdout + result.stderr
    assert harness.args_log.read_text(encoding="utf-8").splitlines() == [
        "api",
        f"repos/WebbPulse/webbpulse-python/compare/release...{SHA}",
        "--jq",
        ".status",
    ]


def test_custom_base_names_it_in_the_annotation(harness: Harness) -> None:
    """The annotation title names the base the commit had to be on."""
    result = run(harness, "ahead\n", VERIFY_BASE="release")
    assert errors(result) == [
        f"::error title=Not on release::{SHA} is ahead relative to release, refusing to publish."
    ]


@pytest.mark.parametrize("name", ["VERIFY_SHA", "VERIFY_REPOSITORY"])
def test_empty_input_fails_without_calling_the_api(harness: Harness, name: str) -> None:
    """An empty sha or repository fails rather than comparing against a malformed path."""
    result = run(harness, "identical\n", **{name: ""})
    assert result.returncode == 1
    assert len(errors(result)) == 1
    assert not harness.args_log.exists()


def load_action() -> dict[str, object]:
    """The parsed action.yml."""
    action = yaml.safe_load((HERE / "action.yml").read_text(encoding="utf-8"))
    assert isinstance(action, dict)
    return action


def test_inputs_and_defaults_match_the_readme() -> None:
    """The inputs and defaults are the ones the workflows README documents."""
    action = load_action()
    inputs = action["inputs"]
    assert isinstance(inputs, dict)
    assert {name: spec["default"] for name, spec in inputs.items()} == {
        "sha": "${{ github.sha }}",
        "base": "main",
        "token": "${{ github.token }}",
        "repository": "${{ github.repository }}",
    }
    assert all(spec["required"] is False for spec in inputs.values())


def test_every_input_has_a_description() -> None:
    """Each input carries a non-empty description."""
    inputs = load_action()["inputs"]
    assert isinstance(inputs, dict)
    assert all(str(spec.get("description", "")).strip() for spec in inputs.values())


def test_action_passes_inputs_through_env() -> None:
    """The step reads its inputs from env and never interpolates them into the script."""
    runs = load_action()["runs"]
    assert isinstance(runs, dict)
    (step,) = runs["steps"]
    assert "${{" not in step["run"]
    assert step["env"] == {
        "GH_TOKEN": "${{ inputs.token }}",
        "VERIFY_SHA": "${{ inputs.sha }}",
        "VERIFY_BASE": "${{ inputs.base }}",
        "VERIFY_REPOSITORY": "${{ inputs.repository }}",
        "VERIFY_SCRIPT": "${{ github.action_path }}/verify_tag_on_main.sh",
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
