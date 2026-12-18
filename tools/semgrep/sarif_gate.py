"""Summarise a Semgrep SARIF file and decide whether its findings fail the job.

code-scanning.yml runs Semgrep without `--error`, so a finding never fails the scan itself.
This script reads the SARIF it wrote, counts the findings at each SARIF level, writes a job
summary table, and exits non-zero only when the caller asked to fail on a level and at least
one finding reaches it. With `--annotate` it also prints one workflow command per finding, so
each shows as an annotation on its file and line; standards.yml uses that for its report-only
org rules run, where code scanning is not available. It uses only the standard library, so
the workflow runs it with the runner's Python and installs nothing.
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
Command = Literal["error", "warning", "notice"]

LEVELS: tuple[Level, ...] = ("error", "warning", "note", "none")
FAIL_ON_CHOICES: tuple[FailOn, ...] = ("none", "error", "warning")
DEFAULT_LEVEL: Level = "warning"
COMMANDS: dict[Level, Command] = {
    "error": "error",
    "warning": "warning",
    "note": "notice",
    "none": "notice",
}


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


def _rule_levels(run: Mapping[str, object]) -> dict[str, Level]:
    """Read the default level each rule of a SARIF run declares.

    Args:
        run: One run of a SARIF log.

    Returns:
        A mapping from rule ID to the level its `defaultConfiguration` names.
    """
    driver = _as_mapping(_as_mapping(run.get("tool")).get("driver"))
    rule_levels: dict[str, Level] = {}
    for rule in _as_list(driver.get("rules")):
        rule_map = _as_mapping(rule)
        rule_id = rule_map.get("id")
        level = _level(_as_mapping(rule_map.get("defaultConfiguration")).get("level"))
        if isinstance(rule_id, str) and level is not None:
            rule_levels[rule_id] = level
    return rule_levels


def _effective_level(result: Mapping[str, object], rule_levels: Mapping[str, Level]) -> Level:
    """Resolve the level of one SARIF result.

    Args:
        result: One result of a SARIF run.
        rule_levels: The run's rule default levels, from _rule_levels.

    Returns:
        The result's own level, else its rule's default level, else SARIF's default.
    """
    level = _level(result.get("level"))
    if level is not None:
        return level
    rule_id = result.get("ruleId")
    return rule_levels.get(rule_id, DEFAULT_LEVEL) if isinstance(rule_id, str) else DEFAULT_LEVEL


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
        rule_levels = _rule_levels(run_map)
        for result in _as_list(run_map.get("results")):
            counts[_effective_level(_as_mapping(result), rule_levels)] += 1
    return counts


def _escape_data(value: str) -> str:
    """Escape the message of a workflow command.

    Args:
        value: The raw message text.

    Returns:
        The text with `%`, carriage returns and newlines percent-encoded.
    """
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(value: str) -> str:
    """Escape a property value of a workflow command.

    Args:
        value: The raw property value.

    Returns:
        The value escaped as a message, with `:` and `,` percent-encoded as well.
    """
    return _escape_data(value).replace(":", "%3A").replace(",", "%2C")


def _annotation(result: Mapping[str, object], level: Level) -> str:
    """Render one SARIF result as a workflow command annotation.

    The title is the last dotted segment of the rule ID, because Semgrep prefixes the IDs of
    rules loaded from a path with that path.

    Args:
        result: One result of a SARIF run.
        level: The result's effective level.

    Returns:
        A `::error`, `::warning` or `::notice` line naming the file, line and rule.
    """
    properties: list[str] = []
    locations = _as_list(result.get("locations"))
    physical = _as_mapping(_as_mapping(locations[0]).get("physicalLocation")) if locations else {}
    uri = _as_mapping(physical.get("artifactLocation")).get("uri")
    if isinstance(uri, str) and uri:
        properties.append(f"file={_escape_property(uri)}")
        line = _as_mapping(physical.get("region")).get("startLine")
        if isinstance(line, int) and not isinstance(line, bool):
            properties.append(f"line={line}")
    rule_id = result.get("ruleId")
    if isinstance(rule_id, str) and rule_id:
        properties.append(f"title={_escape_property(rule_id.rsplit('.', 1)[-1])}")
    text = _as_mapping(result.get("message")).get("text")
    message = text if isinstance(text, str) and text else "Semgrep finding."
    joined = f" {','.join(properties)}" if properties else ""
    return f"::{COMMANDS[level]}{joined}::{_escape_data(message)}"


def annotations(sarif: Mapping[str, object]) -> list[str]:
    """Render every result of a SARIF log as a workflow command annotation.

    Args:
        sarif: The parsed SARIF log.

    Returns:
        One annotation line per result, in log order, at the result's effective level.
    """
    lines: list[str] = []
    for run in _as_list(sarif.get("runs")):
        run_map = _as_mapping(run)
        rule_levels = _rule_levels(run_map)
        for result in _as_list(run_map.get("results")):
            result_map = _as_mapping(result)
            lines.append(_annotation(result_map, _effective_level(result_map, rule_levels)))
    return lines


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
    parser.add_argument(
        "--annotate",
        action="store_true",
        help="Also print each finding as a workflow command annotation on its file and line.",
    )
    args = parser.parse_args(argv)
    sarif_path = cast("Path", args.sarif)
    fail_on = cast("FailOn", args.fail_on)
    annotate = bool(args.annotate)

    with sarif_path.open(encoding="utf-8") as handle:
        sarif = _as_mapping(json.load(handle))
    counts = count_levels(sarif)
    if annotate:
        for line in annotations(sarif):
            print(line)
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
