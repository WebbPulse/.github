"""The webbpulse-python presets this action ships, read from its own checkout.

`presets/versions.json` maps each preset file name to the shipped copies, and each copy
to the webbpulse-python versions that published exactly those bytes. Nothing is
downloaded, so the check depends only on the commit it was checked out at.
`sync_presets.py` adds versions and proves in this repository's CI that each copy is what
its tags published.
"""

from __future__ import annotations

import json
from pathlib import Path

PRESETS_DIRECTORY = Path(__file__).resolve().parent / "presets"
VERSIONS_FILE = "versions.json"

Manifest = dict[str, dict[str, list[str]]]


class PresetUnavailableError(Exception):
    """A preset that this action does not ship."""


def version_key(version: str) -> tuple[int, ...]:
    """Order versions by number rather than by text.

    Args:
        version: A version such as 0.139.0.

    Returns:
        Its numeric parts.

    """
    return tuple(int(part) for part in version.split("."))


def load_manifest(directory: Path) -> Manifest:
    """Read which versions each shipped copy covers.

    Args:
        directory: The directory holding the copies and `versions.json`.

    Returns:
        The versions, by preset file name and then by shipped copy.

    """
    manifest: Manifest = json.loads(
        (directory / VERSIONS_FILE).read_text(encoding="utf-8")
    )
    return manifest


def read_preset(version: str, name: str, directory: Path = PRESETS_DIRECTORY) -> bytes:
    """Read the preset a webbpulse-python version published.

    Args:
        version: The webbpulse-python version.
        name: The preset file name, such as `ruff.toml`.
        directory: The directory holding the copies and `versions.json`.

    Returns:
        The preset's bytes.

    Raises:
        PresetUnavailableError: When the version is not shipped or the shipped files
            cannot be read.

    """
    try:
        copies = load_manifest(directory).get(name, {})
        for copy, versions in copies.items():
            if version in versions:
                return (directory / copy).read_bytes()
    except (OSError, ValueError) as error:
        message = f"could not read the shipped {name} preset: {error}"
        raise PresetUnavailableError(message) from error
    shipped = [item for versions in copies.values() for item in versions]
    newest = max(shipped, key=version_key, default="none")
    message = (
        f"this check ships no {name} preset for webbpulse-python {version}; the newest "
        f"it ships is {newest}. Pin a shipped version, or add this one to "
        "WebbPulse/.github with actions/standards/sync_presets.py --write"
    )
    raise PresetUnavailableError(message)
