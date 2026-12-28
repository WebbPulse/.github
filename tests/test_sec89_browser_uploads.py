"""SEC-89: browser output recorded with credentials in the job is never uploaded unscanned."""

from __future__ import annotations

from pathlib import Path
from typing import TypedDict, cast

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


class UploadInputs(TypedDict):
    """The inputs of an upload step that these tests read."""

    path: str


UploadStep = TypedDict("UploadStep", {"name": str, "uses": str, "with": UploadInputs})


def upload_steps(name: str) -> list[UploadStep]:
    """Return every upload step in a workflow, raw or scanned.

    Args:
        name: The workflow file name.

    Returns:
        The steps that use actions/upload-artifact or actions/scanned-upload.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return [
        cast("UploadStep", step)
        for job in document["jobs"].values()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        or str(step.get("uses", "")).endswith("/actions/scanned-upload")
    ]


@pytest.mark.parametrize(
    ("name", "directory"),
    [
        ("e2e-local.yml", "e2e-browser-artifacts"),
        ("typescript-ci.yml", "playwright-report"),
        ("typescript-ci.yml", "test-results"),
        ("typescript-ci.yml", "playwright-blobs"),
        ("typescript-ci.yml", "affected-playwright"),
    ],
)
def test_browser_output_is_uploaded_only_through_the_scan(name: str, directory: str) -> None:
    """Each directory that holds Playwright traces or reports is uploaded, and only by scanned-upload."""
    uploads = [step for step in upload_steps(name) if directory in step["with"]["path"]]
    assert uploads
    assert [step["name"] for step in uploads if not step["uses"].endswith("/actions/scanned-upload")] == []
