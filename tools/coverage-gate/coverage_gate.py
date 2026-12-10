"""Summarise a coverage report and fail when it is below the line or branch threshold.

The report is either the JSON that `coverage json` writes for Python, or a Vitest v8
report: `coverage-summary.json` from the `json-summary` reporter, or, when that is
absent, `coverage-final.json` from the default `json` reporter. The totals are written
as a Markdown table to the job summary. A threshold is a percentage from 0 to 100; the
gate passes at or above it and fails below it. An empty threshold is not checked.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

Metric = Literal["lines", "branches"]
ReportFormat = Literal["python", "vitest"]


class GateError(Exception):
    """A report or threshold the gate cannot evaluate."""


@dataclass(frozen=True)
class Total:
    """Covered and coverable counts for one metric.

    Attributes:
        covered: How many lines or branches the tests reached.
        total: How many lines or branches could have been reached.
    """

    covered: int
    total: int

    def percent(self) -> Decimal:
        """Return the coverage as a percentage, 100 when nothing was coverable.

        Returns:
            The covered share of the total, scaled to 0 to 100.
        """
        if self.total == 0:
            return Decimal(100)
        return Decimal(self.covered) * 100 / Decimal(self.total)

    def meets(self, minimum: Decimal) -> bool:
        """Tell whether the coverage is at or above a threshold, without rounding.

        Args:
            minimum: The threshold percentage.

        Returns:
            True when covered / total is at least minimum / 100.
        """
        if self.total == 0:
            return True
        return Decimal(self.covered) * 100 >= minimum * Decimal(self.total)


def parse_threshold(name: str, value: str) -> Decimal | None:
    """Read one threshold input.

    Args:
        name: The input's name, for the error message.
        value: The raw input; empty or whitespace means not set.

    Returns:
        The threshold, or None when it is not set.

    Raises:
        GateError: When the value is not a number from 0 to 100.
    """
    text = value.strip()
    if not text:
        return None
    try:
        threshold = Decimal(text)
    except InvalidOperation as error:
        message = f"{name} must be a percentage from 0 to 100, got {value!r}"
        raise GateError(message) from error
    if not threshold.is_finite() or threshold < 0 or threshold > 100:
        message = f"{name} must be a percentage from 0 to 100, got {value!r}"
        raise GateError(message)
    return threshold


def read_json(path: Path) -> dict[str, object]:
    """Load a JSON object from a report file.

    Args:
        path: The report.

    Returns:
        The decoded object.

    Raises:
        GateError: When the file is missing or does not hold a JSON object.
    """
    if not path.is_file():
        message = f"coverage report {path} does not exist"
        raise GateError(message)
    document: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        message = f"coverage report {path} is not a JSON object"
        raise GateError(message)
    return {str(key): value for key, value in document.items()}


def count(table: object, key: str) -> int:
    """Read a non-negative integer field from a report table.

    Args:
        table: The decoded JSON table.
        key: The field to read.

    Returns:
        The field's value.

    Raises:
        GateError: When the table or field is missing or not a non-negative integer.
    """
    if not isinstance(table, dict):
        message = f"expected a table holding {key!r}"
        raise GateError(message)
    value: object = table.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        message = f"expected a non-negative integer for {key!r}, got {value!r}"
        raise GateError(message)
    return value


def python_totals(path: Path) -> dict[Metric, Total]:
    """Read the totals of a `coverage json` report.

    Args:
        path: The report.

    Returns:
        The line and branch totals. Branches are 0 of 0 when branch coverage was off.
    """
    totals = read_json(path).get("totals")
    lines = Total(count(totals, "covered_lines"), count(totals, "num_statements"))
    if isinstance(totals, dict) and "num_branches" in totals:
        branches = Total(count(totals, "covered_branches"), count(totals, "num_branches"))
    else:
        branches = Total(0, 0)
    return {"lines": lines, "branches": branches}


def vitest_summary_totals(path: Path) -> dict[Metric, Total]:
    """Read the totals of a Vitest `coverage-summary.json` report.

    Args:
        path: The report.

    Returns:
        The line and branch totals.
    """
    total = read_json(path).get("total")
    if not isinstance(total, dict):
        message = f"coverage report {path} has no total table"
        raise GateError(message)
    return {
        "lines": Total(count(total.get("lines"), "covered"), count(total.get("lines"), "total")),
        "branches": Total(
            count(total.get("branches"), "covered"), count(total.get("branches"), "total")
        ),
    }


def hit_counts(table: object) -> list[int]:
    """Flatten an istanbul hit-count table into its counts.

    Args:
        table: A `s` table of counts or a `b` table of count arrays.

    Returns:
        Every count in the table.

    Raises:
        GateError: When the table is not a mapping of counts or count arrays.
    """
    if not isinstance(table, dict):
        message = "expected an istanbul hit-count table"
        raise GateError(message)
    counts: list[int] = []
    for value in table.values():
        items = value if isinstance(value, list) else [value]
        for item in items:
            if not isinstance(item, int) or isinstance(item, bool):
                message = f"expected an integer hit count, got {item!r}"
                raise GateError(message)
            counts.append(item)
    return counts


def statement_lines(statement_map: object, hits: object) -> dict[int, int]:
    """Map each line that starts a statement to its highest hit count, as istanbul does.

    Args:
        statement_map: The file's `statementMap`.
        hits: The file's `s` table.

    Returns:
        The hit count of every coverable line.

    Raises:
        GateError: When the tables do not have the istanbul shape.
    """
    if not isinstance(statement_map, dict) or not isinstance(hits, dict):
        message = "expected istanbul statementMap and s tables"
        raise GateError(message)
    lines: dict[int, int] = {}
    for key, location in statement_map.items():
        start = location.get("start") if isinstance(location, dict) else None
        line = start.get("line") if isinstance(start, dict) else None
        hit = hits.get(key, 0)
        if not isinstance(line, int) or not isinstance(hit, int):
            message = f"statement {key!r} has no start line or hit count"
            raise GateError(message)
        lines[line] = max(lines.get(line, 0), hit)
    return lines


def vitest_final_totals(path: Path) -> dict[Metric, Total]:
    """Total a Vitest `coverage-final.json` istanbul report across its files.

    Args:
        path: The report.

    Returns:
        The line and branch totals.

    Raises:
        GateError: When a file entry does not have the istanbul shape.
    """
    covered_lines = total_lines = covered_branches = total_branches = 0
    for name, entry in read_json(path).items():
        if not isinstance(entry, dict):
            message = f"coverage entry for {name} is not a table"
            raise GateError(message)
        lines = statement_lines(entry.get("statementMap"), entry.get("s"))
        total_lines += len(lines)
        covered_lines += sum(1 for hit in lines.values() if hit > 0)
        branches = hit_counts(entry.get("b", {}))
        total_branches += len(branches)
        covered_branches += sum(1 for hit in branches if hit > 0)
    return {
        "lines": Total(covered_lines, total_lines),
        "branches": Total(covered_branches, total_branches),
    }


def load_totals(report_format: ReportFormat, report: Path) -> dict[Metric, Total]:
    """Read the totals for one report format.

    Args:
        report_format: `python` for a coverage.py JSON file, `vitest` for a Vitest
            coverage directory.
        report: The JSON file for `python`, the coverage directory for `vitest`.

    Returns:
        The line and branch totals.

    Raises:
        GateError: When a Vitest directory holds neither JSON report.
    """
    if report_format == "python":
        return python_totals(report)
    summary = report / "coverage-summary.json"
    if summary.is_file():
        return vitest_summary_totals(summary)
    final = report / "coverage-final.json"
    if final.is_file():
        return vitest_final_totals(final)
    message = (
        f"{report} holds neither coverage-summary.json nor coverage-final.json; "
        "run the tests with --coverage and keep the json or json-summary reporter"
    )
    raise GateError(message)


def evaluate(
    totals: dict[Metric, Total], thresholds: dict[Metric, Decimal | None]
) -> list[str]:
    """Compare the totals against the thresholds that are set.

    Args:
        totals: The line and branch totals.
        thresholds: The threshold per metric, None where it is not set.

    Returns:
        One message per metric below its threshold.
    """
    failures: list[str] = []
    for metric, minimum in thresholds.items():
        if minimum is None:
            continue
        total = totals[metric]
        if not total.meets(minimum):
            failures.append(
                f"{metric} coverage {total.percent():.2f}% "
                f"({total.covered}/{total.total}) is below the {minimum}% minimum"
            )
    return failures


def summary_table(
    title: str,
    totals: dict[Metric, Total],
    thresholds: dict[Metric, Decimal | None],
    *,
    enforced: bool,
) -> str:
    """Render the totals and thresholds as a Markdown job summary.

    Args:
        title: The summary heading.
        totals: The line and branch totals.
        thresholds: The threshold per metric, None where it is not set.
        enforced: Whether a miss fails the job.

    Returns:
        The Markdown text.
    """
    rows = [f"## {title}", "", "| Metric | Covered | Total | Coverage | Minimum | Result |"]
    rows.append("| --- | --- | --- | --- | --- | --- |")
    for metric, total in totals.items():
        minimum = thresholds[metric]
        if minimum is None:
            limit, result = "not set", "-"
        else:
            limit = f"{minimum}%"
            result = "pass" if total.meets(minimum) else "fail"
            if result == "fail" and not enforced:
                result = "below, not enforced"
        rows.append(
            f"| {metric.capitalize()} | {total.covered} | {total.total} "
            f"| {total.percent():.2f}% | {limit} | {result} |"
        )
    if not enforced:
        rows.extend(
            ["", "Only part of the suite ran, so the totals are reported but not gated."]
        )
    return "\n".join(rows) + "\n"


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("python", "vitest"), required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--min-lines", default="")
    parser.add_argument("--min-branches", default="")
    parser.add_argument("--title", default="Coverage")
    parser.add_argument("--advisory", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    """Run the gate.

    Args:
        argv: The arguments after the program name.

    Returns:
        0 when every set threshold is met or the run is advisory, 1 otherwise.
    """
    arguments = parse_args(argv)
    try:
        thresholds: dict[Metric, Decimal | None] = {
            "lines": parse_threshold("coverage_min_lines", arguments.min_lines),
            "branches": parse_threshold("coverage_min_branches", arguments.min_branches),
        }
        totals = load_totals(arguments.format, arguments.report)
    except (GateError, json.JSONDecodeError) as error:
        print(f"::error::{error}")
        return 1
    enforced = not arguments.advisory
    table = summary_table(arguments.title, totals, thresholds, enforced=enforced)
    print(table)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(table)
    failures = evaluate(totals, thresholds)
    for failure in failures:
        level = "error" if enforced else "notice"
        print(f"::{level}::{failure}")
    if failures and enforced:
        return 1
    if not failures:
        print("Coverage meets every threshold that is set.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
