"""PLAT-1143: preset-monitor.yml only reads, and only it requires every release."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
MONITOR = WORKFLOWS / "preset-monitor.yml"


def test_the_monitor_runs_on_main_without_write_access_or_secrets() -> None:
    """It never runs on a pull request and has nothing to write with."""
    text = MONITOR.read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    assert set(workflow[True]) == {"schedule", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"monitor"}
    job = workflow["jobs"]["monitor"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["permissions"] == {"contents": "read"}
    assert job["timeout-minutes"] <= 10
    assert "environment" not in job
    assert "secrets." not in text
    assert "github.token" not in text


def test_the_monitor_only_compares() -> None:
    """Its one command is the strict comparison, its actions are pinned, and it keeps no token."""
    steps = yaml.safe_load(MONITOR.read_text(encoding="utf-8"))["jobs"]["monitor"]["steps"]
    assert [step["run"] for step in steps if "run" in step] == [
        "python3 -I actions/standards/sync_presets.py --require-all"
    ]
    used = [step["uses"] for step in steps if "uses" in step]
    assert all(re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}", action) for action in used)
    assert steps[0]["with"]["persist-credentials"] is False


def test_no_other_workflow_requires_every_release() -> None:
    """A webbpulse-python release must not turn unrelated pull requests red."""
    users = {
        path.name
        for path in WORKFLOWS.glob("*.yml")
        if "--require-all" in path.read_text(encoding="utf-8")
    }
    assert users == {"preset-monitor.yml"}
