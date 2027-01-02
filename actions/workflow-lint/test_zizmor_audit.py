"""The opt-in zizmor audit: its script, its wiring, and its pinned audit list."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import zizmor_audit

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
DOCS_ANCHOR = b"docs.zizmor.sh/audits/#"

WORKFLOW = """\
name: CI
on:
  pull_request:
permissions:
  contents: read
jobs:
  build:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - run: echo "${{ github.event.pull_request.title }}"
"""


def finding(
    ident: str, path: str, row: int, *, ignored: bool = False
) -> dict[str, object]:
    """Build one entry of zizmor's JSON report.

    Args:
        ident: The audit name.
        path: The verbatim path zizmor would print.
        row: The 0-based row of the primary location.
        ignored: Whether an ignore comment or rule suppressed it.

    Returns:
        The finding as zizmor serializes it.
    """
    return {
        "ident": ident,
        "desc": f"{ident} finding",
        "determinations": {
            "confidence": "High",
            "severity": "High",
            "persona": "Regular",
        },
        "locations": [
            {
                "symbolic": {
                    "key": {"Local": {"verbatim_path": path}},
                    "kind": "Related",
                },
                "concrete": {"location": {"start_point": {"row": 0, "column": 0}}},
            },
            {
                "symbolic": {
                    "key": {"Local": {"verbatim_path": path}},
                    "kind": "Primary",
                },
                "concrete": {"location": {"start_point": {"row": row, "column": 4}}},
            },
        ],
        "ignored": ignored,
    }


def fake_zizmor(
    tmp_path: Path, report: list[dict[str, object]], exit_code: int = 0
) -> Path:
    """Write an executable that records its arguments and prints a canned report.

    Args:
        tmp_path: Where to put it.
        report: The JSON findings it prints.
        exit_code: The status it exits with.

    Returns:
        The executable's path; its arguments land in `args.json` beside it.
    """
    script = tmp_path / "zizmor"
    record = tmp_path / "args.json"
    canned = tmp_path / "report.json"
    canned.write_text(json.dumps(report), encoding="utf-8")
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        f"print(open({str(canned)!r}).read())\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def make_repo(root: Path, files: dict[str, str]) -> Path:
    """Create a git repository holding the given files, all tracked.

    Args:
        root: Where to create the repository.
        files: File contents keyed by repository-relative path.

    Returns:
        The repository root.
    """
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)  # noqa: S607
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)  # noqa: S607
    return root


@pytest.fixture(autouse=True)
def plain_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Print plain lines and write no step summary, even inside Actions.

    Args:
        monkeypatch: pytest's environment patcher.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Create a repository with a workflow, an action, Dependabot config and a README.

    Args:
        tmp_path: pytest's per-test directory.

    Returns:
        The repository root.
    """
    return make_repo(
        tmp_path / "repo",
        {
            ".github/workflows/ci.yml": WORKFLOW,
            ".github/dependabot.yml": "version: 2\nupdates: []\n",
            "actions/thing/action.yml": "name: t\nruns:\n  using: composite\n  steps: []\n",
            "README.md": "hello\n",
        },
    )


def test_parse_audits_splits_on_commas_and_whitespace() -> None:
    """Audit names may be separated by commas, spaces or newlines."""
    assert zizmor_audit.parse_audits(
        " Template-Injection,\nartipacked  github-env,"
    ) == {
        "template-injection",
        "artipacked",
        "github-env",
    }


def test_no_audits_skips_zizmor(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty audit list never runs zizmor."""
    executable = fake_zizmor(tmp_path, [])
    status = zizmor_audit.main(
        ["--repo-root", str(repo), "--audits", " ", "--zizmor", str(executable)]
    )
    assert status == 0
    assert not (tmp_path / "args.json").exists()
    assert "skipping zizmor" in capsys.readouterr().out


def test_unknown_audit_fails_even_report_only(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A misspelled audit fails rather than silently auditing nothing."""
    executable = fake_zizmor(tmp_path, [])
    status = zizmor_audit.main(
        [
            "--repo-root",
            str(repo),
            "--audits",
            "template-injektion",
            "--zizmor",
            str(executable),
        ]
    )
    assert status == 2
    assert "Unknown zizmor audits: template-injektion" in capsys.readouterr().out
    assert not (tmp_path / "args.json").exists()


def test_build_config_disables_every_other_audit_and_keeps_caller_ignores() -> None:
    """Unselected audits are disabled; the caller's ignore lists survive."""
    caller: zizmor_audit.CallerRules = {
        "template-injection": {"ignore": ["ci.yml:12"]},
        "unpinned-uses": {"ignore": ["deploy.yml"]},
    }
    config = zizmor_audit.build_config(
        ["template-injection", "unpinned-uses", "artipacked"],
        frozenset({"template-injection"}),
        caller,
    )
    assert config == {
        "rules": {
            "template-injection": {"ignore": ["ci.yml:12"]},
            "unpinned-uses": {"ignore": ["deploy.yml"], "disable": True},
            "artipacked": {"disable": True},
        }
    }
    assert "disable" not in caller["unpinned-uses"]


def test_load_caller_rules_reads_github_zizmor_yml(tmp_path: Path) -> None:
    """The caller's .github/zizmor.yml ignore lists feed the generated config."""
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "zizmor.yml").write_text(
        "rules:\n  template-injection:\n    ignore: [ci.yml]\n", encoding="utf-8"
    )
    assert zizmor_audit.load_caller_rules(tmp_path) == {
        "template-injection": {"ignore": ["ci.yml"]}
    }
    assert zizmor_audit.load_caller_rules(tmp_path / "missing") == {}


def test_caller_config_cannot_disable_or_loosen_a_selected_audit(
    tmp_path: Path,
) -> None:
    """A caller's disable and config settings are dropped; only ignores survive."""
    (tmp_path / "zizmor.yml").write_text(
        yaml.safe_dump(
            {
                "rules": {
                    "template-injection": {"disable": True},
                    "unpinned-uses": {
                        "config": {"policies": {"*": "any"}},
                        "ignore": ["ci.yml:4"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    caller = zizmor_audit.load_caller_rules(tmp_path)
    assert caller == {"unpinned-uses": {"ignore": ["ci.yml:4"]}}
    config = zizmor_audit.build_config(
        ["template-injection", "unpinned-uses"],
        frozenset({"template-injection", "unpinned-uses"}),
        caller,
    )
    assert config == {"rules": {"unpinned-uses": {"ignore": ["ci.yml:4"]}}}


def test_annotation_escapes_workflow_commands() -> None:
    """Path, title and message are escaped so they cannot inject commands."""
    hostile = zizmor_audit.ZizmorFinding(
        ident="template-injection",
        severity="High",
        description="50% bad\r\n::error file=x::owned, really: yes",
        path=".github/workflows/a,b:c%d\n::warning::x.yml",
        line=7,
    )
    assert hostile.annotation(enforce=False) == (
        "::warning file=.github/workflows/a%2Cb%3Ac%25d%0A%3A%3Awarning%3A%3Ax.yml,"
        "line=7,title=zizmor template-injection::"
        "50%25 bad%0D%0A::error file=x::owned, really: yes (High)"
    )
    assert hostile.annotation(enforce=True).startswith("::error file=")


def test_tool_errors_are_escaped(
    tmp_path: Path,
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown audit name cannot smuggle a second workflow command."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    status = zizmor_audit.main(
        [
            "--repo-root",
            str(repo),
            "--audits",
            "bad%0A::warning::x",
            "--zizmor",
            str(tmp_path / "unused"),
        ]
    )
    assert status == 2
    output = capsys.readouterr().out
    assert output.startswith("::error::Unknown zizmor audits: bad%250a::warning::x.")
    assert output.count("\n") == 1


def test_report_only_warns_and_passes(
    tmp_path: Path,
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Report-only prints selected, unignored findings as warnings and exits 0."""
    report = [
        finding("template-injection", str(repo / ".github/workflows/ci.yml"), 10),
        finding("template-injection", ".github/workflows/ci.yml", 3, ignored=True),
        finding("artipacked", ".github/workflows/ci.yml", 9),
    ]
    executable = fake_zizmor(tmp_path, report)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    status = zizmor_audit.main(
        [
            "--repo-root",
            str(repo),
            "--audits",
            "template-injection",
            "--zizmor",
            str(executable),
        ]
    )
    out = capsys.readouterr().out
    assert status == 0
    assert (
        "::warning file=.github/workflows/ci.yml,line=11,title=zizmor template-injection::"
        "template-injection finding (High)"
    ) in out
    assert "artipacked" not in out
    assert "line=4" not in out
    assert "report-only" in summary.read_text(encoding="utf-8")
    assert (
        "| `.github/workflows/ci.yml` | 11 | `template-injection` |"
        in summary.read_text(encoding="utf-8")
    )


def test_enforce_fails_on_findings(
    tmp_path: Path,
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforced findings print as errors and fail the run."""
    executable = fake_zizmor(
        tmp_path, [finding("template-injection", ".github/workflows/ci.yml", 10)]
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    status = zizmor_audit.main(
        [
            "--repo-root",
            str(repo),
            "--audits",
            "template-injection",
            "--enforce",
            "true",
            "--zizmor",
            str(executable),
        ]
    )
    assert status == 1
    assert "::error file=.github/workflows/ci.yml,line=11," in capsys.readouterr().out


def test_enforce_passes_without_findings(tmp_path: Path, repo: Path) -> None:
    """Enforcement with nothing found passes."""
    executable = fake_zizmor(tmp_path, [])
    status = zizmor_audit.main(
        [
            "--repo-root",
            str(repo),
            "--audits",
            "template-injection",
            "--enforce",
            "true",
            "--zizmor",
            str(executable),
        ]
    )
    assert status == 0


def test_zizmor_runs_offline_on_tracked_inputs_with_generated_config(
    tmp_path: Path, repo: Path
) -> None:
    """Run zizmor with the offline flags, the severity floor and only tracked inputs."""
    executable = fake_zizmor(tmp_path, [])
    zizmor_audit.main(
        [
            "--repo-root",
            str(repo),
            "--audits",
            "template-injection",
            "--zizmor",
            str(executable),
        ]
    )
    arguments: list[str] = json.loads(
        (tmp_path / "args.json").read_text(encoding="utf-8")
    )
    assert arguments[:7] == [
        "--offline",
        "--no-exit-codes",
        "--no-progress",
        "--format",
        "json",
        "--min-severity",
        "medium",
    ]
    assert arguments[7] == "--config"
    assert arguments[9:] == [
        ".github/dependabot.yml",
        ".github/workflows/ci.yml",
        "actions/thing/action.yml",
    ]


def test_zizmor_failure_is_a_tool_error(tmp_path: Path, repo: Path) -> None:
    """A non-zero zizmor exit is a broken run, not a pass, even report-only."""
    executable = fake_zizmor(tmp_path, [], exit_code=1)
    status = zizmor_audit.main(
        [
            "--repo-root",
            str(repo),
            "--audits",
            "template-injection",
            "--zizmor",
            str(executable),
        ]
    )
    assert status == 2


def test_parse_findings_rejects_non_json(tmp_path: Path) -> None:
    """Output that is not zizmor's JSON array raises."""
    with pytest.raises(zizmor_audit.ZizmorError):
        list(zizmor_audit.parse_findings(tmp_path, "not json", frozenset({"x"})))
    with pytest.raises(zizmor_audit.ZizmorError):
        list(zizmor_audit.parse_findings(tmp_path, "{}", frozenset({"x"})))


def load(path: Path) -> dict[object, object]:
    """Parse a YAML document into a mapping.

    Args:
        path: The YAML file.

    Returns:
        Its top-level mapping.
    """
    document: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_action_installs_hash_pinned_zizmor_only_when_opted_in() -> None:
    """The composite action defaults to off and report-only, and installs by hash."""
    action = load(HERE / "action.yml")
    inputs = action["inputs"]
    assert isinstance(inputs, dict)
    assert inputs["zizmor-audits"]["default"] == ""
    assert inputs["zizmor-enforce"]["default"] == "false"
    steps = action["runs"]["steps"]
    by_name = {step["name"]: step for step in steps}
    install = by_name["Install zizmor"]
    assert install["if"] == "${{ inputs.zizmor-audits != '' }}"
    assert "--require-hashes" in install["run"]
    assert install["env"]["REQUIREMENTS"].endswith("/zizmor-requirements.txt")
    audit = by_name["Audit workflows with zizmor"]
    assert audit["if"] == "${{ !cancelled() && inputs.zizmor-audits != '' }}"
    assert audit["env"]["ZIZMOR_AUDITS"] == "${{ inputs.zizmor-audits }}"
    assert audit["env"]["ZIZMOR_ENFORCE"] == "${{ inputs.zizmor-enforce }}"


def test_reusable_workflow_passes_zizmor_inputs_through() -> None:
    """workflow-lint.yml audits template injection by default, report-only, and hands both inputs on."""
    workflow = load(WORKFLOWS / "workflow-lint.yml")
    inputs = workflow[True]["workflow_call"]["inputs"]
    assert inputs["zizmor-audits"] == {
        "description": inputs["zizmor-audits"]["description"],
        "type": "string",
        "required": False,
        "default": "template-injection",
    }
    assert inputs["zizmor-enforce"]["type"] == "boolean"
    assert inputs["zizmor-enforce"]["default"] is False
    steps = workflow["jobs"]["workflow-lint"]["steps"]
    lint = next(step for step in steps if step["name"] == "Lint workflows")
    assert lint["with"]["zizmor-audits"] == "${{ inputs.zizmor-audits }}"
    assert lint["with"]["zizmor-enforce"] == "${{ inputs.zizmor-enforce }}"


def test_own_ci_opts_into_template_injection_report_only() -> None:
    """Audit this repository for template injection, report-only."""
    job = load(WORKFLOWS / "ci.yml")["jobs"]["workflow-lint"]
    assert job["with"] == {"zizmor-audits": "template-injection"}


def pinned_version(requirements: Path) -> str:
    """Read the zizmor version a requirements file pins.

    Args:
        requirements: A uv-compiled requirements file.

    Returns:
        The pinned version.
    """
    match = re.search(
        r"^zizmor==(\S+)", requirements.read_text(encoding="utf-8"), re.MULTILINE
    )
    assert match is not None
    return match.group(1)


def test_zizmor_requirements_pin_linux_wheels_by_hash() -> None:
    """The action's requirements carry hashes, and CI tests the same release."""
    text = (HERE / "zizmor-requirements.txt").read_text(encoding="utf-8")
    assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", text)) >= 2
    assert pinned_version(HERE / "zizmor-requirements.txt") == pinned_version(
        REPO / "requirements-ci.txt"
    )


def test_pinned_audit_list_matches_installed_zizmor() -> None:
    """The audit list matches the pinned zizmor binary's own audit documentation links.

    Every audit links to `docs.zizmor.sh/audits/#<name>`, and the binary holds
    those links as adjacent string data, so each link must start with a listed
    audit and each listed audit must have a link. A zizmor bump that adds,
    renames or drops an audit fails here until zizmor-audits.txt is updated.
    """
    executable = shutil.which("zizmor")
    assert executable is not None, "Install requirements-ci.txt, which pins zizmor."
    version = subprocess.run(
        [executable, "--version"],
        capture_output=True,
        text=True,
        check=True,  # noqa: S603
    ).stdout.split()[-1]
    assert version == pinned_version(HERE / "zizmor-requirements.txt")
    known = zizmor_audit.load_known_audits(zizmor_audit.KNOWN_AUDITS_FILE)
    assert len(known) == len(set(known))
    binary = Path(executable).resolve().read_bytes()
    linked: set[str] = set()
    unlisted: list[str] = []
    for match in re.finditer(re.escape(DOCS_ANCHOR) + rb"([a-z0-9-]+)", binary):
        tail = match.group(1).decode()
        prefixes = [audit for audit in known if tail.startswith(audit)]
        if prefixes:
            linked.add(max(prefixes, key=len))
        else:
            unlisted.append(tail)
    assert unlisted == []
    assert sorted(set(known) - linked) == []
