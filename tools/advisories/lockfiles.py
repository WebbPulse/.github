"""Read the public packages a lockfile pins, without installing or resolving anything.

Covers the three formats the estate uses: uv.lock, package-lock.json and pnpm-lock.yaml.
Packages from our own CodeArtifact registry, git, a path or a workspace are left out,
because a public advisory for the same name would describe a different package.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal, NotRequired, TypedDict, cast

Ecosystem = Literal["npm", "PyPI"]

LOCKFILE_NAMES = ("uv.lock", "package-lock.json", "pnpm-lock.yaml")
PYPI_INDEX = "https://pypi.org/simple"
NPM_REGISTRY = "https://registry.npmjs.org/"
OWN_SCOPE = "@webbpulse/"
PNPM_SECTION = re.compile(r"^(\w+):")
PNPM_PACKAGE = re.compile(r"^  '?(?P<name>(?:@[^/@\s]+/)?[^@\s'/:]+)@(?P<version>\d[^\s'():]*)'?:")


class LockfileError(ValueError):
    """A lockfile this tool cannot read, which must never pass as an empty one."""


class UvSource(TypedDict, total=False):
    """Where uv took a package from.

    Attributes:
        registry: The index URL; absent for git, path and workspace packages.
    """

    registry: str


class UvPackage(TypedDict):
    """One [[package]] table of uv.lock.

    Attributes:
        name: The normalized package name.
        version: The locked version.
        source: Where it came from.
    """

    name: str
    version: str
    source: NotRequired[UvSource]


class NpmEntry(TypedDict, total=False):
    """One entry of the packages map of package-lock.json.

    Attributes:
        name: The real name, present when the folder name is an alias.
        version: The locked version.
        resolved: The tarball URL.
        link: True for a workspace link.
    """

    name: str
    version: str
    resolved: str
    link: bool


@dataclass(frozen=True, order=True)
class Package:
    """One locked public package version.

    Attributes:
        ecosystem: The OSV ecosystem name.
        name: The package name.
        version: The locked version.
    """

    ecosystem: Ecosystem
    name: str
    version: str


def is_lockfile(path: str) -> bool:
    """Tell whether a repository path is a lockfile this module reads.

    Args:
        path: The path inside the repository.

    Returns:
        True for a supported lockfile name.
    """
    return PurePosixPath(path).name in LOCKFILE_NAMES


def read_packages(path: str, text: str) -> frozenset[Package]:
    """Read the public packages one lockfile pins.

    Args:
        path: The lockfile's path, whose name picks the format.
        text: The lockfile's content.

    Returns:
        The distinct package versions.

    Raises:
        LockfileError: The format is unknown or the content cannot be read.
    """
    readers = {
        "uv.lock": _read_uv,
        "package-lock.json": _read_npm,
        "pnpm-lock.yaml": _read_pnpm,
    }
    reader = readers.get(PurePosixPath(path).name)
    if reader is None:
        message = f"{path} is not a supported lockfile"
        raise LockfileError(message)
    try:
        return reader(text)
    except (ValueError, AttributeError, KeyError, TypeError) as error:
        message = f"{path} could not be read: {error}"
        raise LockfileError(message) from error


def _read_uv(text: str) -> frozenset[Package]:
    """Read uv.lock.

    Args:
        text: The TOML content.

    Returns:
        The packages that came from PyPI.

    Raises:
        LockfileError: The content has no lockfile version.
    """
    document = tomllib.loads(text)
    if "version" not in document:
        message = "no lockfile version"
        raise LockfileError(message)
    packages = cast("list[UvPackage]", document.get("package", []))
    return frozenset(
        Package("PyPI", package["name"], package["version"])
        for package in packages
        if package.get("source", {}).get("registry", "").rstrip("/") == PYPI_INDEX
    )


def _read_npm(text: str) -> frozenset[Package]:
    """Read package-lock.json, version 2 or 3.

    Args:
        text: The JSON content.

    Returns:
        The packages that came from the public registry.

    Raises:
        LockfileError: The content has no packages map.
    """
    document = json.loads(text)
    if "packages" not in document:
        message = "no packages map; lockfileVersion 2 or 3 is needed"
        raise LockfileError(message)
    entries = cast("dict[str, NpmEntry]", document["packages"])
    found: set[Package] = set()
    for folder, entry in entries.items():
        _, marker, folder_name = folder.rpartition("node_modules/")
        if not marker or entry.get("link") or "version" not in entry:
            continue
        name = entry.get("name", folder_name)
        public = entry.get("resolved", NPM_REGISTRY).startswith(NPM_REGISTRY)
        if public and not name.startswith(OWN_SCOPE):
            found.add(Package("npm", name, entry["version"]))
    return frozenset(found)


def _read_pnpm(text: str) -> frozenset[Package]:
    """Read the packages sections of pnpm-lock.yaml, version 9.

    Args:
        text: The YAML content, which may hold two documents.

    Returns:
        The registry packages outside our own scope.

    Raises:
        LockfileError: The content is not a version 9 lockfile.
    """
    if not re.search(r"^lockfileVersion: '9\.", text, re.MULTILINE):
        message = "lockfileVersion 9 is needed"
        raise LockfileError(message)
    found: set[Package] = set()
    section = ""
    for line in text.splitlines():
        heading = PNPM_SECTION.match(line)
        if heading:
            section = heading[1]
            continue
        entry = PNPM_PACKAGE.match(line) if section == "packages" else None
        if entry and not entry["name"].startswith(OWN_SCOPE):
            found.add(Package("npm", entry["name"], entry["version"]))
    return frozenset(found)
