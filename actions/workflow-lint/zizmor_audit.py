"""Run a chosen subset of zizmor's audits over a repository's workflows and actions.

zizmor's configuration can only disable audits, not select them, so this script
writes a configuration that disables every audit of the pinned zizmor release
outside the chosen subset, keeping only the per-finding `ignore` lists of the
caller's own `zizmor.yml`, and then keeps only findings from the chosen audits in
case the pinned audit list has drifted. Findings print as warnings and a step
summary table; they fail the run only when enforcement is on.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final, Literal

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import workflow_lint

HERE: Final = Path(__file__).resolve().parent
KNOWN_AUDITS_FILE: Final = HERE / "zizmor-audits.txt"
CALLER_CONFIG_PATHS: Final = (
    "zizmor.yml",
    "zizmor.yaml",
    ".github/zizmor.yml",
    ".github/zizmor.yaml",
)
DEPENDABOT_PATHS: Final = frozenset(
    {".github/dependabot.yml", ".github/dependabot.yaml"}
)
Severity = Literal["informational", "low", "medium", "high"]
CallerRules = dict[str, dict[str, list[str]]]


def escape_data(value: str) -> str:
    """Escape a workflow command's message the way the Actions toolkit does.

    Args:
        value: The text to print after the command's `::`.

    Returns:
        The text with `%`, carriage returns and newlines percent-encoded, so it
        cannot end the command or start another.
    """
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(value: str) -> str:
    """Escape a workflow command property value the way the Actions toolkit does.

    Args:
        value: The value of a property such as `file` or `title`.

    Returns:
        The value escaped as data, with `:` and `,` also percent-encoded so it
        cannot end the property list or add a property.
    """
    return escape_data(value).replace(":", "%3A").replace(",", "%2C")


def error_command(message: str) -> str:
    """Format a message as an escaped `::error` workflow command.

    Args:
        message: The error text.

    Returns:
        The `::error::` workflow command.
    """
    return f"::error::{escape_data(message)}"


class ZizmorError(Exception):
    """zizmor could not be run, or printed something that is not its JSON report."""


@dataclass(frozen=True)
class ZizmorFinding:
    """One zizmor finding, reduced to what the report needs.

    Attributes:
        ident: The audit that produced it, such as `template-injection`.
        severity: zizmor's severity for it.
        description: zizmor's one-line description.
        path: The repository-relative file it is in.
        line: Its 1-based line number.
    """

    ident: str
    severity: str
    description: str
    path: str
    line: int

    def render(self) -> str:
        """Format the finding as a plain line.

        Returns:
            `path:line: [ident] description (severity)`.
        """
        return f"{self.path}:{self.line}: [{self.ident}] {self.description} ({self.severity})"

    def annotation(self, *, enforce: bool) -> str:
        """Format the finding as a GitHub Actions annotation.

        Args:
            enforce: Whether findings fail the run, which makes this an error
                rather than a warning.

        Returns:
            A `::warning` or `::error` workflow command.
        """
        level = "error" if enforce else "warning"
        properties = ",".join(
            (
                f"file={escape_property(self.path)}",
                f"line={self.line}",
                f"title={escape_property(f'zizmor {self.ident}')}",
            )
        )
        message = escape_data(f"{self.description} ({self.severity})")
        return f"::{level} {properties}::{message}"


def parse_audits(raw: str) -> frozenset[str]:
    """Parse a comma or whitespace separated list of audit names.

    Args:
        raw: The audits as given on the command line.

    Returns:
        The lowercased audit names.
    """
    return frozenset(audit.lower() for audit in re.split(r"[\s,]+", raw) if audit)


def load_known_audits(path: Path) -> list[str]:
    """Read the pinned zizmor release's audit names, one per line.

    Args:
        path: The audit list file.

    Returns:
        The audit names in file order.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip()]


def load_caller_rules(root: Path) -> CallerRules:
    """Read the `ignore` lists of the caller's own zizmor configuration.

    Only per-finding `ignore` entries are kept. A caller's `disable` or `config`
    settings are dropped, so a repository cannot switch off or loosen an audit
    the shared workflow selected.

    Args:
        root: The repository root.

    Returns:
        Each audit's `ignore` list keyed by audit name; empty when there is no
        configuration or it ignores nothing.
    """
    for relative in CALLER_CONFIG_PATHS:
        candidate = root / relative
        if not candidate.is_file():
            continue
        document: object = yaml.safe_load(candidate.read_text(encoding="utf-8"))
        rules = document.get("rules") if isinstance(document, dict) else None
        if not isinstance(rules, dict):
            return {}
        return {
            str(name): {"ignore": [str(entry) for entry in ignore]}
            for name, settings in rules.items()
            if isinstance(settings, dict)
            and isinstance(ignore := settings.get("ignore"), list)
        }
    return {}


def build_config(
    known: Sequence[str],
    selected: frozenset[str],
    caller_rules: CallerRules,
) -> dict[str, dict[str, dict[str, object]]]:
    """Build a zizmor configuration that runs only the selected audits.

    Args:
        known: Every audit of the pinned zizmor release.
        selected: The audits to keep running.
        caller_rules: The caller's `ignore` lists, kept as they are.

    Returns:
        The configuration, ready to dump as YAML.
    """
    rules: dict[str, dict[str, object]] = {
        name: {"ignore": list(settings["ignore"])}
        for name, settings in caller_rules.items()
    }
    for audit in known:
        if audit not in selected:
            rules.setdefault(audit, {})["disable"] = True
    return {"rules": rules}


def discover_inputs(root: Path) -> list[PurePosixPath]:
    """List the tracked files zizmor should audit.

    Args:
        root: The repository root.

    Returns:
        Tracked workflows, action definitions and Dependabot configuration.
    """
    listing = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    paths = (PurePosixPath(entry) for entry in listing.split("\0") if entry)
    return sorted(
        path
        for path in paths
        if workflow_lint.is_workflow(path)
        or workflow_lint.is_action(path)
        or str(path) in DEPENDABOT_PATHS
    )


def relative_path(root: Path, verbatim: str) -> str:
    """Express a path zizmor reported relative to the repository root.

    Args:
        root: The repository root.
        verbatim: The path as zizmor printed it.

    Returns:
        The repository-relative POSIX path, or the path unchanged when it lies
        outside the root.
    """
    path = Path(verbatim)
    if not path.is_absolute():
        return PurePosixPath(path).as_posix()
    try:
        return path.relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def primary_location(locations: object) -> tuple[str, int] | None:
    """Find the file and line of a finding's primary location.

    Args:
        locations: The finding's `locations` array from zizmor's JSON.

    Returns:
        The verbatim path and 1-based line, or None when there is no usable
        primary location.
    """
    if not isinstance(locations, list):
        return None
    for location in locations:
        if not isinstance(location, dict):
            continue
        symbolic = location.get("symbolic")
        concrete = location.get("concrete")
        if not isinstance(symbolic, dict) or not isinstance(concrete, dict):
            continue
        if symbolic.get("kind") != "Primary":
            continue
        key = symbolic.get("key")
        local = key.get("Local") if isinstance(key, dict) else None
        verbatim = local.get("verbatim_path") if isinstance(local, dict) else None
        span = concrete.get("location")
        start = span.get("start_point") if isinstance(span, dict) else None
        row = start.get("row") if isinstance(start, dict) else None
        if isinstance(verbatim, str) and isinstance(row, int):
            return verbatim, row + 1
    return None


def parse_findings(
    root: Path, report: str, selected: frozenset[str]
) -> Iterator[ZizmorFinding]:
    """Turn zizmor's JSON report into findings from the selected audits.

    Args:
        root: The repository root.
        report: zizmor's `--format json` output.
        selected: The audits whose findings to keep.

    Yields:
        Each unignored finding of a selected audit.

    Raises:
        ZizmorError: When the report is not a JSON array.
    """
    try:
        document: object = json.loads(report)
    except json.JSONDecodeError as error:
        raise ZizmorError(
            f"zizmor printed something other than JSON: {error}"
        ) from error
    if not isinstance(document, list):
        message = "zizmor's JSON report is not an array of findings."
        raise ZizmorError(message)
    for entry in document:
        if not isinstance(entry, dict) or entry.get("ignored") is True:
            continue
        ident = entry.get("ident")
        if not isinstance(ident, str) or ident not in selected:
            continue
        determinations = entry.get("determinations")
        severity = (
            determinations.get("severity") if isinstance(determinations, dict) else None
        )
        description = entry.get("desc")
        location = primary_location(entry.get("locations"))
        if location is None:
            continue
        yield ZizmorFinding(
            ident=ident,
            severity=str(severity or "Unknown"),
            description=str(description or ident),
            path=relative_path(root, location[0]),
            line=location[1],
        )


def run_zizmor(
    executable: str,
    root: Path,
    config: Path,
    inputs: Sequence[PurePosixPath],
    min_severity: Severity,
) -> str:
    """Run zizmor offline and return its JSON report.

    Args:
        executable: The zizmor command.
        root: The repository root, used as the working directory.
        config: The generated configuration file.
        inputs: Repository-relative files to audit.
        min_severity: The lowest severity to report.

    Returns:
        zizmor's standard output.

    Raises:
        ZizmorError: When zizmor exits non-zero, which with `--no-exit-codes`
            means the tool itself failed.
    """
    command = [
        executable,
        "--offline",
        "--no-exit-codes",
        "--no-progress",
        "--format",
        "json",
        "--min-severity",
        min_severity,
        "--config",
        str(config),
        *(str(path) for path in inputs),
    ]
    completed = subprocess.run(  # noqa: S603
        command, cwd=root, capture_output=True, text=True, check=False
    )
    if completed.returncode != 0:
        raise ZizmorError(
            f"zizmor exited {completed.returncode}: {completed.stderr.strip()}"
        )
    return completed.stdout


def summary_markdown(
    findings: Sequence[ZizmorFinding], selected: frozenset[str], *, enforce: bool
) -> str:
    """Render the step summary for a zizmor run.

    Args:
        findings: The findings to report.
        selected: The audits that ran.
        enforce: Whether findings fail the run.

    Returns:
        The Markdown to append to `GITHUB_STEP_SUMMARY`.
    """
    mode = "enforced" if enforce else "report-only"
    audits = ", ".join(f"`{audit}`" for audit in sorted(selected))
    lines = [f"### zizmor ({mode})", "", f"Audits: {audits}", ""]
    if not findings:
        lines.append("No findings.")
        return "\n".join(lines) + "\n"
    lines.extend(
        ["| File | Line | Audit | Severity | Finding |", "|---|---|---|---|---|"]
    )
    lines.extend(
        f"| `{finding.path}` | {finding.line} | `{finding.ident}` | "
        f"{finding.severity} | {finding.description} |"
        for finding in findings
    )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """Audit a repository with the selected zizmor audits.

    Args:
        argv: Command line arguments; defaults to `sys.argv[1:]`.

    Returns:
        0 when the audit passes or is report-only, 1 when it is enforced and
        found something, 2 when the audit list or zizmor itself is broken.
    """
    parser = argparse.ArgumentParser(description="Run a subset of zizmor's audits.")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--audits", default="")
    parser.add_argument("--enforce", choices=("true", "false"), default="false")
    parser.add_argument("--zizmor", default="zizmor")
    parser.add_argument("--known-audits", type=Path, default=KNOWN_AUDITS_FILE)
    parser.add_argument(
        "--min-severity",
        choices=("informational", "low", "medium", "high"),
        default="medium",
    )
    arguments = parser.parse_args(argv)
    root: Path = arguments.repo_root
    enforce = arguments.enforce == "true"
    annotate = os.environ.get("GITHUB_ACTIONS") == "true"
    selected = parse_audits(arguments.audits)
    if not selected:
        print("No zizmor audits selected; skipping zizmor.")
        return 0
    known = load_known_audits(arguments.known_audits)
    unknown = sorted(selected.difference(known))
    if unknown:
        message = (
            f"Unknown zizmor audits: {', '.join(unknown)}. "
            f"Known audits: {', '.join(known)}."
        )
        print(error_command(message) if annotate else message)
        return 2
    config = build_config(known, selected, load_caller_rules(root))
    inputs = discover_inputs(root)
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as scratch:
        config_path = Path(scratch) / "zizmor.yml"
        config_path.write_text(yaml.safe_dump(config, sort_keys=True), encoding="utf-8")
        try:
            report = run_zizmor(
                arguments.zizmor, root, config_path, inputs, arguments.min_severity
            )
            findings = sorted(
                parse_findings(root, report, selected),
                key=lambda finding: (finding.path, finding.line, finding.ident),
            )
        except ZizmorError as error:
            print(error_command(str(error)) if annotate else str(error))
            return 2
    for finding in findings:
        print(finding.annotation(enforce=enforce) if annotate else finding.render())
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as summary:
            summary.write(summary_markdown(findings, selected, enforce=enforce))
    mode = "enforced" if enforce else "report-only"
    print(f"zizmor ({mode}) audited {len(inputs)} files: {len(findings)} findings.")
    return 1 if enforce and findings else 0


if __name__ == "__main__":
    sys.exit(main())
