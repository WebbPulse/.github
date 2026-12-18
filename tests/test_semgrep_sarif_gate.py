"""Behaviour of tools/semgrep/sarif_gate.py: level counting, the fail-on decision and the summary."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "semgrep"))

import sarif_gate  # noqa: E402

SARIF: dict[str, object] = {
    "version": "2.1.0",
    "runs": [
        {
            "tool": {
                "driver": {
                    "name": "Semgrep OSS",
                    "rules": [
                        {"id": "rule.injection", "defaultConfiguration": {"level": "error"}},
                        {"id": "rule.style", "defaultConfiguration": {"level": "note"}},
                        {"id": "rule.unconfigured"},
                    ],
                }
            },
            "results": [
                {"ruleId": "rule.injection"},
                {"ruleId": "rule.injection"},
                {"ruleId": "rule.style"},
                {"ruleId": "rule.style", "level": "warning"},
                {"ruleId": "rule.unconfigured"},
                {"ruleId": "rule.unknown"},
            ],
        }
    ],
}


def _write(tmp_path: Path, sarif: dict[str, object]) -> Path:
    """Write a SARIF log to a temporary file.

    Args:
        tmp_path: The pytest temporary directory.
        sarif: The SARIF log to write.

    Returns:
        The path of the written file.
    """
    path = tmp_path / "semgrep.sarif"
    path.write_text(json.dumps(sarif), encoding="utf-8")
    return path


def test_counts_results_by_their_effective_level() -> None:
    """A result's own level wins, then its rule's default, then SARIF's warning."""
    counts = sarif_gate.count_levels(SARIF)

    assert counts == {"error": 2, "note": 1, "warning": 3}


def test_counts_nothing_in_an_empty_log() -> None:
    """A log with no runs or a run with no results has no findings."""
    assert sum(sarif_gate.count_levels({}).values()) == 0
    assert sum(sarif_gate.count_levels({"runs": [{"results": []}]}).values()) == 0


@pytest.mark.parametrize(
    ("fail_on", "expected"),
    [("none", 0), ("error", 2), ("warning", 5)],
)
def test_failing_count_follows_the_fail_on_level(fail_on: sarif_gate.FailOn, expected: int) -> None:
    """`none` never fails, `error` counts errors, `warning` counts errors and warnings."""
    counts = sarif_gate.count_levels(SARIF)

    assert sarif_gate.failing_count(counts, fail_on) == expected


def test_report_only_run_passes_with_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default fail-on of none exits 0 however many findings there are."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert sarif_gate.main([str(_write(tmp_path, SARIF))]) == 0


def test_error_findings_fail_when_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With fail-on error, an error finding fails the job."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert sarif_gate.main([str(_write(tmp_path, SARIF)), "--fail-on", "error"]) == 1


def test_clean_log_passes_with_fail_on_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A log with no findings passes even at the strictest setting."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    clean = {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "Semgrep OSS"}}, "results": []}]}

    assert sarif_gate.main([str(_write(tmp_path, clean)), "--fail-on", "warning"]) == 0


def test_writes_the_job_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-level table is appended to the step summary file."""
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    sarif_gate.main([str(_write(tmp_path, SARIF)), "--fail-on", "error"])

    text = summary.read_text(encoding="utf-8")
    assert "| error | 2 |" in text
    assert "| warning | 3 |" in text
    assert "Fail on: `error`." in text


LOCATED: dict[str, object] = {
    "version": "2.1.0",
    "runs": [
        {
            "tool": {
                "driver": {
                    "name": "Semgrep OSS",
                    "rules": [
                        {
                            "id": "tmp.tools.semgrep.rules.gcp-org-iam-authoritative",
                            "defaultConfiguration": {"level": "warning"},
                        },
                        {"id": "rule.style", "defaultConfiguration": {"level": "note"}},
                    ],
                }
            },
            "results": [
                {
                    "ruleId": "tmp.tools.semgrep.rules.gcp-org-iam-authoritative",
                    "message": {"text": "Authoritative: 100% of bindings,\nincluding break-glass."},
                    "locations": [
                        {
                            "physicalLocation": {
                                "artifactLocation": {"uri": "infra/org,iam:main.tf"},
                                "region": {"startLine": 7},
                            }
                        }
                    ],
                },
                {"ruleId": "rule.style", "level": "error", "message": {"text": "Escalated."}},
                {"ruleId": "rule.style"},
            ],
        }
    ],
}


def test_annotations_name_the_file_line_and_short_rule_id() -> None:
    """Each result becomes a workflow command at its level, with properties and message escaped."""
    assert sarif_gate.annotations(LOCATED) == [
        "::warning file=infra/org%2Ciam%3Amain.tf,line=7,title=gcp-org-iam-authoritative"
        "::Authoritative: 100%25 of bindings,%0Aincluding break-glass.",
        "::error title=style::Escalated.",
        "::notice title=style::Semgrep finding.",
    ]


def test_annotations_of_a_clean_log_are_empty() -> None:
    """A log without results renders no annotation."""
    clean = {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "Semgrep OSS"}}, "results": []}]}

    assert sarif_gate.annotations(clean) == []


def test_annotate_prints_annotations_and_still_passes_report_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--annotate prints one command per finding and fail-on none keeps the exit status 0."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert sarif_gate.main([str(_write(tmp_path, LOCATED)), "--fail-on", "none", "--annotate"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if line.startswith("::")] == sarif_gate.annotations(LOCATED)


def test_annotations_are_off_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without --annotate only the summary table is printed."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    sarif_gate.main([str(_write(tmp_path, LOCATED))])

    assert not any(line.startswith("::") for line in capsys.readouterr().out.splitlines())
