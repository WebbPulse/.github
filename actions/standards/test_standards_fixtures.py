"""Every standards rule, run end to end against the fixture repositories.

Each `tests/fixtures/standards/<rule>/<case>.toml` describes a repository: the files
on the base branch, the files and commit messages the pull request adds, the pull
request event, and the published presets. The harness builds it as a git repository
under tmp_path, runs the checker, and compares its findings with `expect`.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import floor
import preset_files
import standards

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "standards"
TFLINT_PRESET = ROOT / "templates" / "tflint.hcl"
TODAY = "2026-12-09"
RULE_DIRECTORIES = (
    "markdown",
    "comment",
    "directive-scope",
    "pr-title",
    "ai-attribution",
    "floor",
    "shellcheck",
    "pr-trigger",
    "allowlist",
)


@dataclass(frozen=True)
class Fixture:
    """One fixture repository, parsed.

    Attributes:
        name: The fixture's path under the fixtures directory.
        expect: The findings the checker must report, as `path:line: rule` or `rule`.
        expect_messages: Text every one of which must appear in the output.
        event: The pull request fields, or None for a push.
        base: The files on the base branch.
        head: The files the pull request adds or changes.
        commits: The pull request's commit messages.
        presets: The published presets, by file name.

    """

    name: str
    expect: list[str]
    expect_messages: list[str]
    event: dict[str, str] | None
    base: dict[str, str]
    head: dict[str, str]
    commits: list[str] = field(default_factory=list[str])
    presets: dict[str, str] = field(default_factory=dict[str, str])


def string_table(value: object) -> dict[str, str]:
    """Narrow a fixture table to string keys and values.

    Args:
        value: A parsed TOML value.

    Returns:
        The table's string entries.

    """
    table = floor.as_table(value) or {}
    return {key: item for key, item in table.items() if isinstance(item, str)}


def load_fixture(path: Path) -> Fixture:
    """Parse a fixture file.

    Args:
        path: The fixture.

    Returns:
        The fixture.

    """
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    event = floor.as_table(document.get("event"))
    return Fixture(
        name=str(path.relative_to(FIXTURES)),
        expect=floor.strings(document.get("expect")),
        expect_messages=floor.strings(document.get("expect_messages")),
        event=string_table(event) if event is not None else None,
        base=string_table(document.get("base")),
        head=string_table(document.get("head")),
        commits=floor.strings(document.get("commits")),
        presets=string_table(document.get("presets")),
    )


def git(root: Path, *arguments: str) -> str:
    """Run git in a fixture repository.

    Args:
        root: The repository.
        *arguments: The git arguments.

    Returns:
        The standard output, stripped.

    """
    return subprocess.run(  # noqa: S603
        ["git", "-c", "commit.gpgsign=false", *arguments],  # noqa: S607
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def write_files(root: Path, files: dict[str, str]) -> None:
    """Write files into a fixture repository, marking shebang scripts executable.

    Args:
        root: The repository.
        files: The contents by relative path.

    """
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        if text.startswith("#!"):
            target.chmod(0o755)


def build(root: Path, fixture: Fixture) -> tuple[str, str]:
    """Create the fixture's git repository.

    Args:
        root: Where to create it.
        fixture: The fixture.

    Returns:
        The base branch commit and the pull request's head commit.

    """
    git(root, "init", "--quiet", "--initial-branch=main")
    git(root, "config", "user.email", "fixtures@example.invalid")
    git(root, "config", "user.name", "Fixtures")
    write_files(root, {"README.md": "fixture\n", **fixture.base})
    git(root, "add", "--all")
    git(root, "commit", "--quiet", "--message", "Base")
    base = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "--quiet", "-b", "feature")
    write_files(root, fixture.head)
    git(root, "add", "--all")
    messages = fixture.commits or ["PLAT-1: Change the fixture"]
    git(root, "commit", "--quiet", "--allow-empty", "--message", messages[0])
    for message in messages[1:]:
        git(root, "commit", "--quiet", "--allow-empty", "--message", message)
    return base, git(root, "rev-parse", "HEAD")


def write_event(path: Path, fixture: Fixture, base: str, head: str) -> None:
    """Write a pull request event payload for the fixture.

    Args:
        path: Where to write it.
        fixture: The fixture, which has an event.
        base: The base branch commit.
        head: The head commit.

    """
    event = fixture.event or {}
    payload = {
        "pull_request": {
            "title": event.get("title", ""),
            "body": event.get("body", ""),
            "user": {"login": event.get("user", "tyler")},
            "head": {"ref": event.get("head_ref", "tw/fixture"), "sha": head},
            "base": {"ref": event.get("base_ref", "main"), "sha": base},
        }
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def reported(output: str) -> list[str]:
    """Reduce the checker's plain output to `path:line: rule` and `rule` lines.

    Args:
        output: The checker's standard output.

    Returns:
        One entry per finding, sorted.

    """
    findings: list[str] = []
    for line in output.splitlines():
        if line.startswith("Checked ") or ": warning: " in line:
            continue
        head, _, _ = line.partition(": ")
        if head in standards.RULES:
            findings.append(head)
            continue
        parts = line.split(": ")
        findings.append(f"{parts[0]}: {parts[1]}")
    return sorted(findings)


def fixture_paths() -> list[Path]:
    """List every fixture file.

    Returns:
        The fixtures, sorted.

    """
    return sorted(FIXTURES.glob("*/*.toml"))


@pytest.fixture(autouse=True)
def plain_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Print plain lines rather than GitHub annotations, and write no summary.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)


@pytest.mark.parametrize(
    "path", fixture_paths(), ids=lambda path: f"{path.parent.name}/{path.stem}"
)
def test_fixture(
    path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each fixture reports exactly its expected findings.

    Args:
        path: The fixture file.
        tmp_path: The pytest temporary directory.
        monkeypatch: The pytest monkeypatch fixture.
        capsys: The pytest output capture fixture.

    """
    fixture = load_fixture(path)
    repository = tmp_path / "repo"
    repository.mkdir()
    base, head = build(repository, fixture)

    def read_preset(version: str, name: str) -> bytes:
        """Serve the fixture's presets in place of the shipped ones.

        Args:
            version: The pinned version.
            name: The preset file name.

        Returns:
            The preset's bytes.

        Raises:
            PresetUnavailableError: When the fixture has no such preset.

        """
        if name not in fixture.presets:
            message = f"the fixture has no {name} for {version}"
            raise preset_files.PresetUnavailableError(message)
        return fixture.presets[name].encode("utf-8")

    monkeypatch.setattr(preset_files, "read_preset", read_preset)
    arguments = [
        "--repo-root",
        str(repository),
        "--today",
        TODAY,
        "--tflint-preset",
        str(TFLINT_PRESET),
    ]
    if fixture.event is not None:
        event_path = tmp_path / "event.json"
        write_event(event_path, fixture, base, head)
        arguments += ["--event-name", "pull_request", "--event-path", str(event_path)]
    status = standards.main(arguments)
    output = capsys.readouterr().out
    assert reported(output) == sorted(fixture.expect), output
    for message in fixture.expect_messages:
        assert message in output, output
    assert status == (1 if fixture.expect else 0), output


def test_every_rule_has_passing_and_failing_fixtures() -> None:
    """Every rule has at least one passing and one failing fixture."""
    for rule in RULE_DIRECTORIES:
        stems = [path.stem for path in (FIXTURES / rule).glob("*.toml")]
        assert any(stem.startswith("pass") for stem in stems), rule
        assert any(stem.startswith("fail") for stem in stems), rule


def test_this_repository_passes(capsys: pytest.CaptureFixture[str]) -> None:
    """The repository holding the checker meets its own standards.

    Args:
        capsys: The pytest output capture fixture.

    """
    status = standards.main(
        [
            "--repo-root",
            str(ROOT),
            "--today",
            TODAY,
            "--tflint-preset",
            str(TFLINT_PRESET),
        ]
    )
    assert status == 0, capsys.readouterr().out


def test_absolute_allowlist_reports_like_a_relative_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An absolute `--allowlist` yields the same findings and matches as a relative one.

    Args:
        tmp_path: The pytest temporary directory.
        capsys: The pytest output capture fixture.

    """
    repository = tmp_path / "repo"
    repository.mkdir()
    fixture = Fixture(
        name="absolute-allowlist",
        expect=[],
        expect_messages=[],
        event=None,
        base={},
        head={
            ".github/standards.toml": (
                '[[allow]]\nrule = "floor"\npath = ".github/standards.toml"\n'
                'ticket = "PLAT-416"\nexpires = 2027-01-15\n'
            ),
            ".webbpulse/ruff.toml": '[lint]\nselect = ["ALL"]\n',
            "ruff.toml": 'extend = ".webbpulse/ruff.toml"\n',
            "docs/design.md": "a design\n",
        },
    )
    build(repository, fixture)
    outputs: list[str] = []
    statuses: list[int] = []
    for allowlist in (
        standards.DEFAULT_ALLOWLIST,
        str(repository / standards.DEFAULT_ALLOWLIST),
    ):
        statuses.append(
            standards.main(
                [
                    "--repo-root",
                    str(repository),
                    "--today",
                    TODAY,
                    "--allowlist",
                    allowlist,
                ]
            )
        )
        outputs.append(capsys.readouterr().out)
    relative, absolute = outputs
    assert absolute == relative
    assert reported(relative) == ["docs/design.md:1: markdown"], relative
    assert statuses == [1, 1]
