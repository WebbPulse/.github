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
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast

if TYPE_CHECKING:
    from collections.abc import Iterator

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
    version: NotRequired[str]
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


@dataclass(frozen=True)
class LockedPackages:
    """Everything one lockfile pins.

    Attributes:
        public: The packages from the public registries.
        other: The rest, which public advisories do not describe.
    """

    public: frozenset[Package]
    other: frozenset[Package]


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
    return read_lockfile(path, text).public


def read_lockfile(path: str, text: str) -> LockedPackages:
    """Read every package one lockfile pins.

    Args:
        path: The lockfile's path, whose name picks the format.
        text: The lockfile's content.

    Returns:
        The distinct package versions, public and other.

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
        entries = list(reader(text))
    except (ValueError, AttributeError, KeyError, TypeError) as error:
        message = f"{path} could not be read: {error}"
        raise LockfileError(message) from error
    return LockedPackages(
        public=frozenset(package for package, public in entries if public),
        other=frozenset(package for package, public in entries if not public),
    )


def _read_uv(text: str) -> Iterator[tuple[Package, bool]]:
    """Read uv.lock.

    Args:
        text: The TOML content.

    Yields:
        Each package, and whether it came from PyPI.

    Raises:
        LockfileError: The content has no lockfile version.
    """
    document = tomllib.loads(text)
    if "version" not in document:
        message = "no lockfile version"
        raise LockfileError(message)
    for package in cast("list[UvPackage]", document.get("package", [])):
        index = package.get("source", {}).get("registry", "").rstrip("/")
        version = package.get("version", "")
        yield Package("PyPI", package["name"], version), index == PYPI_INDEX


def _read_npm(text: str) -> Iterator[tuple[Package, bool]]:
    """Read package-lock.json, version 2 or 3.

    Args:
        text: The JSON content.

    Yields:
        Each installed package, and whether it came from the public registry.

    Raises:
        LockfileError: The content has no packages map.
    """
    document = json.loads(text)
    if "packages" not in document:
        message = "no packages map; lockfileVersion 2 or 3 is needed"
        raise LockfileError(message)
    entries = cast("dict[str, NpmEntry]", document["packages"])
    for folder, entry in entries.items():
        _, marker, folder_name = folder.rpartition("node_modules/")
        if not marker or entry.get("link") or "version" not in entry:
            continue
        name = entry.get("name", folder_name)
        public = entry.get("resolved", NPM_REGISTRY).startswith(NPM_REGISTRY)
        yield (
            Package("npm", name, entry["version"]),
            public and not name.startswith(OWN_SCOPE),
        )


def _read_pnpm(text: str) -> Iterator[tuple[Package, bool]]:
    """Read the packages sections of pnpm-lock.yaml, version 9.

    Args:
        text: The YAML content, which may hold two documents.

    Yields:
        Each registry package, and whether it is outside our own scope.

    Raises:
        LockfileError: The content is not a version 9 lockfile.
    """
    if not re.search(r"^lockfileVersion: '9\.", text, re.MULTILINE):
        message = "lockfileVersion 9 is needed"
        raise LockfileError(message)
    section = ""
    for line in text.splitlines():
        heading = PNPM_SECTION.match(line)
        if heading:
            section = heading[1]
            continue
        entry = PNPM_PACKAGE.match(line) if section == "packages" else None
        if entry:
            package = Package("npm", entry["name"], entry["version"])
            yield package, not package.name.startswith(OWN_SCOPE)
