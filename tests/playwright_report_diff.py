"""Fail when a Playwright report carries the pull request's diff (PLAT-1023)."""

from __future__ import annotations

import json
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path

DIFF_KEY = "gitDiff"


def has_key(value: object, key: str) -> bool:
    """Report whether a parsed JSON value holds a key at any depth.

    Args:
        value: The parsed value.
        key: The key to look for.

    Returns:
        True when any object in the value has the key.
    """
    if isinstance(value, dict):
        return key in value or any(has_key(child, key) for child in value.values())
    if isinstance(value, list):
        return any(has_key(child, key) for child in value)
    return False


def reports(directory: Path) -> Iterator[tuple[str, list[object]]]:
    """Read every blob and JSON report under a directory.

    Args:
        directory: The directory the reports were downloaded to.

    Yields:
        Each report's file name and its parsed JSON values.
    """
    for path in sorted(directory.rglob("*.zip")):
        with zipfile.ZipFile(path) as archive:
            lines = archive.read("report.jsonl").decode("utf-8").splitlines()
        yield path.name, [json.loads(line) for line in lines if line]
    for path in sorted(directory.rglob("*.json")):
        yield path.name, [json.loads(path.read_text(encoding="utf-8"))]


def main(arguments: list[str]) -> int:
    """Check the reports in one directory.

    Args:
        arguments: The directory, as the only item.

    Returns:
        0 when there are reports and none has a diff, 1 otherwise.
    """
    checked = list(reports(Path(arguments[0])))
    if not checked:
        print("::error::No Playwright report to check.")
        return 1
    found = [name for name, values in checked if has_key(values, DIFF_KEY)]
    for name in found:
        print(f"::error::{name} carries the pull request's diff in {DIFF_KEY}.")
    print(f"Checked {len(checked)} Playwright reports.")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
