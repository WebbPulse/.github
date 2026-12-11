"""Summarise a Semgrep SARIF file and decide whether its findings fail the job.

code-scanning.yml runs Semgrep without `--error`, so a finding never fails the scan itself.
This script reads the SARIF it wrote, counts the findings at each SARIF level, writes a job
summary table, and exits non-zero only when the caller asked to fail on a level and at least
one finding reaches it. It uses only the standard library, so the workflow runs it with the
runner's Python and installs nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal, cast

Level = Literal["error", "warning", "note", "none"]
FailOn = Literal["none", "error", "warning"]

LEVELS: tuple[Level, ...] = ("error", "warning", "note", "none")
FAIL_ON_CHOICES: tuple[FailOn, ...] = ("none", "error", "warning")
DEFAULT_LEVEL: Level = "warning"


def _as_mapping(value: object) -> Mapping[str, object]:
    """Narrow a parsed JSON value to an object, or an empty one.

    Args:
        value: Any value json.load produced.

    Returns:
        The value when it is a JSON object, otherwise an empty mapping.
    """
    if isinstance(value, dict):
        return cast("dict[str, object]", value)
    return {}


def _as_list(value: object) -> list[object]:
    """Narrow a parsed JSON value to an array, or an empty one.

    Args:
        value: Any value json.load produced.

    Returns:
        The value when it is a JSON array, otherwise an empty list.
    """
    if isinstance(value, list):
        return cast("list[object]", value)
    return []


def _level(value: object) -> Level | None:
    """Read a SARIF level string.

    Args:
        value: The `level` field of a result or a rule's default configuration.

    Returns:
        The level when it is one SARIF defines, otherwise None.
    """
    for level in LEVELS:
        if value == level:
            return level
    return None


def count_levels(sarif: Mapping[str, object]) -> Counter[Level]:
    """Count the results of every run in a SARIF log by their effective level.

    A result's own `level` wins. Without one, the level comes from its rule's
    `defaultConfiguration`, and without that SARIF's default of `warning` applies.

    Args:
        sarif: The parsed SARIF log.

    Returns:
        How many results sit at each level.
    """
    counts: Counter[Level] = Counter()
    for run in _as_list(sarif.get("runs")):
        run_map = _as_mapping(run)
        driver = _as_mapping(_as_mapping(run_map.get("tool")).get("driver"))
        rule_levels: dict[str, Level] = {}
        for rule in _as_list(driver.get("rules")):
            rule_map = _as_mapping(rule)
            rule_id = rule_map.get("id")
            level = _level(_as_mapping(rule_map.get("defaultConfiguration")).get("level"))
            if isinstance(rule_id, str) and level is not None:
                rule_levels[rule_id] = level
        for result in _as_list(run_map.get("results")):
            result_map = _as_mapping(result)
            level = _level(result_map.get("level"))
            if level is None:
                rule_id = result_map.get("ruleId")
                level = rule_levels.get(rule_id, DEFAULT_LEVEL) if isinstance(rule_id, str) else DEFAULT_LEVEL
            counts[level] += 1
    return counts


def failing_count(counts: Counter[Level], fail_on: FailOn) -> int:
    """Count the findings at or above the level the caller fails on.

    Args:
        counts: Findings per level, from count_levels.
        fail_on: `none` never fails, `error` fails on error findings, and `warning` fails
            on error and warning findings.

    Returns:
        The number of findings that fail the job.
    """
    if fail_on == "none":
        return 0
    if fail_on == "error":
        return counts["error"]
    return counts["error"] + counts["warning"]


def summary_markdown(counts: Counter[Level], fail_on: FailOn) -> str:
    """Render the job summary table.

    Args:
        counts: Findings per level, from count_levels.
        fail_on: The level the caller fails on.

    Returns:
        A Markdown table of findings per level, with the fail-on setting under it.
    """
    lines = ["### Semgrep findings", "", "| Level | Findings |", "| --- | --- |"]
    lines.extend(f"| {level} | {counts[level]} |" for level in LEVELS)
    lines.extend(["", f"Fail on: `{fail_on}`.", ""])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Summarise a SARIF file and return the job's exit status.

    Args:
        argv: Command line arguments, without the program name. None reads sys.argv.

    Returns:
        1 when findings reach the fail-on level, otherwise 0.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sarif", type=Path, help="The SARIF file Semgrep wrote.")
    parser.add_argument("--fail-on", choices=FAIL_ON_CHOICES, default="none")
    args = parser.parse_args(argv)
    sarif_path = cast("Path", args.sarif)
    fail_on = cast("FailOn", args.fail_on)

    with sarif_path.open(encoding="utf-8") as handle:
        sarif = _as_mapping(json.load(handle))
    counts = count_levels(sarif)
    summary = summary_markdown(counts, fail_on)
    print(summary)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(summary + "\n")

    failing = failing_count(counts, fail_on)
    if failing:
        print(f"::error::{failing} Semgrep finding(s) at or above {fail_on}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
