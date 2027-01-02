"""Tests for the scanned-upload action. Every credential in here is synthetic."""

from __future__ import annotations

import base64
import bz2
import gzip
import hashlib
import html
import io
import json
import lzma
import os
import re
import subprocess
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ACTION = Path(__file__).resolve().parent
sys.path.insert(0, str(ACTION))

import check_names_sync  # noqa: E402
import credential_names  # noqa: E402
import credential_rules  # noqa: E402
import scan  # noqa: E402

FAKE = "Synthetic0Fake1Value2For3Tests"
JWT = "eyJhbGciOiJub25lIn0.eyJzdWIiOiJmYWtlLXVzZXIifQ.c3ludGhldGljLXNpZ25hdHVyZQ"
BASIC = base64.b64encode(f"fake-user:{FAKE}".encode()).decode()
AWS_KEY = "AKIA" + "FAKEFAKEFAKEFAKE"
GITHUB_TOKEN = "ghp_" + "Fake0" * 8
PRIVATE_KEY = "-----BEGIN " + "RSA PRIVATE KEY-----"

SHAPES = {
    "jwt": ("jwt", f"token was {JWT} here", JWT),
    "bearer": ("bearer-auth", f"sent Bearer {FAKE}", FAKE),
    "basic": ("basic-auth", f"sent Basic {BASIC}", BASIC),
    "authorization": ("credential-header", f"authorization: {FAKE}", FAKE),
    "header tuple": ("credential-header", f"('authorization', '{FAKE}')", FAKE),
    "origin verify": ("credential-header", f"{{'x-origin-verify': '{FAKE}'}}", FAKE),
    "set-cookie": ("cookie", f"Set-Cookie: session={FAKE}; HttpOnly", FAKE),
    "cookie": ("cookie", f"Cookie: theme=; seen=***; session={FAKE}", FAKE),
    "aws key": ("aws-access-key-id", f"id {AWS_KEY}.", AWS_KEY),
    "github token": ("github-token", f"using {GITHUB_TOKEN}", GITHUB_TOKEN),
    "private key": ("private-key", f"{PRIVATE_KEY}\nZmFrZQ==", PRIVATE_KEY),
    "password field": ("credential-field", f'body {{"password": "{FAKE}"}}', FAKE),
    "token field": ("credential-field", f'body {{"refreshToken":"{FAKE}"}}', FAKE),
    "secret field": ("credential-field", f"body {{'client_secret': '{FAKE}'}}", FAKE),
    "query parameter": ("credential-parameter", f"GET /cb?state=1&access_token={FAKE}", FAKE),
    "fragment parameter": ("credential-parameter", f"at /cb#id_token={FAKE}", FAKE),
    "html input": ("credential-field", f'<input type="hidden" name="refresh_token" value="{FAKE}">', FAKE),
    "html password input": ("credential-field", f"<input value='{FAKE}' type='password'>", FAKE),
    "html meta": ("credential-field", f'<meta name="access_token" content="{FAKE}">', FAKE),
    "multipart field": ("credential-field", f'form-data; name="password"\r\n\r\n{FAKE}\r\n--b', FAKE),
    "gate cookie": ("cookie", f"set-cookie: CloudFront-Signature={FAKE}; Path=/", FAKE),
    "bare fragment": ("credential-fragment", "https://app.example.test/invites#FAKEINVITE1234", "FAKEINVITE1234"),
    "relative bare fragment": ("credential-fragment", f"/invites?page=2#{FAKE}", FAKE),
    "encoded bare fragment": ("credential-fragment", f"next=https%3A%2F%2Fapp.example.test%2Finvites%23{FAKE}", FAKE),
    "separated fragment": ("credential-fragment", "https://app.example.test/x#aB3-xY9k_Qw2-7tZ1", "aB3-xY9k_Qw2-7tZ1"),
    "hex fragment": (
        "credential-fragment",
        "/share?x=1#00112233445566778899aabbccddeeff",
        "00112233445566778899aabbccddeeff",
    ),
    "token route": ("credential-path", f"https://app.example.test/reset-password/{FAKE}?lang=en", FAKE),
    "shared route": ("credential-path", f"https://app.example.test/shared/{FAKE}", FAKE),
    "encoded parameter": ("credential-parameter", f"next=%2Fcb%3Fpage%3D1%26invite_token%3D{FAKE}", FAKE),
    "signed url": ("credential-parameter", f"https://cdn.invalid/a?Expires=1&Signature={FAKE}&Key-Pair-Id=K", FAKE),
    "secret access key": ("credential-field", f"{{'AWS_SECRET_ACCESS_KEY': '{FAKE}'}}", FAKE),
    "url credentials": ("url-credentials", f"https://aws:{FAKE}@packages.invalid/simple", FAKE),
}


@dataclass(frozen=True)
class Outcome:
    """What one run of the scan step did.

    Attributes:
        status: The exit status.
        log: Standard output and standard error.
        summary: The job summary.
        outputs: The step's outputs.
        staged: The staged files' content by relative path, empty when withheld.
        leftovers: The staging directories that still exist.
    """

    status: int
    log: str
    summary: str
    outputs: dict[str, str]
    staged: dict[str, bytes]
    leftovers: list[Path]


type Scan = Callable[..., Outcome]


@pytest.fixture
def output(tmp_path: Path) -> Path:
    """The directory a test writes its suite output to."""
    directory = tmp_path / "work" / "output"
    directory.mkdir(parents=True)
    return directory


@pytest.fixture
def run_scan(tmp_path: Path, output: Path) -> Scan:
    """Run the scan as the action does, in its own process."""

    def run(path: str = "output", *, enforce: str = "true", known: str = "", **environment: str) -> Outcome:
        """Run it over a path with extra environment variables."""
        temporary = tmp_path / "runner-temp"
        temporary.mkdir(exist_ok=True)
        files = {name: tmp_path / name for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")}
        for file in files.values():
            file.write_text("", encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-I", str(ACTION / "scan.py")],
            cwd=output.parent,
            env={
                "PATH": os.environ["PATH"],
                "RUNNER_TEMP": str(temporary),
                "SCAN_PATHS": path,
                "SCAN_ENFORCE": enforce,
                "SCAN_KNOWN_SECRET_ENV": known,
                **{name: str(file) for name, file in files.items()},
                **environment,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        outputs = dict(line.split("=", 1) for line in files["GITHUB_OUTPUT"].read_text().splitlines())
        staged = Path(outputs["staged"]) if "staged" in outputs else None
        return Outcome(
            status=done.returncode,
            log=done.stdout + done.stderr,
            summary=files["GITHUB_STEP_SUMMARY"].read_text(),
            outputs=outputs,
            staged={str(file.relative_to(staged)): file.read_bytes() for file in staged.rglob("*") if file.is_file()}
            if staged
            else {},
            leftovers=list(temporary.iterdir()),
        )

    return run


def zipped(entries: dict[str, bytes]) -> bytes:
    """A deflated zip of the entries."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def tarred(name: str, content: bytes) -> bytes:
    """An uncompressed tar of one file."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        member = tarfile.TarInfo(name)
        member.size = len(content)
        archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


def assert_withheld(outcome: Outcome, rule: str, *secrets: str) -> None:
    """Assert nothing is staged, the rule is named, and no secret or digest of one is shown."""
    assert outcome.outputs == {}
    assert outcome.leftovers == []
    assert rule in outcome.log
    assert rule in outcome.summary
    shown = outcome.log + outcome.summary
    for secret in secrets:
        digests = {hashlib.new(kind, secret.encode()).hexdigest() for kind in ("md5", "sha1", "sha256", "sha512")}
        encoded = base64.b64encode(secret.encode()).decode().rstrip("=")
        assert not [text for text in {secret, secret[:8], secret[-8:], encoded, *digests} if text in shown]


@pytest.mark.parametrize(("rule", "text", "secret"), SHAPES.values(), ids=SHAPES)
@pytest.mark.parametrize("packed", ["text", "junit", "trace", "json string"])
def test_every_shape_withholds_the_upload(
    run_scan: Scan, output: Path, rule: str, text: str, secret: str, packed: str
) -> None:
    """Each shape is found in plain text, escaped in a junit report, in a trace zip and in nested JSON."""
    files = {
        "text": ("run.log", text.encode()),
        "junit": ("junit.xml", f'<failure message="{html.escape(text)}"/>'.encode()),
        "trace": ("trace.zip", zipped({"resources/body.txt": text.encode()})),
        "json string": ("events.json", json.dumps({"message": json.dumps({"inner": text})}).encode()),
    }
    name, content = files[packed]
    (output / name).write_bytes(content)
    outcome = run_scan()
    assert outcome.status == 1
    assert_withheld(outcome, rule, secret)


@pytest.mark.parametrize(
    ("rule", "document"),
    [
        ("cookie", {"cookies": [{"name": "theme", "value": FAKE}]}),
        ("web-storage", {"origins": [{"localStorage": [{"name": "k", "value": FAKE}]}]}),
        ("credential-header", {"headers": {"X-Session-Id": FAKE}}),
        ("credential-header", {"headers": [{"name": "X-Api-Key", "value": FAKE}]}),
        ("credential-field", {"deep": [{"access_token": FAKE}]}),
        ("credential-field", {"passcode": 123456}),
        ("password-input", {"type": "password", "value": FAKE}),
        ("credential-field", {"credentials": {"primary": [FAKE]}}),
        ("credential-parameter", {"queryString": [{"name": "code", "value": FAKE}]}),
        (
            "credential-parameter",
            {"mimeType": "application/x-www-form-urlencoded", "text": f"password={FAKE}"},
        ),
        (
            "credential-field",
            {
                "mimeType": "application/json",
                "encoding": "base64",
                "text": base64.b64encode(json.dumps({"token": FAKE}).encode()).decode(),
            },
        ),
    ],
)
@pytest.mark.parametrize("name", ["network.har", "trace.network"])
def test_structure_withholds_the_upload(
    run_scan: Scan, output: Path, rule: str, document: dict[str, object], name: str
) -> None:
    """A value with no shape of its own is found by where it sits in a HAR or a trace."""
    (output / name).write_text(json.dumps(document), encoding="utf-8")
    assert_withheld(run_scan(), rule, FAKE)


@pytest.mark.parametrize(
    "url",
    ["https://app.example.test/invites#{}", "/invites#{}", "https://app.example.test/things/{}", "/things/{}/edit"],
)
@pytest.mark.parametrize(
    "event",
    [
        lambda url: {"request": {"url": url}},
        lambda url: {"headers": [{"name": "Referer", "value": url}]},
        lambda url: {"type": "console", "text": f"navigated to {url} in 3 ms"},
        lambda url: {"body": json.dumps({"events": [json.dumps({"href": url})]})},
        lambda url: {"next": urllib.parse.quote(url, safe="")},
    ],
    ids=["request", "referrer", "console", "nested json", "encoded"],
)
def test_a_known_secret_without_a_name_withholds_a_trace(
    run_scan: Scan, output: Path, url: str, event: Callable[[str], dict[str, object]]
) -> None:
    """A known value is found in a bare fragment or path segment, even one that reads as a word (PLAT-1030)."""
    secret = "plainwordsecret"
    line = json.dumps(event(url.format(secret))) + "\n"
    (output / "trace.zip").write_bytes(zipped({"trace.trace": line.encode()}))
    assert_withheld(run_scan(known="INVITE", INVITE=secret), "known-secret", secret)


@pytest.mark.parametrize("name", ["Referer", "referer"])
def test_an_unknown_bare_fragment_withholds_a_trace(run_scan: Scan, output: Path, name: str) -> None:
    """The trace scrub's PLAT-1030 gap is caught by shape, with no value passed in."""
    url = "https://app.example.test/invites#FAKEINVITE1234"
    events = [{"headers": [{"name": name, "value": url}]}, {"type": "console", "text": json.dumps({"href": url})}]
    lines = "".join(json.dumps(event) + "\n" for event in events)
    (output / "trace.zip").write_bytes(zipped({"trace.network": lines.encode()}))
    assert_withheld(run_scan(), "credential-fragment", "FAKEINVITE1234")


@pytest.mark.parametrize(
    "text",
    [
        "https://example.test/docs#getting-started-with-oauth2-callbacks",
        "https://example.test/docs#section-heading",
        "https://example.test/docs#top",
        "https://github.com/o/r/pull/12#issuecomment-1234567890",
        "https://github.com/o/r/blob/main/a.py#L1234-L12345",
        "https://app.example.test/#/issues/PLAT-1014",
        "https://app.example.test/invites#%5Bredacted%5D",
        "https://app.example.test/reset-password/%5Bredacted%5D",
        "https://app.example.test/share/index-B3kd92xy71.js",
        "https://app.example.test/shared/index-B3kd92xy71.js",
        "/sprite.svg#icon-chevron-down",
        "color: #a1b2c3d4; background: url(/a.png)",
        "/a/b&#x27deadbeef12;",
        "https://app.example.test/things/01MAWVNK8MJ521JQ980PATKP47",
    ],
)
def test_ordinary_urls_are_uploaded(run_scan: Scan, output: Path, text: str) -> None:
    """Anchors, line links, app routes, asset names, ids and redacted tokens are not tokens."""
    (output / "run.log").write_text(text, encoding="utf-8")
    assert run_scan().outputs["clean"] == "true"


def test_redacted_output_is_uploaded_unchanged(run_scan: Scan, output: Path) -> None:
    """Output the scrubbers already cleaned passes, and so does prose about credentials."""
    form = urllib.parse.urlencode({"password": "[redacted]"})
    documents = [
        {"headers": [{"name": "Authorization", "value": "[redacted]"}], "cookies": [{"name": "s", "value": "***"}]},
        {"password": "", "token": None, "hasSecret": True, "mimeType": credential_names.FORM_MIME, "text": form},
    ]
    files = {
        "a/trace.zip": zipped({"trace.network": "\n".join(map(json.dumps, documents)).encode()}),
        "junit.xml": b"<failure>bearer authentication failed; Authorization: Bearer ***; basic settings</failure>",
        "cors.txt": b"access-control-allow-headers: authorization, x-api-key, cookie",
    }
    for name, content in files.items():
        (output / name).parent.mkdir(exist_ok=True)
        (output / name).write_bytes(content)
    outcome = run_scan()
    assert outcome.status == 0, outcome.log
    assert outcome.outputs["clean"] == "true"
    assert outcome.staged == files


@pytest.mark.parametrize(
    "spell",
    [
        str,
        html.escape,
        lambda value: json.dumps(value)[1:-1],
        lambda value: urllib.parse.quote(value, safe=""),
        lambda value: urllib.parse.quote_plus(value).lower() if value.islower() else urllib.parse.quote_plus(value),
        lambda value: re.sub("%..", lambda code: code[0].lower(), urllib.parse.quote(value, safe="")),
        lambda value: base64.b64encode(value.encode()).decode(),
        lambda value: base64.b64encode(f"x{value}yz".encode()).decode(),
        lambda value: base64.urlsafe_b64encode(f"xy{value}z".encode()).decode(),
        lambda value: json.dumps({"m": value}).replace("&", "\\u0026"),
    ],
)
def test_known_values_are_found_in_every_spelling(run_scan: Scan, output: Path, spell: Callable[[str], str]) -> None:
    """A known value with no recognisable shape is caught, and is not repeated."""
    value = 'plain words & "quotes" <here>/there'
    (output / "events.json").write_text(json.dumps({"m": 1}), encoding="utf-8")
    (output / "note.txt").write_text(spell(value), encoding="utf-8")
    outcome = run_scan(known="FAKE_ONE, FAKE_TWO", FAKE_ONE="another-unused-value", FAKE_TWO=value)
    assert outcome.status == 1
    assert_withheld(outcome, "known-secret", value)


def test_a_known_value_in_a_path_is_not_printed(run_scan: Scan, output: Path) -> None:
    """A file named after a secret is withheld and reported without its name."""
    (output / f"test-{FAKE}.txt").write_text("nothing", encoding="utf-8")
    outcome = run_scan(known="FAKE_ONE", FAKE_ONE=FAKE)
    assert_withheld(outcome, "known-secret", FAKE)
    assert scan.WITHHELD_PATH in outcome.log


def corrupt_zip() -> bytes:
    """A zip whose one entry no longer matches its checksum."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("trace.network", b"original content")
    return buffer.getvalue().replace(b"original", b"tampered")


def encrypted_zip() -> bytes:
    """A zip whose entry is flagged as encrypted."""
    data = bytearray(zipped({"a.txt": b"content"}))
    data[6] |= 1
    data[data.index(b"PK\x01\x02") + 8] |= 1
    return bytes(data)


def nested(depth: int) -> bytes:
    """Gzip wrapped in gzip."""
    data = b"content"
    for _ in range(depth):
        data = gzip.compress(data)
    return data


@pytest.mark.parametrize(
    ("name", "content"),
    [
        pytest.param("trace.zip", b"not a zip", id="unreadable zip"),
        pytest.param("trace.zip", zipped({"a": b"content"})[:-30], id="truncated zip"),
        pytest.param("trace.zip", corrupt_zip(), id="corrupt zip entry"),
        pytest.param("trace.zip", encrypted_zip(), id="encrypted zip"),
        pytest.param("outer.zip", zipped({"inner.zip": b"PK\x03\x04junk"}), id="corrupt nested zip"),
        pytest.param("log.gz", gzip.compress(b"content" * 99)[:-9], id="truncated gzip"),
        pytest.param("log.bz2", bz2.compress(b"content")[:-9], id="truncated bzip2"),
        pytest.param("log.xz", lzma.compress(b"content")[:-9], id="truncated xz"),
        pytest.param("log.tar", b"not a tar", id="unreadable tar"),
        pytest.param("a.7z", b"x", id="7z by name"),
        pytest.param("a.bin", b"7z\xbc\xaf\x27\x1c", id="7z by content"),
        pytest.param("a.bin", b"Rar!\x1a\x07", id="rar"),
        pytest.param("a.bin", b"\x28\xb5\x2f\xfd", id="zstd"),
        pytest.param("report.json", b'{"cut": ', id="broken json"),
        pytest.param("network.har", b"<html>", id="broken har"),
        pytest.param("trace.zip", zipped({"trace.network": b'{"a": 1}\n{"b"'}), id="broken trace"),
        pytest.param("deep.gz", nested(scan.MAX_DEPTH + 2), id="too deep"),
        pytest.param("deep.json", b"[" * 200_000 + b"]" * 200_000, id="json nested too deep"),
        pytest.param(
            "a.har",
            json.dumps({"mimeType": "text/plain", "encoding": "base64", "text": "!!"}).encode(),
            id="undecodable body",
        ),
        pytest.param("index.html", b"data:application/zip;base64,AAAAA", id="undecodable data url"),
    ],
)
def test_content_that_cannot_be_scanned_withholds_the_upload(
    run_scan: Scan, output: Path, name: str, content: bytes
) -> None:
    """Anything unreadable fails the job, even beside a clean file."""
    (output / "clean.txt").write_text("clean", encoding="utf-8")
    (output / name).write_bytes(content)
    outcome = run_scan()
    assert outcome.status == 1
    assert_withheld(outcome, "scan-error")


def test_a_symlink_withholds_the_upload(run_scan: Scan, output: Path) -> None:
    """A link could point outside the output."""
    (output / "link").symlink_to(ACTION / "action.yml")
    assert_withheld(run_scan(), "scan-error")


def test_a_special_file_withholds_the_upload(run_scan: Scan, output: Path) -> None:
    """A pipe would block the read or change between reads."""
    os.mkfifo(output / "pipe")
    assert_withheld(run_scan(), "scan-error")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
@pytest.mark.parametrize("kind", ["file", "directory"])
def test_an_unreadable_path_withholds_the_upload(run_scan: Scan, output: Path, kind: str) -> None:
    """A file or directory that cannot be opened was not scanned."""
    path = output / "locked"
    if kind == "file":
        path.write_text("content", encoding="utf-8")
    else:
        path.mkdir()
    path.chmod(0)
    try:
        assert_withheld(run_scan(), "scan-error")
    finally:
        path.chmod(0o700)


@pytest.mark.parametrize("limit", ["MAX_FILE_BYTES", "MAX_TOTAL_BYTES"])
def test_an_oversized_output_withholds_the_upload(
    tmp_path: Path,
    output: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    limit: str,
) -> None:
    """Content past either size limit is refused, not skipped."""
    monkeypatch.setattr(scan, limit, 10)
    monkeypatch.setattr(scan, "read_limited", lambda stream: READ_LIMITED(stream, scan.MAX_FILE_BYTES))
    (output / "big.txt").write_text("x" * 11, encoding="utf-8")
    assert scan.run({"SCAN_PATHS": str(output), "SCAN_ENFORCE": "true", "RUNNER_TEMP": str(tmp_path)}) == 1
    assert "larger than the scan reads" in capsys.readouterr().out
    assert not list(tmp_path.glob("scanned-upload-*"))


READ_LIMITED = scan.read_limited


def test_an_unexpected_exception_withholds_the_upload(
    tmp_path: Path, output: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the exception's type is shown, because its text can quote the content."""

    def broken(_text: str) -> None:
        """Fail with a message that quotes a secret."""
        raise RuntimeError(FAKE)

    (output / "a.txt").write_text("content", encoding="utf-8")
    monkeypatch.setattr(credential_rules, "text_hits", broken)
    for variable, value in {"SCAN_PATHS": str(output), "SCAN_ENFORCE": "false", "RUNNER_TEMP": str(tmp_path)}.items():
        monkeypatch.setenv(variable, value)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    assert scan.main() == 1
    printed = capsys.readouterr()
    assert "RuntimeError" in printed.out
    assert FAKE not in printed.out + printed.err
    assert not (tmp_path / "outputs").exists()
    assert not list(tmp_path.glob("scanned-upload-*"))


@pytest.mark.parametrize("content", [f"Bearer {FAKE}".encode(), b"PK\x03\x04junk"], ids=["hit", "scan error"])
def test_report_only_still_withholds(run_scan: Scan, output: Path, content: bytes) -> None:
    """With enforce off the job passes with a warning, and nothing is uploaded."""
    (output / "a.bin").write_bytes(content)
    outcome = run_scan(enforce="false")
    assert outcome.status == 0
    assert "::warning::" in outcome.log
    assert "::error::" not in outcome.log
    assert_withheld(outcome, "a.bin", FAKE)


@pytest.mark.parametrize(
    "arguments",
    [
        {"known": "FAKE_UNSET"},
        {"known": "FAKE_EMPTY", "FAKE_EMPTY": " "},
        {"known": f"{FAKE}-as-a-value"},
        {"enforce": "yes"},
        {"path": ""},
        {"path": "output\n!output/secret.txt"},
        {"RUNNER_TEMP": ""},
    ],
)
def test_a_wrong_call_fails_even_in_report_mode(run_scan: Scan, output: Path, arguments: dict[str, str]) -> None:
    """A wiring mistake cannot pass as a clean scan, and a value given as a name is not echoed."""
    (output / "a.txt").write_text("clean", encoding="utf-8")
    outcome = run_scan(**{"enforce": "false", **arguments})
    assert outcome.status == 1
    assert outcome.outputs == {}
    assert outcome.leftovers == []
    assert FAKE not in outcome.log


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("a.gz", gzip.compress(f"Bearer {FAKE}".encode())),
        ("a.bz2", bz2.compress(f"Bearer {FAKE}".encode())),
        ("a.xz", lzma.compress(f"Bearer {FAKE}".encode())),
        ("a.tar", tarred("a.txt", f"Bearer {FAKE}".encode())),
        ("a.tgz", gzip.compress(tarred("a.txt", f"Bearer {FAKE}".encode()))),
        ("report.zip", zipped({"trace.zip": zipped({"a.txt": f"Bearer {FAKE}".encode()})})),
        ("utf16.txt", f"Bearer {FAKE}".encode("utf-16")),
        (
            "index.html",
            b"<script>data:application/zip;base64,"
            + base64.b64encode(zipped({"a.txt": f"Bearer {FAKE}".encode()}))
            + b"</script>",
        ),
    ],
)
def test_every_container_is_opened(run_scan: Scan, output: Path, name: str, content: bytes) -> None:
    """Compression, nesting, UTF-16 and Playwright's embedded report hide nothing."""
    (output / name).write_bytes(content)
    assert_withheld(run_scan(), "bearer-auth", FAKE)


CLOUDFRONT_COOKIES = ("CloudFront-Policy", "CloudFront-Signature", "CloudFront-Key-Pair-Id")


@pytest.mark.parametrize("name", CLOUDFRONT_COOKIES)
@pytest.mark.parametrize(
    "spell",
    [
        lambda name: f"Cookie: theme=***; {name}={FAKE}",
        lambda name: f"Set-Cookie: {name}={FAKE}; Path=/; Secure",
        lambda name: f"sent {name}={FAKE} to the gate",
        lambda name: f"jar {{'{name}': '{FAKE}'}}",
        lambda name: f"pair ('{name}', '{FAKE}')",
        lambda name: f"cookie {{'name': '{name}', 'value': '{FAKE}'}}",
        lambda name: json.dumps({"cookies": [{"name": name, "value": FAKE, "domain": "x.invalid"}], "origins": []}),
        lambda name: json.dumps({"params": {"cookie": {"value": FAKE, "name": name}}}),
        lambda name: json.dumps({"jar": {name: FAKE}}),
    ],
    ids=["cookie", "set-cookie", "bare", "mapping", "pair", "repr", "storage state", "lone cookie", "json mapping"],
)
@pytest.mark.parametrize("packed", ["file", "trace", "html report"])
def test_a_cloudfront_gate_cookie_withholds_the_upload(
    run_scan: Scan, output: Path, name: str, spell: Callable[[str], str], packed: str
) -> None:
    """Each signed gate cookie is found in a file, in a trace, and in a trace zipped inside Playwright's report."""
    content = spell(name).encode()
    trace = zipped({"resources/body.json" if content.startswith(b"{") else "resources/body.txt": content})
    report = base64.b64encode(zipped({"data/trace.zip": trace}))
    files = {
        "file": ("storage-state.json" if content.startswith(b"{") else "run.log", content),
        "trace": ("trace.zip", trace),
        "html report": (
            "index.html",
            b'<template id="playwrightReportBase64">data:application/zip;base64,' + report + b"</template>",
        ),
    }
    path, data = files[packed]
    (output / path).write_bytes(data)
    assert_withheld(run_scan(), "cloudfront-cookie", FAKE)


@pytest.mark.parametrize(
    "text",
    [
        '["CloudFront-Policy", "CloudFront-Signature", "CloudFront-Key-Pair-Id"]',
        "CloudFront-Policy=[redacted]; CloudFront-Signature=***; CloudFront-Key-Pair-Id=",
        "const header = `CloudFront-Policy=${policy}`;",
        "The CloudFront-Policy cookie was missing",
        json.dumps({"cookies": [{"name": "CloudFront-Policy", "value": "[redacted]"}]}),
    ],
)
def test_naming_a_gate_cookie_without_its_value_is_uploaded(run_scan: Scan, output: Path, text: str) -> None:
    """Cookie names, templates and redacted values are not credentials."""
    (output / "run.log").write_text(text, encoding="utf-8")
    assert run_scan().outputs.get("clean") == "true"


def test_a_path_cannot_inject_a_workflow_command(run_scan: Scan, output: Path) -> None:
    """A newline in a file name does not start a new log line."""
    (output / "a\n::notice::injected").write_text(f"Bearer {FAKE}", encoding="utf-8")
    log = run_scan().log
    assert "injected" in log
    assert not [line for line in log.splitlines() if line.startswith("::notice")]


@pytest.mark.parametrize(
    ("path", "staged"),
    [
        ("output", {"a.xml", "sub/b.xml"}),
        ("output/a.xml", {"a.xml"}),
        ("output/a.xml\noutput/sub/b.xml", {"a.xml", "sub/b.xml"}),
        ("output/sub/*.xml", {"b.xml"}),
        ("output/**/*.xml", {"a.xml", "sub/b.xml"}),
        ("output/a.xml\nmissing/c.xml", {"output/a.xml"}),
        ("missing.xml", set[str]()),
    ],
)
def test_the_artifact_keeps_upload_artifacts_layout(run_scan: Scan, output: Path, path: str, staged: set[str]) -> None:
    """Files are named relative to the common directory of the paths, without hidden files."""
    (output / "sub").mkdir()
    for name in ("a.xml", "sub/b.xml", ".hidden"):
        (output / name).write_text("clean", encoding="utf-8")
    outcome = run_scan(path)
    assert outcome.status == 0, outcome.log
    assert set(outcome.staged) == staged


def test_the_action_uploads_only_what_a_clean_scan_staged() -> None:
    """The upload depends on the scan's last output, takes the staged copy, and is cleaned up."""
    steps = yaml.safe_load((ACTION / "action.yml").read_text(encoding="utf-8"))["runs"]["steps"]
    scanning, upload, cleanup = steps
    assert "${{" not in scanning["run"]
    assert "continue-on-error" not in scanning
    assert upload["if"] == "always() && steps.scan.outputs.clean == 'true'"
    assert upload["with"]["path"] == "${{ steps.scan.outputs.staged }}"
    assert cleanup["if"].startswith("always()")
    assert cleanup["run"] == 'rm -rf -- "$STAGED"'


def test_the_copy_check_sees_a_changed_or_missing_definition() -> None:
    """Layout and order do not matter, content does."""
    copy = Path(credential_names.__file__).read_text(encoding="utf-8")
    assert check_names_sync.differences(copy, copy.replace("\n\n\n", "\n\n\n\n")) == []
    assert check_names_sync.differences(copy, copy.replace('"passcode"', '"changed"')) == ["_CREDENTIAL_KEYS"]
    assert check_names_sync.differences(copy, "") == list(credential_names.SHARED_DEFINITIONS)


@pytest.mark.parametrize(("pinned", "main", "status"), [("", "", 0), ("", "x", 0), ("x", "", 1)])
def test_only_a_difference_from_the_recorded_commit_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], pinned: str, main: str, status: int
) -> None:
    """Drift on webbpulse main warns, and drift from the pin fails."""
    copy = Path(credential_names.__file__).read_text(encoding="utf-8")

    def fetch(ref: str) -> str:
        """Give the copy itself, or a changed one."""
        changed = main if ref == "main" else pinned
        return copy.replace('"[redacted]"', '"changed"') if changed else copy

    monkeypatch.setattr(check_names_sync, "fetch", fetch)
    assert check_names_sync.main() == status
    printed = capsys.readouterr().out
    assert ("::error::" in printed) is bool(pinned)
    assert ("::warning::" in printed) is bool(main)


def source_repository(root: Path) -> tuple[str, str]:
    """Build a stand-in for webbpulse-python whose main branch has moved past a commit.

    Args:
        root: Where to build it.

    Returns:
        Its URL and the older commit.
    """
    identity = ["-c", "user.name=CI", "-c", "user.email=ci@webbpulse.invalid", "-c", "commit.gpgsign=false"]
    module = root / credential_names.SOURCE_PATH
    module.parent.mkdir(parents=True)
    check_names_sync.git(root, "init", "--quiet", "--initial-branch=main")
    for text in ("pinned\n", "moved\n"):
        module.write_text(text, encoding="utf-8")
        check_names_sync.git(root, "add", "--all")
        check_names_sync.git(root, *identity, "commit", "--quiet", "--message", text.strip())
    return root.as_uri(), check_names_sync.git(root, "rev-parse", "HEAD~1").strip()


def test_the_source_is_read_over_git_while_the_raw_host_is_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorded commit and main each give their own module without any http download."""

    def unavailable(*_: object, **__: object) -> None:
        """Fail as the raw file host does in an outage."""
        raise urllib.error.URLError("HTTP Error 503: Backend.max_conn reached")

    monkeypatch.setattr(urllib.request, "urlopen", unavailable)
    url, commit = source_repository(tmp_path)
    assert check_names_sync.fetch(commit, url=url) == "pinned\n"
    assert check_names_sync.fetch("main", url=url) == "moved\n"


def test_a_failed_read_is_tried_again(tmp_path: Path) -> None:
    """A source that comes back after the first attempt is read."""
    url = (tmp_path / "source").as_uri()
    waits: list[float] = []

    def recover(seconds: float) -> None:
        """Bring the source back while the check waits."""
        waits.append(seconds)
        source_repository(tmp_path / "source")

    assert check_names_sync.fetch("main", url=url, sleep=recover) == "moved\n"
    assert waits == [5.0]


def test_an_unreadable_source_fails_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The check never passes because the recorded commit could not be read."""
    read = check_names_sync.fetch
    absent = (tmp_path / "absent").as_uri()
    monkeypatch.setattr(check_names_sync, "fetch", lambda ref: read(ref, url=absent, sleep=lambda _: None))
    assert check_names_sync.main() == 1
    assert "::error::Could not read" in capsys.readouterr().out
