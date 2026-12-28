"""SEC-89: browser output recorded with credentials in the job is never uploaded unscanned."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def raw_upload_paths(name: str) -> list[str]:
    """Return the path input of every direct actions/upload-artifact step in a workflow.

    Args:
        name: The workflow file name.

    Returns:
        One path input per direct upload step.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return [
        str(step["with"]["path"])
        for job in document["jobs"].values()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]


@pytest.mark.parametrize(
    ("name", "directory"),
    [
        ("e2e-local.yml", "e2e-browser-artifacts"),
        ("typescript-ci.yml", "playwright-report"),
        ("typescript-ci.yml", "test-results"),
    ],
)
def test_browser_output_is_not_uploaded_directly(name: str, directory: str) -> None:
    """No direct upload step names a directory that holds Playwright traces or reports."""
    paths = raw_upload_paths(name)
    assert paths
    assert [path for path in paths if directory in path] == []
