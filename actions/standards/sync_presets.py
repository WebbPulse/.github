"""Keep the shipped presets equal to what webbpulse-python published.

Without arguments it compares every version in `presets/versions.json` with that version's
tag and fails on a difference, a missing tag, or a source that cannot be read. Published
versions that are not shipped yet only warn, because a repository that pins one fails its
own check with a message naming this script. `--require-all`, which only
`preset-monitor.yml` passes, fails on those too, and on a newest release that publishes
no preset. `--write` rebuilds the presets from the tags.

Tags are read over git, which verifies what it receives, not from the raw file host.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from preset_files import (
    PRESETS_DIRECTORY,
    VERSIONS_FILE,
    Manifest,
    load_manifest,
    version_key,
)

SOURCE_URL = "https://github.com/WebbPulse/webbpulse-python.git"
SOURCE_DIRECTORY = "src/webbpulse/presets"
PRESET_NAMES = ("ruff.toml", "pyrightconfig.json")
RELEASE_TAG = re.compile(r"v([0-9]+\.[0-9]+\.[0-9]+)")
FETCH_ATTEMPTS = 3
FETCH_BACKOFF_SECONDS = 5.0
GIT_TIMEOUT_SECONDS = 120
SYNC_COMMAND = "python3 actions/standards/sync_presets.py --write"

Published = dict[str, dict[str, str]]


def git(repository: Path, *arguments: str) -> bytes:
    """Run git in a repository.

    Args:
        repository: The repository.
        *arguments: The git arguments.

    Returns:
        Standard output.

    """
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        timeout=GIT_TIMEOUT_SECONDS,
    ).stdout


def fetch_tags(
    source: str, repository: Path, sleep: Callable[[float], None] = time.sleep
) -> None:
    """Fetch every release tag without history or file contents.

    Args:
        source: The URL or path of webbpulse-python.
        repository: An empty directory to fetch into.
        sleep: Waits between attempts.

    Raises:
        subprocess.SubprocessError: When every attempt fails.

    """
    git(repository, "init", "--quiet", "--bare")
    git(repository, "remote", "add", "origin", source)
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            git(
                repository,
                "fetch",
                "--quiet",
                "--depth=1",
                "--filter=blob:none",
                "--no-tags",
                "origin",
                "refs/tags/v*:refs/tags/v*",
            )
        except subprocess.SubprocessError:
            if attempt == FETCH_ATTEMPTS:
                raise
            sleep(FETCH_BACKOFF_SECONDS * attempt)
        else:
            return


def release_versions(repository: Path) -> list[str]:
    """List the versions that have a release tag, ignoring any other tag.

    Args:
        repository: The fetched webbpulse-python tags.

    Returns:
        The versions, oldest first.

    """
    tags = git(repository, "tag", "--list").decode().split()
    return sorted(
        (match.group(1) for tag in tags if (match := RELEASE_TAG.fullmatch(tag))),
        key=version_key,
    )


def published_presets(repository: Path, versions: Sequence[str]) -> Published:
    """List the git blob of each preset in every release tag.

    Args:
        repository: The fetched webbpulse-python tags.
        versions: The released versions, oldest first.

    Returns:
        The blob ids, by preset file name and then by version, oldest version first.

    """
    published: Published = {name: {} for name in PRESET_NAMES}
    for version in versions:
        listing = git(
            repository, "ls-tree", f"refs/tags/v{version}", f"{SOURCE_DIRECTORY}/"
        ).decode()
        for line in listing.splitlines():
            details, path = line.split("\t", 1)
            name = path.rsplit("/", 1)[-1]
            if name in published:
                published[name][version] = details.split()[2]
    return published


def differences(directory: Path, repository: Path, published: Published) -> list[str]:
    """Compare the shipped copies with the published presets.

    Args:
        directory: The shipped presets.
        repository: Any git repository, used to hash the copies.
        published: The published blob ids.

    Returns:
        One message per shipped version that differs from its tag or has none, and per
        preset that ships no version.

    """
    problems: list[str] = []
    manifest = load_manifest(directory)
    for name in PRESET_NAMES:
        copies = manifest.get(name, {})
        if not any(copies.values()):
            problems.append(f"no version of {name} is shipped")
        for copy, versions in copies.items():
            path = directory / copy
            blob = (
                git(repository, "hash-object", "--no-filters", str(path))
                .decode()
                .strip()
            )
            problems.extend(
                f"{copy} is not the {name} webbpulse-python v{version} published"
                for version in versions
                if published[name].get(version) != blob
            )
    return problems


def unshipped(directory: Path, published: Published) -> list[str]:
    """List published versions that the shipped presets do not cover.

    Args:
        directory: The shipped presets.
        published: The published blob ids.

    Returns:
        The versions, oldest first.

    """
    manifest = load_manifest(directory)
    missing = {
        version
        for name in PRESET_NAMES
        for version in published[name]
        if not any(version in versions for versions in manifest.get(name, {}).values())
    }
    return sorted(missing, key=version_key)


def unwatchable(published: Published, versions: Sequence[str]) -> list[str]:
    """Report when the newest release has no preset to compare.

    Args:
        published: The published blob ids.
        versions: The released versions, oldest first.

    Returns:
        A message when no release was found, else one per preset the newest lacks.

    """
    if not versions:
        return ["no webbpulse-python release tag was found"]
    return [
        f"webbpulse-python v{versions[-1]} publishes no {name} in {SOURCE_DIRECTORY}"
        for name in PRESET_NAMES
        if versions[-1] not in published[name]
    ]


def write_presets(directory: Path, repository: Path, published: Published) -> None:
    """Rebuild the shipped presets from the tags.

    Args:
        directory: The shipped presets.
        repository: The fetched webbpulse-python tags.
        published: The published blob ids.

    """
    for path in directory.iterdir():
        path.unlink()
    manifest: Manifest = {}
    for name in PRESET_NAMES:
        stem, suffix = name.rsplit(".", 1)
        copies: dict[str, str] = {}
        manifest[name] = {}
        for version, blob in published[name].items():
            if blob not in copies:
                copies[blob] = f"{stem}-{version}.{suffix}"
                (directory / copies[blob]).write_bytes(
                    git(repository, "cat-file", "blob", blob)
                )
            manifest[name].setdefault(copies[blob], []).append(version)
    (directory / VERSIONS_FILE).write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    source: str = SOURCE_URL,
    directory: Path = PRESETS_DIRECTORY,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Check or rebuild the shipped presets.

    Args:
        argv: Command line arguments; defaults to `sys.argv[1:]`.
        source: The URL or path of webbpulse-python.
        directory: The shipped presets.
        sleep: Waits between fetch attempts.

    Returns:
        1 when a shipped preset is wrong or webbpulse-python cannot be read, or, with
        `--require-all`, when a published version is not shipped, else 0.

    """
    parser = argparse.ArgumentParser(description="Check the shipped Python presets.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--write", action="store_true", help="Rebuild the presets from the tags."
    )
    modes.add_argument(
        "--require-all",
        action="store_true",
        help="Also fail when a published version is not shipped.",
    )
    arguments = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as temporary:
        repository = Path(temporary)
        try:
            fetch_tags(source, repository, sleep)
            versions = release_versions(repository)
            published = published_presets(repository, versions)
            if arguments.write:
                write_presets(directory, repository, published)
            problems = differences(directory, repository, published)
            if arguments.require_all:
                problems.extend(unwatchable(published, versions))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            detail = getattr(error, "stderr", None) or b""
            print(f"::error::Could not compare the presets: {error} {detail.decode()}")
            return 1
    for problem in problems:
        print(f"::error::{problem}")
    missing = unshipped(directory, published)
    if missing:
        print(
            f"::{'error' if arguments.require_all else 'warning'}::"
            f"Presets not shipped yet for {', '.join(missing)}. "
            f"Run this in WebbPulse/.github and open a pull request: {SYNC_COMMAND}"
        )
    if not problems:
        print("The shipped presets match webbpulse-python's tags.")
    return 1 if problems or (arguments.require_all and missing) else 0


if __name__ == "__main__":
    sys.exit(main())
