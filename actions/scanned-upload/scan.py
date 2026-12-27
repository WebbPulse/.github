"""Scan test output for credentials and stage a copy that is safe to upload.

Every file the upload would take is read once, scanned, and written to a private staging
directory, and only that directory is uploaded, so the bytes published are the bytes that
were scanned. Archives are opened at any depth, and JSON, HAR and trace files are parsed.

The scan fails closed. One hit, one file it cannot read in full, or any unexpected error
withholds every file. `clean=true` reaches the step's outputs only after everything passed,
so a scan that crashed or was cancelled uploads nothing either.

It prints file paths, rule names and counts. It never prints what matched, its length or a
hash of it, nor the text of an exception, which could quote the content.

The known secret values arrive in environment variables. Only the variables' names are
passed as an input.
"""

from __future__ import annotations

import base64
import binascii
import bz2
import glob
import gzip
import html
import io
import json
import lzma
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import urllib.parse
import zipfile
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parent))

import credential_names as names  # noqa: E402
import credential_rules as rules  # noqa: E402

MAX_DEPTH: Final = 8
MAX_FILE_BYTES: Final = 512 * 1024 * 1024
MAX_TOTAL_BYTES: Final = 2 * 1024 * 1024 * 1024
MIN_ENCODED_LENGTH: Final = 8
MIN_LINE_LENGTH: Final = 16

ZIP_MAGIC: Final = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
GZIP_MAGIC: Final = b"\x1f\x8b\x08"
BZIP2_MAGIC: Final = re.compile(rb"BZh[1-9](?:1AY&SY|\x17rE8P\x90)")
XZ_MAGIC: Final = b"\xfd7zXZ\x00"
TAR_MAGIC: Final = b"ustar"
TAR_MAGIC_OFFSET: Final = 257
UNSUPPORTED_MAGIC: Final = (b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"\x28\xb5\x2f\xfd", b"\x04\x22\x4d\x18", b"%PDF-")
UNSUPPORTED_SUFFIXES: Final = (".7z", ".rar", ".zst", ".lz4", ".br", ".lzma", ".z", ".pdf")
MEDIA_MAGIC: Final = (b"\x89PNG\r\n", b"\xff\xd8\xff", b"GIF8", b"\x1aE\xdf\xa3", b"RIFF", b"wOFF", b"wOF2")
UTF16_MARKS: Final = (b"\xff\xfe", b"\xfe\xff")
JSON_SUFFIXES: Final = (*names.JSON_SUFFIXES, ".har")
JSON_LINES_SUFFIXES: Final = (*names.JSON_LINES_SUFFIXES, ".jsonl", ".ndjson")
DATA_URL: Final = re.compile(
    rb"data:(?P<mime>[\w.+-]+/[\w.+-]+)?(?:;[\w=.-]+){0,4};base64,(?P<body>[A-Za-z0-9+/=]{4,})"
)
ARCHIVE_MIMES: Final = (b"zip", b"tar", b"x-7z", b"x-xz", b"x-bzip")
ESCAPED_QUOTE: Final = re.compile(r"\\+([\"'/])")
UNSAFE_PATH: Final = re.compile(r"[^A-Za-z0-9._/@+!\[\]=, -]")
VARIABLE_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
WITHHELD_PATH: Final = "(path withheld: it holds a credential)"


class Readable(Protocol):
    """Anything that reads bytes, whatever its base class."""

    def read(self, size: int = ..., /) -> bytes:
        """Read up to a number of bytes."""
        ...


class ScanError(Exception):
    """Content could not be scanned in full. The message never quotes the content."""


class ConfigurationError(Exception):
    """The step was called wrongly, which fails the job whatever `enforce` says."""


@dataclass(frozen=True)
class Options:
    """How the step was called.

    Attributes:
        patterns: The files, directories and globs to upload.
        known: The known secret values.
        enforce: Whether withholding the upload also fails the job.
        temporary: Where the staging directory is made.
    """

    patterns: tuple[str, ...]
    known: tuple[str, ...]
    enforce: bool
    temporary: Path


@dataclass(frozen=True, order=True)
class Finding:
    """One reason to withhold the upload.

    Attributes:
        path: The file, with `!` before each entry inside an archive.
        rule: The credential rule, or `scan-error`.
        count: How often the rule matched.
        detail: Why the scan failed, for a scan error.
    """

    path: str
    rule: str
    count: int = 1
    detail: str = ""

    def render(self) -> str:
        """The finding as text, from the path, the rule and the count alone."""
        return f"{self.path}: {self.rule}" + (f" ({self.detail})" if self.detail else f" x{self.count}")


def spellings(value: str) -> set[bytes]:
    """Every way a known value may be written in test output.

    Args:
        value: The secret value.

    Returns:
        The value as is, as XML, HTML, JSON and URLs escape it, in base64 at any offset, and
        each long line of a multi-line value.
    """
    lines = [line.strip() for line in value.splitlines()]
    found: set[bytes] = set()
    for text in {value, value.strip(), *(line for line in lines if len(line) >= MIN_LINE_LENGTH)}:
        found |= {
            spelling.encode()
            for spelling in (
                text,
                escape(text),
                html.escape(text),
                json.dumps(text)[1:-1],
                json.dumps(text, ensure_ascii=False)[1:-1],
                repr(text)[1:-1],
                urllib.parse.quote(text, safe=""),
                urllib.parse.quote(text),
                urllib.parse.quote_plus(text),
            )
        }
        found |= {re.sub(rb"%[0-9A-F]{2}", lambda code: code[0].lower(), item) for item in tuple(found)}
        raw = text.encode()
        if len(raw) >= MIN_ENCODED_LENGTH:
            for offset in range(3):
                encoded = base64.b64encode(bytes(offset) + raw).rstrip(b"=")
                whole = len(encoded) if (offset + len(raw)) % 3 == 0 else len(encoded) - 1
                piece = encoded[(0, 2, 3)[offset] : whole]
                found |= {piece, piece.translate(bytes.maketrans(b"+/", b"-_"))}
    return found - {b""}


def read_limited(stream: Readable, limit: int = MAX_FILE_BYTES) -> bytes:
    """Read a stream to its end.

    Args:
        stream: What to read.
        limit: The most bytes to accept.

    Returns:
        The content.

    Raises:
        ScanError: It is larger than the limit.
    """
    data = stream.read(limit + 1)
    if len(data) > limit:
        msg = "larger than the scan reads"
        raise ScanError(msg)
    return data


def archive_entries(name: str, data: bytes) -> Iterator[tuple[str, bytes]] | None:
    """The entries of an archive or compressed file.

    Args:
        name: The file's name, which marks an archive whose first bytes are damaged.
        data: The content.

    Returns:
        Each entry's name and content, or None when the data is not an archive.

    Raises:
        ScanError: The format is one the scan cannot open.
    """
    lowered = name.lower()
    if data.startswith(UNSUPPORTED_MAGIC) or lowered.endswith(UNSUPPORTED_SUFFIXES):
        msg = "a format the scan cannot open"
        raise ScanError(msg)
    if data.startswith(ZIP_MAGIC) or lowered.endswith(".zip"):
        return _zip_entries(data)
    if data.startswith(GZIP_MAGIC) or lowered.endswith((".gz", ".tgz")):
        return _single_entry(gzip.open(io.BytesIO(data)))
    if BZIP2_MAGIC.match(data) or lowered.endswith(".bz2"):
        return _single_entry(bz2.BZ2File(io.BytesIO(data)))
    if data.startswith(XZ_MAGIC) or lowered.endswith(".xz"):
        return _single_entry(lzma.LZMAFile(io.BytesIO(data)))
    if data[TAR_MAGIC_OFFSET:].startswith(TAR_MAGIC) or lowered.endswith(".tar"):
        return _tar_entries(data)
    return None


def _zip_entries(data: bytes) -> Iterator[tuple[str, bytes]]:
    """Every entry of a zip, checked against its stored checksum as it is read."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        yield "(comments)", b"\n".join([archive.comment, *(entry.comment for entry in archive.infolist())])
        for entry in archive.infolist():
            with archive.open(entry) as stream:
                yield entry.filename, read_limited(stream)


def _single_entry(stream: gzip.GzipFile | bz2.BZ2File | lzma.LZMAFile) -> Iterator[tuple[str, bytes]]:
    """The one content of a compressed file."""
    with stream:
        yield "(content)", read_limited(stream)


def _tar_entries(data: bytes) -> Iterator[tuple[str, bytes]]:
    """Every member of a tar. A member that is not a file has only its names to scan."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for member in archive:
            stream = archive.extractfile(member) if member.isfile() else None
            yield member.name, read_limited(stream) if stream else member.linkname.encode(errors="replace")


def text_views(data: bytes) -> list[str]:
    """The content as text, also with HTML entities, escaped quotes and URL encoding undone.

    Args:
        data: The content.

    Returns:
        The distinct views.
    """
    text = data.decode("utf-16", errors="replace") if data.startswith(UTF16_MARKS) else data.decode("utf-8", "replace")
    if data.startswith(MEDIA_MAGIC):
        return [text]
    unescaped = html.unescape(text)
    plain = ESCAPED_QUOTE.sub(r"\1", unescaped)
    return list(dict.fromkeys((text, unescaped, plain, urllib.parse.unquote(plain))))


def parse_json(name: str, data: bytes) -> list[rules.JsonValue]:
    """The JSON documents in a file.

    Args:
        name: The file's name. A JSON, HAR or trace suffix promises JSON.
        data: The content.

    Returns:
        The documents, or none for a file that is not JSON and does not claim to be.

    Raises:
        ScanError: The name promises JSON and the content does not parse.
    """
    lowered = name.lower()
    promised = lowered.endswith((*JSON_SUFFIXES, *JSON_LINES_SUFFIXES))
    start = data[:64].lstrip()[:1]
    if not data.strip() or not (promised or start in {b"{", b"["}):
        return []
    try:
        text = data.decode("utf-8-sig")
        if lowered.endswith(JSON_LINES_SUFFIXES):
            return [json.loads(line) for line in text.split("\n") if line.strip()]
        return [json.loads(text)]
    except ValueError:
        if promised:
            msg = "not the JSON its name promises"
            raise ScanError(msg) from None
        return []


@dataclass
class Scanner:
    """Scans files and everything inside them, keeping rule counts per path.

    Attributes:
        needles: Every spelling of the known values.
        findings: What was found so far.
        total: How many bytes were read, archives' content included.
    """

    needles: frozenset[bytes] = frozenset()
    findings: list[Finding] = field(default_factory=list)
    total: int = 0

    def holds_known(self, data: bytes) -> int:
        """How many times a known value appears, counting its most frequent spelling."""
        return max((data.count(needle) for needle in self.needles), default=0)

    def safe_path(self, path: str) -> str:
        """The path for the report, or a placeholder when the path itself holds a credential."""
        if self.holds_known(path.encode(errors="replace")) or rules.text_hits(path):
            return WITHHELD_PATH
        return UNSAFE_PATH.sub("?", path)

    def scan(self, path: str, data: bytes) -> None:
        """Scan one file, turning any failure into a finding.

        Args:
            path: The file's path, for the report.
            data: The content.
        """
        try:
            self._scan(path, path, data, 0)
        except ScanError as error:
            self.fail(path, str(error))
        except Exception as error:  # noqa: BLE001
            self.fail(path, type(error).__name__)

    def fail(self, path: str, detail: str) -> None:
        """Record that a file could not be scanned in full."""
        self.findings.append(Finding(self.safe_path(path), "scan-error", detail=detail))

    def _scan(self, path: str, name: str, data: bytes, depth: int) -> None:
        """Scan a name and its content, then everything packed inside it.

        Raises:
            ScanError: Something in it cannot be scanned.
        """
        self.total += len(data)
        if depth > MAX_DEPTH or self.total > MAX_TOTAL_BYTES:
            msg = "nested deeper or larger than the scan reads"
            raise ScanError(msg)
        walk = rules.JsonWalk()
        for document in parse_json(name, data):
            walk.walk(document)
        self._record(path, name, data, walk)
        if walk.undecodable:
            msg = "a body declared as base64 does not decode"
            raise ScanError(msg)
        for body in walk.bodies:
            self._scan(f"{path}!(body)", "", body, depth + 1)
        for body in self._data_urls(data):
            self._scan(f"{path}!(data url)", "", body, depth + 1)
        for entry, content in archive_entries(name, data) or ():
            self._scan(f"{path}!{entry}", entry, content, depth + 1)

    def _record(self, path: str, name: str, data: bytes, walk: rules.JsonWalk) -> None:
        """Count every rule over the content and its views. A rule counts once per view, at its highest."""
        views = [name, *text_views(data), "\n".join(walk.strings)]
        hits: Counter[str] = Counter(walk.hits)
        for view in views:
            hits |= rules.text_hits(view)
        known = max(map(self.holds_known, (data, *(view.encode(errors="replace") for view in views))))
        if known:
            hits["known-secret"] = known
        if hits:
            shown = self.safe_path(path)
            self.findings.extend(Finding(shown, rule, count) for rule, count in hits.items())

    @staticmethod
    def _data_urls(data: bytes) -> Iterator[bytes]:
        """The content of every base64 data URL, such as the zip in Playwright's HTML report.

        Raises:
            ScanError: One that says it is an archive does not decode.
        """
        for match in DATA_URL.finditer(data):
            try:
                yield base64.b64decode(match["body"], validate=True)
            except binascii.Error:
                if any(kind in (match["mime"] or b"") for kind in ARCHIVE_MIMES):
                    msg = "an archive in a data URL does not decode"
                    raise ScanError(msg) from None


def search_roots(patterns: Sequence[str]) -> list[Path]:
    """The path of each pattern up to its first wildcard, without those inside another.

    Args:
        patterns: Files, directories and globs.

    Returns:
        The absolute roots, as upload-artifact works them out.
    """
    roots: set[Path] = set()
    for pattern in patterns:
        parts = Path(os.path.abspath(pattern)).parts  # noqa: PTH100
        fixed = next((index for index, part in enumerate(parts) if glob.has_magic(part)), len(parts))
        roots.add(Path(*parts[:fixed]))
    return sorted(root for root in roots if not roots.intersection(root.parents))


def files_to_upload(patterns: Sequence[str]) -> tuple[Path, list[Path]]:
    """Find what upload-artifact would take, and the directory it names files relative to.

    Args:
        patterns: Files, directories and globs.

    Returns:
        The base directory and the files, sorted. Hidden files are left out, as
        upload-artifact leaves them out.

    Raises:
        ScanError: There is a symlink or something that is not a regular file, or a
            directory cannot be read.
    """
    roots = search_roots(patterns)
    base = Path(os.path.commonpath(roots))
    pending = [
        Path(os.path.abspath(match))  # noqa: PTH100
        for pattern in patterns
        for match in (glob.glob(pattern, recursive=True) if glob.has_magic(pattern) else [pattern])
    ]
    found: set[Path] = set()
    while pending:
        path = pending.pop()
        if path.name.startswith("."):
            continue
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(mode):
            pending.extend(path.iterdir())
        elif stat.S_ISREG(mode):
            found.add(path)
        else:
            msg = "the output holds a symlink or a special file"
            raise ScanError(msg)
    if base in found:
        base = base.parent
    return base, sorted(found)


def stage(options: Options, staging: Path) -> tuple[list[Finding], int]:
    """Scan every file and copy the scanned bytes to the staging directory.

    Args:
        options: How the step was called.
        staging: The empty staging directory.

    Returns:
        The findings and how many files were read. The staged copy is safe to upload only
        when there are no findings.
    """
    scanner = Scanner(frozenset().union(*(spellings(value) for value in options.known)))
    try:
        base, files = files_to_upload(options.patterns)
    except Exception as error:  # noqa: BLE001
        scanner.fail("(the upload paths)", str(error) if isinstance(error, ScanError) else type(error).__name__)
        return scanner.findings, 0
    for path in files:
        relative = path.relative_to(base)
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                data = read_limited(stream)
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except Exception as error:  # noqa: BLE001
            scanner.fail(str(relative), str(error) if isinstance(error, ScanError) else type(error).__name__)
            continue
        scanner.scan(str(relative), data)
    return scanner.findings, len(files)


def read_options(environment: Mapping[str, str]) -> Options:
    """Read the step's inputs and the known values from the environment.

    Args:
        environment: The process environment.

    Returns:
        The options.

    Raises:
        ConfigurationError: An input is missing or malformed, or a named variable is unset
            or empty. The message names the variable, never a value.
    """
    lines = (line.strip() for line in environment.get("SCAN_PATHS", "").splitlines())
    patterns = tuple(line for line in lines if line)
    if not patterns:
        msg = "path is empty"
        raise ConfigurationError(msg)
    if any(pattern.startswith(("!", "~", "#")) for pattern in patterns):
        msg = "path takes files, directories and globs, not exclusions, comments or ~"
        raise ConfigurationError(msg)
    enforce = environment.get("SCAN_ENFORCE", "")
    if enforce not in {"true", "false"}:
        msg = "enforce must be true or false"
        raise ConfigurationError(msg)
    known: list[str] = []
    for position, variable in enumerate(re.split(r"[\s,]+", environment.get("SCAN_KNOWN_SECRET_ENV", "").strip()), 1):
        if not variable:
            continue
        if not VARIABLE_NAME.fullmatch(variable):
            msg = f"entry {position} of known-secret-env is not a variable name; pass names, never values"
            raise ConfigurationError(msg)
        value = environment.get(variable, "")
        if not value.strip():
            msg = f"known-secret-env entry {position} names a variable that is unset or empty"
            raise ConfigurationError(msg)
        known.append(value)
    temporary = environment.get("RUNNER_TEMP", "")
    if not temporary:
        msg = "RUNNER_TEMP is not set"
        raise ConfigurationError(msg)
    return Options(patterns, tuple(known), enforce == "true", Path(temporary))


def append(environment: Mapping[str, str], variable: str, text: str) -> None:
    """Append to one of the runner's command files, when the runner set it."""
    target = environment.get(variable)
    if target:
        with Path(target).open("a", encoding="utf-8") as stream:
            stream.write(text)


def report(findings: Sequence[Finding], environment: Mapping[str, str], *, enforce: bool) -> None:
    """Print each finding as an annotation and list them all in the job summary.

    Args:
        findings: Why the upload is withheld.
        environment: The process environment, for the summary file.
        enforce: Whether the job fails, which makes the annotations errors.
    """
    level = "error" if enforce else "warning"
    ordered = sorted(set(findings))
    print(f"::{level}::The artifact is withheld: the credential scan reported {len(ordered)} finding(s).")
    for finding in ordered:
        print(f"::{level}::{finding.render()}")
    rows = "".join(f"| `{item.path}` | {item.rule} | {item.detail or item.count} |\n" for item in ordered)
    append(
        environment,
        "GITHUB_STEP_SUMMARY",
        "### Artifact withheld by the credential scan\n\nNothing was uploaded.\n\n"
        f"| File | Rule | Count |\n| --- | --- | --- |\n{rows}\n",
    )


def run(environment: Mapping[str, str]) -> int:
    """Scan the paths, and stage them for the upload when they are clean.

    Args:
        environment: The process environment.

    Returns:
        0 when the files are staged, or withheld while the gate is report-only; 1 otherwise.
    """
    try:
        options = read_options(environment)
    except ConfigurationError as error:
        print(f"::error::The credential scan was called wrongly, so nothing is uploaded: {error}.")
        return 1
    staging = Path(tempfile.mkdtemp(prefix="scanned-upload-", dir=options.temporary))
    clean = False
    try:
        findings, count = stage(options, staging)
        if findings:
            report(findings, environment, enforce=options.enforce)
            return 1 if options.enforce else 0
        print(f"Credential scan: {count} file(s) scanned, nothing found.")
        append(environment, "GITHUB_OUTPUT", f"staged={staging}\nclean=true\n")
        clean = True
    finally:
        if not clean:
            shutil.rmtree(staging, ignore_errors=True)
    return 0


def main() -> int:
    """Run the scan, reporting an unexpected error by its type alone.

    Returns:
        The exit status.
    """
    try:
        return run(os.environ)
    except Exception as error:  # noqa: BLE001
        print(f"::error::The credential scan failed, so nothing is uploaded ({type(error).__name__}).")
        return 1


if __name__ == "__main__":
    sys.exit(main())
