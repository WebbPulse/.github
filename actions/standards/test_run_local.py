"""The local entry point's defaults match the action and it runs under `python -I`."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_local

HERE = Path(__file__).resolve().parent


def action_inputs() -> dict[str, dict[str, str]]:
    """Read the inputs `action.yml` declares.

    Returns:
        Each input's settings by name.

    """
    document = yaml.safe_load((HERE / "action.yml").read_text(encoding="utf-8"))
    return document["inputs"]


def action_step() -> dict[str, object]:
    """Read the action step that calls the checker.

    Returns:
        The step whose `run` calls `standards.py`.

    """
    document = yaml.safe_load((HERE / "action.yml").read_text(encoding="utf-8"))
    steps = document["runs"]["steps"]
    return next(step for step in steps if "STANDARDS_SCRIPT" in step.get("run", ""))


def test_defaults_match_the_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With no arguments it checks the current directory with the action's allowlist."""
    monkeypatch.chdir(tmp_path)
    options = run_local.parse_arguments([])
    assert options.repo == tmp_path.resolve()
    assert options.pin is None
    assert options.allowlist == action_inputs()["allowlist"]["default"]
    assert options.tooling_root == HERE.parent.parent


def test_arguments_override_the_defaults(tmp_path: Path) -> None:
    """A repository, pin and allowlist on the command line replace the defaults."""
    options = run_local.parse_arguments(
        [str(tmp_path), "--pin", "v3.67.0", "--allowlist", "standards.toml"]
    )
    assert options.repo == tmp_path.resolve()
    assert options.pin == "v3.67.0"
    assert options.allowlist == "standards.toml"


def test_command_passes_the_action_flags(tmp_path: Path) -> None:
    """The checker gets the action's flags and tflint preset, and no event."""
    options = run_local.parse_arguments([str(tmp_path)])
    tooling = Path("/tooling")
    command = run_local.checker_command(Path("/venv/bin/python"), tooling, options)
    assert command[2] == str(tooling / "actions/standards/standards.py")
    flags = dict(zip(command[3::2], command[4::2], strict=True))
    assert flags == {
        "--repo-root": str(tmp_path.resolve()),
        "--allowlist": ".github/standards.toml",
        "--tflint-preset": str(tooling / "templates/tflint.hcl"),
        "--event-name": "",
    }
    step = action_step()
    for flag in ("--repo-root", "--allowlist", "--tflint-preset"):
        assert flag in str(step["run"])
    env = step["env"]
    assert isinstance(env, dict)
    preset = str(env["STANDARDS_TFLINT_PRESET"])
    action_path = "${{ github.action_path }}/"
    assert preset.startswith(action_path)
    resolved = (HERE / preset.removeprefix(action_path)).resolve()
    assert resolved == (HERE.parent.parent / "templates/tflint.hcl").resolve()


def test_environment_drops_the_event() -> None:
    """The event variables never reach the checker, so pull request rules stay off."""
    environ = {
        "PATH": "/bin",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": "e",
    }
    assert run_local.checker_environment(environ) == {"PATH": "/bin"}


@pytest.mark.parametrize("script", ["standards.py", "run_local.py"])
def test_scripts_import_under_isolated_mode(script: str) -> None:
    """Both scripts resolve sibling imports without their directory on the path."""
    result = subprocess.run(
        [sys.executable, "-I", str(HERE / script), "--help"],
        capture_output=True,
        text=True,
        check=False,
        cwd=HERE.parent.parent.parent,
    )
    assert result.returncode == 0, result.stderr
