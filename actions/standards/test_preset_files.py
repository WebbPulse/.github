"""The Standards check reads its presets from its own checkout and never fails open."""

from __future__ import annotations

import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import preset_files
import standards
import sync_presets

VERSION = "0.139.0"
RUFF = "ruff.toml"
PYRIGHT = "pyrightconfig.json"


def run_git(repository: Path, *arguments: str) -> None:
    """Run git in a test repository.

    Args:
        repository: The repository.
        *arguments: The git arguments.

    """
    subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "-c",
            "user.name=CI",
            "-c",
            "user.email=ci@webbpulse.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *arguments,
        ],
        check=True,
        capture_output=True,
    )


def consumer(
    root: Path, *, version: str = VERSION, ruff_suffix: str = "", vendored: bool = True
) -> Path:
    """Build a repository that vendors the presets.

    Args:
        root: Where to build it.
        version: The `[presets] python` version it pins.
        ruff_suffix: Text added to its vendored ruff preset.
        vendored: Whether it tracks the vendored copies.

    Returns:
        The repository.

    """
    shipped = preset_files.PRESETS_DIRECTORY
    files = {
        ".github/standards.toml": f'[presets]\npython = "{version}"\n',
        RUFF: 'extend = ".webbpulse/ruff.toml"\n',
    }
    if vendored:
        ruff = (shipped / "ruff-0.139.0.toml").read_text(encoding="utf-8")
        pyright = (shipped / "pyrightconfig-0.139.0.json").read_text(encoding="utf-8")
        files[f".webbpulse/{RUFF}"] = ruff + ruff_suffix
        files[f".webbpulse/{PYRIGHT}"] = pyright
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    run_git(root, "init", "--quiet")
    run_git(root, "add", "--all")
    run_git(root, "commit", "--quiet", "--message", "Start")
    return root


def check(root: Path) -> int:
    """Run the Standards check.

    Args:
        root: The repository.

    Returns:
        The exit status.

    """
    return standards.main(["--repo-root", str(root), "--today", "2027-01-01"])


@pytest.fixture(autouse=True)
def no_ci_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the CI run's own pull request and output files out of the tests.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)


@pytest.fixture
def raw_host_down(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make every download answer 503 at once.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        The URLs requested, filled as they are.

    """
    requested: list[str] = []

    def unavailable(url: str, **_: object) -> None:
        """Answer as the raw file host does in an outage.

        Args:
            url: The URL requested.
            **_: Ignored options.

        Raises:
            urllib.error.HTTPError: Always.

        """
        requested.append(url)
        raise urllib.error.HTTPError(
            url, 503, "Backend.max_conn reached", Message(), None
        )

    monkeypatch.setattr(urllib.request, "urlopen", unavailable)
    monkeypatch.setattr("time.sleep", lambda _: None)
    return requested


def test_an_outage_of_the_raw_host_does_not_fail_a_compliant_repository(
    tmp_path: Path, raw_host_down: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """A repository that meets the floor passes with every download failing.

    Args:
        tmp_path: The pytest temporary directory.
        raw_host_down: The URLs requested.
        capsys: The pytest output capture fixture.

    """
    assert check(consumer(tmp_path)) == 0, capsys.readouterr().out
    assert raw_host_down == []


@pytest.mark.usefixtures("raw_host_down")
def test_a_drifted_preset_still_fails_during_an_outage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A vendored copy that differs by one line is a finding.

    Args:
        tmp_path: The pytest temporary directory.
        capsys: The pytest output capture fixture.

    """
    assert check(consumer(tmp_path, ruff_suffix="# drift\n")) == 1
    assert (
        "differs from the webbpulse-python v0.139.0 preset" in capsys.readouterr().out
    )


@pytest.mark.parametrize("vendored", [True, False])
def test_a_version_that_is_not_shipped_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], *, vendored: bool
) -> None:
    """Pinning a version the check has no preset for never passes.

    Args:
        tmp_path: The pytest temporary directory.
        capsys: The pytest output capture fixture.
        vendored: Whether the repository tracks vendored copies.

    """
    assert check(consumer(tmp_path, version="9.9.9", vendored=vendored)) == 1
    printed = capsys.readouterr().out
    assert "ships no ruff.toml preset for webbpulse-python 9.9.9" in printed
    assert "sync_presets.py --write" in printed


@pytest.mark.parametrize("damage", ["manifest", "copy", "invalid"])
def test_missing_or_damaged_shipped_files_are_unavailable(
    tmp_path: Path, damage: str
) -> None:
    """A checkout without its preset files raises instead of returning something.

    Args:
        tmp_path: The pytest temporary directory.
        damage: What is wrong with the files.

    """
    directory = tmp_path / "presets"
    shutil.copytree(preset_files.PRESETS_DIRECTORY, directory)
    if damage == "manifest":
        (directory / preset_files.VERSIONS_FILE).unlink()
    elif damage == "copy":
        (directory / "ruff-0.139.0.toml").unlink()
    else:
        (directory / preset_files.VERSIONS_FILE).write_text("{", encoding="utf-8")
    with pytest.raises(preset_files.PresetUnavailableError, match="could not read"):
        preset_files.read_preset(VERSION, RUFF, directory)


def release(source: Path, version: str, ruff: str) -> None:
    """Publish a version of the presets in a stand-in for webbpulse-python.

    Args:
        source: The stand-in repository.
        version: The version to tag.
        ruff: Its ruff preset.

    """
    presets = source / sync_presets.SOURCE_DIRECTORY
    presets.mkdir(parents=True, exist_ok=True)
    (presets / RUFF).write_text(ruff, encoding="utf-8")
    (presets / PYRIGHT).write_text("{}\n", encoding="utf-8")
    run_git(source, "add", "--all")
    run_git(source, "commit", "--quiet", "--allow-empty", "--message", version)
    run_git(source, "tag", f"v{version}")


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """Build a stand-in for webbpulse-python with three releases, two alike.

    Args:
        tmp_path: The pytest temporary directory.

    Returns:
        The repository.

    """
    root = tmp_path / "source"
    root.mkdir()
    run_git(root, "init", "--quiet")
    run_git(root, "config", "uploadpack.allowFilter", "true")
    run_git(root, "config", "uploadpack.allowAnySHA1InWant", "true")
    release(root, "0.9.0", "a = 1\n")
    release(root, "0.10.0", "a = 1\n")
    release(root, "0.11.0", "a = 2\n")
    return root


@pytest.fixture
def shipped(tmp_path: Path, source: Path) -> Path:
    """Ship the stand-in's presets.

    Args:
        tmp_path: The pytest temporary directory.
        source: The stand-in repository.

    Returns:
        The directory written by `--write`.

    """
    directory = tmp_path / "shipped"
    directory.mkdir()
    assert sync(["--write"], source, directory) == 0
    return directory


def sync(arguments: list[str], source: Path, directory: Path) -> int:
    """Run the sync script against a stand-in.

    Args:
        arguments: The command line.
        source: The stand-in repository.
        directory: The shipped presets.

    Returns:
        The exit status.

    """
    return sync_presets.main(
        arguments, source=source.as_uri(), directory=directory, sleep=lambda _: None
    )


def test_write_ships_one_copy_for_each_distinct_preset(
    source: Path, shipped: Path
) -> None:
    """Versions that published the same bytes share a copy, and the result checks clean.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.

    """
    assert preset_files.load_manifest(shipped)[RUFF] == {
        "ruff-0.9.0.toml": ["0.9.0", "0.10.0"],
        "ruff-0.11.0.toml": ["0.11.0"],
    }
    assert preset_files.read_preset("0.10.0", RUFF, shipped) == b"a = 1\n"
    assert sync([], source, shipped) == 0


def test_a_shipped_copy_that_differs_from_its_tag_fails(
    source: Path, shipped: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Editing a copy by hand, for example to weaken it, fails this repository's CI.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.
        capsys: The pytest output capture fixture.

    """
    (shipped / "ruff-0.11.0.toml").write_text("a = 3\n", encoding="utf-8")
    assert sync([], source, shipped) == 1
    assert (
        "::error::ruff-0.11.0.toml is not the ruff.toml webbpulse-python v0.11.0"
        in capsys.readouterr().out
    )


def test_a_shipped_version_without_a_tag_fails(source: Path, shipped: Path) -> None:
    """A version listed here that webbpulse-python never published fails.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.

    """
    run_git(source, "tag", "--delete", "v0.11.0")
    assert sync([], source, shipped) == 1


def test_a_newer_release_only_warns(
    source: Path, shipped: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A release that is not shipped yet does not fail unrelated pull requests.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.
        capsys: The pytest output capture fixture.

    """
    release(source, "0.12.0", "a = 4\n")
    assert sync([], source, shipped) == 0
    assert "::warning::Presets not shipped yet for 0.12.0" in capsys.readouterr().out


def test_an_unreadable_source_fails(
    tmp_path: Path, shipped: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The comparison never passes because it could not fetch.

    Args:
        tmp_path: The pytest temporary directory.
        shipped: The shipped presets.
        capsys: The pytest output capture fixture.

    """
    assert sync([], tmp_path / "absent", shipped) == 1
    assert "::error::Could not compare the presets" in capsys.readouterr().out


def test_require_all_passes_when_every_release_is_shipped(
    source: Path, shipped: Path
) -> None:
    """The scheduled run is green when nothing is missing.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.

    """
    assert sync(["--require-all"], source, shipped) == 0


def test_require_all_fails_on_a_newer_release_and_prints_the_command(
    source: Path, shipped: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The scheduled run goes red when a release was not shipped, even an identical one.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.
        capsys: The pytest output capture fixture.

    """
    release(source, "0.12.0", "a = 2\n")
    assert sync(["--require-all"], source, shipped) == 1
    printed = capsys.readouterr().out
    assert "::error::Presets not shipped yet for 0.12.0." in printed
    assert "python3 actions/standards/sync_presets.py --write" in printed


def test_require_all_fails_when_a_shipped_tag_moved(
    source: Path, shipped: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The scheduled run still compares versions that are already shipped.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.
        capsys: The pytest output capture fixture.

    """
    run_git(source, "tag", "--delete", "v0.10.0")
    release(source, "0.10.0", "a = 9\n")
    assert sync(["--require-all"], source, shipped) == 1
    assert "webbpulse-python v0.10.0 published" in capsys.readouterr().out


def test_require_all_fails_when_the_source_is_unreadable(
    tmp_path: Path, shipped: Path
) -> None:
    """The scheduled run never passes because it could not fetch.

    Args:
        tmp_path: The pytest temporary directory.
        shipped: The shipped presets.

    """
    assert sync(["--require-all"], tmp_path / "absent", shipped) == 1


def test_require_all_fails_when_no_release_tag_is_found(
    source: Path, shipped: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty list of releases is a failure, not nothing to do.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.
        capsys: The pytest output capture fixture.

    """
    run_git(source, "tag", "vnext")
    for version in ("0.9.0", "0.10.0", "0.11.0"):
        run_git(source, "tag", "--delete", f"v{version}")
    assert sync(["--require-all"], source, shipped) == 1
    assert "no webbpulse-python release tag was found" in capsys.readouterr().out


def test_require_all_fails_when_the_newest_release_has_no_presets(
    source: Path, shipped: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Moving the presets in webbpulse-python cannot leave the scheduled run green.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.
        capsys: The pytest output capture fixture.

    """
    run_git(source, "rm", "-r", "--quiet", sync_presets.SOURCE_DIRECTORY)
    run_git(source, "commit", "--quiet", "--message", "Move the presets")
    run_git(source, "tag", "v0.12.0")
    assert sync(["--require-all"], source, shipped) == 1
    assert "v0.12.0 publishes no ruff.toml" in capsys.readouterr().out


@pytest.mark.parametrize(
    "tag", ["v0.12.0-rc1", "v0.12", "vnext", "v0.12.0;id", "v0.12.\u0663"]
)
def test_a_tag_that_is_not_a_release_is_ignored(
    source: Path, shipped: Path, capsys: pytest.CaptureFixture[str], tag: str
) -> None:
    """Only strict vX.Y.Z tags count, and no other tag name is printed.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.
        capsys: The pytest output capture fixture.
        tag: The tag name.

    """
    run_git(source, "tag", tag)
    assert sync(["--require-all"], source, shipped) == 0
    assert tag not in capsys.readouterr().out


def test_write_and_require_all_cannot_be_combined(source: Path, shipped: Path) -> None:
    """The scheduled mode can never rewrite the presets.

    Args:
        source: The stand-in repository.
        shipped: The shipped presets.

    """
    with pytest.raises(SystemExit):
        sync(["--require-all", "--write"], source, shipped)
