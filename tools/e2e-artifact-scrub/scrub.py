"""Replace known secret values in the e2e suite's output before e2e.yml uploads it.

`::add-mask::` covers the job log only, so a secret a failing test wrote to the junit report
or a Playwright trace would be published with the artifact. The values arrive on stdin, one
per line, so they appear in no argument list, environment or file. Archives are opened, so a
value compressed inside `trace.zip` is found too.

After the replacement every file is read again from disk. The run fails when that scan still
finds a value, when a file cannot be processed, or when no value arrives, and e2e.yml
uploads nothing unless it passes. Only counts and file paths are printed.
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import sys
import urllib.parse
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final
from xml.sax.saxutils import escape

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

REPLACEMENT: Final[bytes] = b"***"
ZIP_MAGIC: Final[tuple[bytes, ...]] = (b"PK\x03\x04", b"PK\x05\x06")
GZIP_MAGIC: Final[bytes] = b"\x1f\x8b\x08"


class ScrubError(Exception):
    """The output cannot be shown to be free of the values, so it must not be uploaded."""


@dataclass(frozen=True)
class Result:
    """What one run replaced.

    Attributes:
        files: How many files were read.
        changed: How many of them held a value.
        replaced: How many occurrences were replaced.
    """

    files: int
    changed: int
    replaced: int


def needles(values: Iterable[str]) -> tuple[bytes, ...]:
    """Every spelling of the values to look for, longest first.

    Args:
        values: The secret values. Blank ones are ignored.

    Returns:
        Each value as is and as XML, JSON and URLs escape it.

    Raises:
        ScrubError: No value is left to look for.
    """
    spellings: set[str] = set()
    for value in values:
        if value.strip():
            quoted = escape(value, {'"': "&quot;"})
            spellings |= {value, escape(value), quoted, json.dumps(value)[1:-1], urllib.parse.quote(value, safe="")}
    if not spellings:
        msg = "no value arrived on stdin"
        raise ScrubError(msg)
    return tuple(sorted((spelling.encode() for spelling in spellings), key=len, reverse=True))


def is_zip(name: str, data: bytes) -> bool:
    """Whether to open the data as a zip, by its first bytes or its name."""
    return data.startswith(ZIP_MAGIC) or name.lower().endswith(".zip")


def scrub_bytes(name: str, data: bytes, secrets: Sequence[bytes]) -> tuple[bytes, int]:
    """Replace every value in one file's content, opening archives.

    Args:
        name: The file's name, which marks a zip whose first bytes are damaged.
        data: The content.
        secrets: What to replace.

    Returns:
        The new content and how many occurrences were replaced. Content that held none comes
        back unchanged.
    """
    if is_zip(name, data):
        return scrub_zip(data, secrets)
    if data.startswith(GZIP_MAGIC):
        inner, count = scrub_bytes("", gzip.decompress(data), secrets)
        return (gzip.compress(inner, mtime=0), count) if count else (data, 0)
    count = 0
    for secret in secrets:
        count += data.count(secret)
        data = data.replace(secret, REPLACEMENT)
    return data, count


def scrub_zip(data: bytes, secrets: Sequence[bytes]) -> tuple[bytes, int]:
    """Replace every value in a zip's entries, keeping their names, order and compression.

    Args:
        data: The zip.
        secrets: What to replace.

    Returns:
        The new zip and how many occurrences were replaced.
    """
    total = 0
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(output, "w") as target:
        for entry in source.infolist():
            content, count = scrub_bytes(entry.filename, source.read(entry), secrets)
            total += count
            target.writestr(entry, content, compress_type=entry.compress_type)
    return (output.getvalue(), total) if total else (data, 0)


def holds_secret(name: str, data: bytes, secrets: Sequence[bytes]) -> bool:
    """Whether a file's name or content, archives included, still holds a value."""
    if any(secret in name.encode(errors="surrogateescape") or secret in data for secret in secrets):
        return True
    if is_zip(name, data):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return any(holds_secret(entry.filename, archive.read(entry), secrets) for entry in archive.infolist())
    return data.startswith(GZIP_MAGIC) and holds_secret("", gzip.decompress(data), secrets)


def files_under(roots: Iterable[Path]) -> list[Path]:
    """Every file the upload could read from the roots.

    Args:
        roots: Files or directories. A missing one has nothing to upload.

    Returns:
        The files, sorted.

    Raises:
        ScrubError: There is a symlink, which the upload follows to content outside the roots.
    """
    found: list[Path] = []
    for root in roots:
        paths = [root, *root.rglob("*")]
        if any(path.is_symlink() for path in paths):
            msg = "the output holds a symlink"
            raise ScrubError(msg)
        found.extend(path for path in paths if path.is_file())
    return sorted(found)


def redacted(text: str, secrets: Sequence[bytes]) -> str:
    """The text with every value replaced, for a message."""
    return scrub_bytes("", text.encode(errors="replace"), secrets)[0].decode(errors="replace")


def scrub(roots: Sequence[Path], secrets: Sequence[bytes]) -> Result:
    """Scrub every file under the roots in place, then check each one again from disk.

    Args:
        roots: The files and directories about to be uploaded.
        secrets: What to replace.

    Returns:
        What was replaced.

    Raises:
        ScrubError: A file could not be processed, or a value is still there afterwards.
    """
    files = files_under(roots)
    changed = replaced = remaining = 0
    for path in files:
        try:
            content, count = scrub_bytes(path.name, path.read_bytes(), secrets)
            if count:
                path.write_bytes(content)
                changed += 1
                replaced += count
        except Exception as error:
            msg = f"could not process {redacted(str(path), secrets)} ({type(error).__name__})"
            raise ScrubError(msg) from None
    for path in files_under(roots):
        try:
            remaining += holds_secret(str(path), path.read_bytes(), secrets)
        except Exception as error:
            msg = f"could not check {redacted(str(path), secrets)} again ({type(error).__name__})"
            raise ScrubError(msg) from None
    if remaining:
        msg = f"{remaining} file(s) still hold a value after the scrub"
        raise ScrubError(msg)
    return Result(files=len(files), changed=changed, replaced=replaced)


def main(argv: Sequence[str] | None = None) -> int:
    """Scrub the paths on the command line of the values on stdin.

    Args:
        argv: The arguments, or None for the process's own.

    Returns:
        0 when every path is safe to upload, 1 otherwise.
    """
    parser = argparse.ArgumentParser(description="Replace secret values, read from stdin, in files before upload.")
    parser.add_argument("paths", nargs="+", type=Path, help="Files and directories about to be uploaded")
    options = parser.parse_args(argv)
    try:
        result = scrub(options.paths, needles(sys.stdin.read().splitlines()))
    except ScrubError as error:
        print(f"::error::Artifact scrub failed, so no artifact is uploaded: {error}.")
        return 1
    print(f"Artifact scrub: {result.replaced} occurrence(s) replaced in {result.changed} of {result.files} file(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
