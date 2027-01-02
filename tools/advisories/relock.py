"""Move one package in a lockfile to one version, with every other rule still in force.

Only a fix younger than 7 days gets an exemption from the window, for that package alone and
for that run alone. pnpm also checks ages when it installs, so there the exact version stays
listed in `pnpm-workspace.yaml`. Nothing is installed and no package code runs: scripts and
source builds are off, and git dependencies, which npm and pnpm prepare by running them, are
refused.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import TYPE_CHECKING, Protocol, cast

from lockfiles import Package
from registry import read_npm_manifest

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

WINDOW_DAYS = 7
MINUTES_PER_DAY = 1440
TIMEOUT_SECONDS = 600
ERROR_LINES = 12
GIT_SOURCE = re.compile(r"\bgit\+|\btype: git\b|//codeload\.github\.com/")
PNPM_HOOKS = (".pnpmfile.cjs", ".pnpmfile.mjs")
NPM_FIELDS = (
    "dependencies",
    "optionalDependencies",
    "peerDependencies",
    "peerDependenciesMeta",
    "engines",
    "os",
    "cpu",
    "bin",
)


class RelockError(RuntimeError):
    """A relock the package manager refused or that cannot be done safely."""


class Runner(Protocol):
    """Runs one package manager command."""

    def __call__(self, command: Sequence[str], directory: Path) -> None:
        """Run the command.

        Args:
            command: The command and its arguments.
            directory: Where to run it.

        Raises:
            RelockError: It failed.
        """
        ...


def run_command(command: Sequence[str], directory: Path) -> None:
    """Run one package manager command.

    Args:
        command: The command and its arguments.
        directory: Where to run it.

    Raises:
        RelockError: It failed or took too long.
    """
    try:
        result = subprocess.run(  # noqa: S603
            command,
            cwd=directory,
            capture_output=True,
            text=True,
            check=False,
            timeout=TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        message = f"{command[0]} did not run: {error}"
        raise RelockError(message) from error
    if result.returncode:
        output = (result.stderr.strip() or result.stdout.strip()).splitlines()
        detail = "\n".join(output[-ERROR_LINES:])
        message = f"{command[0]} refused the relock:\n{detail}"
        raise RelockError(message)


def relock(  # noqa: PLR0913
    lockfile: Path,
    package: Package,
    fixed: str,
    *,
    exempt: bool,
    run: Runner = run_command,
    manifest: Callable[[Package], dict[str, object]] = read_npm_manifest,
) -> None:
    """Move one locked package to a fixed version, in place.

    Args:
        lockfile: The lockfile.
        package: The locked version to replace.
        fixed: The version to lock.
        exempt: Whether the fixed version is still inside the 7-day window.
        run: Runs the package manager; tests replace it.
        manifest: Reads an npm manifest; tests replace it.

    Raises:
        RelockError: The package manager refused or the lockfile cannot be changed safely.
    """
    directory = lockfile.parent
    if lockfile.name == "uv.lock":
        _relock_uv(lockfile, package, fixed, run, exempt=exempt)
        return
    if GIT_SOURCE.search(lockfile.read_text()):
        message = f"{lockfile.name} holds a git dependency, which cannot resolve without running it"
        raise RelockError(message)
    _move_exact_pins(directory / "package.json", package, fixed)
    if lockfile.name == "package-lock.json":
        _rewrite_npm_entries(lockfile, package, fixed, manifest)
        run(
            [
                "npm",
                "install",
                "--package-lock-only",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                "--allow-git=none",
                f"--min-release-age={WINDOW_DAYS}",
            ],
            directory,
        )
        return
    _relock_pnpm(directory, package, fixed, run, exempt=exempt)


def _relock_uv(lockfile: Path, package: Package, fixed: str, run: Runner, *, exempt: bool) -> None:
    """Relock one package with uv, then drop the options uv recorded for this run.

    Args:
        lockfile: The uv.lock.
        package: The locked version to replace.
        fixed: The version to lock.
        run: Runs uv.
        exempt: Whether to exempt the package from the window.

    Raises:
        RelockError: uv refused, or the lockfile is not valid without the exemption.
    """
    options = _uv_options(lockfile.read_text())
    exemption = ["--exclude-newer-package", f"{package.name}=false"] if exempt else []
    run(
        [
            "uv",
            "lock",
            "--no-build",
            "--upgrade-package",
            f"{package.name}=={fixed}",
            "--exclude-newer",
            f"{WINDOW_DAYS} days",
            *exemption,
        ],
        lockfile.parent,
    )
    text = lockfile.read_text()
    lockfile.write_text(text.replace(_uv_options(text), options, 1))
    run(["uv", "lock", "--check", "--no-build"], lockfile.parent)


def _uv_options(text: str) -> str:
    """Cut out everything uv.lock holds before its packages, which includes its options.

    Args:
        text: The lockfile.

    Returns:
        The head of the file.

    Raises:
        RelockError: The lockfile holds no package.
    """
    head, marker, _ = text.partition("[[package]]")
    if not marker:
        message = "uv.lock holds no package"
        raise RelockError(message)
    return head


def _move_exact_pins(path: Path, package: Package, fixed: str) -> None:
    """Move an exact pin of the old version in package.json, such as an override.

    Args:
        path: The package.json.
        package: The locked version to replace.
        fixed: The version to pin.
    """
    pin = re.compile(rf'("{re.escape(package.name)}"\s*:\s*"){re.escape(package.version)}"')
    path.write_text(pin.sub(rf'\g<1>{fixed}"', path.read_text()))


def _rewrite_npm_entries(
    lockfile: Path,
    package: Package,
    fixed: str,
    manifest: Callable[[Package], dict[str, object]],
) -> None:
    """Write the fixed version into every entry that holds the old one.

    npm has no working way to exempt one version from the window, but it keeps an entry that
    is already locked, and still applies the window to anything that entry then needs.

    Args:
        lockfile: The package-lock.json.
        package: The locked version to replace.
        fixed: The version to lock.
        manifest: Reads the fixed version's manifest.

    Raises:
        RelockError: The package is bundled inside another one.
    """
    document = json.loads(lockfile.read_text())
    published = manifest(Package("npm", package.name, fixed))
    dist = cast("dict[str, str]", published["dist"])
    entries = cast("dict[str, dict[str, object]]", document["packages"])
    for folder, entry in entries.items():
        name = entry.get("name", folder.rpartition("node_modules/")[2])
        if not folder or (name, entry.get("version")) != (package.name, package.version):
            continue
        if entry.get("inBundle"):
            message = f"{folder} is bundled inside another package, which has to be updated"
            raise RelockError(message)
        entry.update(version=fixed, resolved=dist["tarball"], integrity=dist["integrity"])
        for key in NPM_FIELDS:
            entry.pop(key, None)
            if published.get(key):
                entry[key] = published[key]
    lockfile.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n")


def _relock_pnpm(
    directory: Path, package: Package, fixed: str, run: Runner, *, exempt: bool
) -> None:
    """Relock one package with the pnpm version the project pins.

    An override makes pnpm take the version, and a second run without it proves the lockfile
    stands on its own.

    Args:
        directory: The project directory.
        package: The locked version to replace.
        fixed: The version to lock.
        run: Runs pnpm.
        exempt: Whether to exempt the exact version from the window.

    Raises:
        RelockError: pnpm refused, would run hooks, or is not pinned by the project.
    """
    pinned = re.match(
        r"pnpm@\d[\w.-]*",
        json.loads((directory / "package.json").read_text()).get("packageManager", ""),
    )
    if pinned is None:
        message = "package.json does not pin pnpm in packageManager"
        raise RelockError(message)
    command = [
        "npx",
        "--yes",
        "--ignore-scripts",
        pinned[0],
        "install",
        "--lockfile-only",
        "--ignore-scripts",
        "--config.block-exotic-subdeps=true",
        f"--config.minimum-release-age={WINDOW_DAYS * MINUTES_PER_DAY}",
    ]
    workspace = directory / "pnpm-workspace.yaml"
    before = workspace.read_text() if workspace.exists() else ""
    if "configDependencies:" in before or any((directory / name).exists() for name in PNPM_HOOKS):
        message = "pnpm would run this project's hooks while it resolves"
        raise RelockError(message)
    kept = before
    if exempt:
        kept = _add_yaml_line(before, "minimumReleaseAgeExclude", f"  - '{package.name}@{fixed}'")
    override = f"  '{package.name}@{package.version}': {fixed}"
    workspace.write_text(_add_yaml_line(kept, "overrides", override))
    run(command, directory)
    workspace.write_text(kept)
    run(command, directory)
    if not kept:
        workspace.unlink()


def _add_yaml_line(text: str, key: str, line: str) -> str:
    """Add one line as the first child of a top-level key, adding the key when missing.

    Args:
        text: The YAML.
        key: The key.
        line: The child, indented.

    Returns:
        The new YAML.

    Raises:
        RelockError: The key holds its value on its own line.
    """
    found = re.search(rf"^{key}:(.*)$", text, re.MULTILINE)
    if found is None:
        separator = "" if not text or text.endswith("\n") else "\n"
        return f"{text}{separator}{key}:\n{line}\n"
    if found[1].strip():
        message = f"{key} in pnpm-workspace.yaml is not a block"
        raise RelockError(message)
    return f"{text[: found.end()]}\n{line}{text[found.end() :]}"
