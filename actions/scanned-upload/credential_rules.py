"""The credential shapes the upload scan refuses, as counts per rule name.

`text_hits` looks for shapes in any text. `JsonWalk` looks at the structure of parsed JSON,
where a field, header, cookie or storage name says its value is a credential even when the
value has no shape of its own. Both return rule names and counts, never what matched.
"""

from __future__ import annotations

import base64
import binascii
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

import credential_names as names

if TYPE_CHECKING:
    from collections.abc import Callable

type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None

MARKERS: Final = frozenset({"***", names.SCRUB_MARKER})
MIN_OPAQUE_LENGTH: Final = 20
MIN_TOKEN_LENGTH: Final = 8
KEY_NAME_SUFFIXES: Final = ("secretaccesskey", "secretkey", "privatekey")
ATTRIBUTE: Final = re.compile(r"(?P<name>[\w-]+)\s*=\s*(?:\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)')")
WORD: Final = re.compile(r"[A-Za-z]?[a-z]*\d*|[A-Z]+\d*")
SHORT_TOKEN: Final = re.compile(r"(?=[A-Za-z]*\d)(?![A-Za-z]?\d+$)[A-Za-z0-9]{8,}")
MIN_BARE_LENGTH: Final = 16
TOKEN_ROUTES: Final = (
    r"(?:accept-)?invite|invitation|share|shared|reset|reset-password|password-reset"
    r"|verify|verify-email|confirm-email|magic|magic-link"
)
SIGNATURE_PARAMETERS: Final = ("signature", "sig")
GATE_COOKIES: Final = ("CloudFront-Policy", "CloudFront-Signature", "CloudFront-Key-Pair-Id")
GATE_COOKIE_NAMES: Final = frozenset(map(names.normalised, GATE_COOKIES))


def names_credential(name: str) -> bool:
    """Whether a field of this name carries a credential, by webbpulse's rule or as a secret key.

    Args:
        name: The field's name.

    Returns:
        True for a credential name, and for AWS secret access keys and private keys.
    """
    return names.is_credential_key(name) or names.normalised(name).endswith(KEY_NAME_SUFFIXES)


def names_credential_parameter(name: str) -> bool:
    """Whether a URL or form parameter of this name carries a credential.

    Args:
        name: The parameter's name, decoded.

    Returns:
        True for a credential name, and for the signature of a signed URL, which is what
        makes a CloudFront or S3 link usable.
    """
    return (
        names_credential(name)
        or names.is_credential_query_param(name)
        or names.normalised(name).endswith(SIGNATURE_PARAMETERS)
    )


def names_gate_cookie(name: str) -> bool:
    """Whether this is one of the signed cookies that open a CloudFront access gate.

    Args:
        name: The cookie's name.

    Returns:
        True for the policy, the signature and the key pair ID.
    """
    return names.normalised(name) in GATE_COOKIE_NAMES


def is_live(value: str) -> bool:
    """Whether a value in a credential position is a real one.

    Args:
        value: The value, possibly quoted or URL-encoded.

    Returns:
        False when it is empty or, as a whole, a redaction marker.
    """
    bare = urllib.parse.unquote_plus(value).strip().strip("\"'").strip()
    return bool(bare) and bare not in MARKERS


def _always(_match: re.Match[str]) -> bool:
    """Accept every match of a shape that is unmistakable by itself."""
    return True


def _opaque(value: str) -> bool:
    """Whether a word looks like a token and not like prose."""
    return is_live(value) and (
        len(value) >= MIN_OPAQUE_LENGTH or (len(value) >= MIN_TOKEN_LENGTH and any(map(str.isdigit, value)))
    )


def _bearer(match: re.Match[str]) -> bool:
    """Accept a bearer token, not the word after "bearer" in a sentence."""
    return _opaque(match["value"])


def _basic(match: re.Match[str]) -> bool:
    """Accept only base64 that decodes to `user:password`."""
    value = match["value"].rstrip("=")
    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        return False
    return b":" in decoded


def _live(match: re.Match[str]) -> bool:
    """Accept a match whose value is not empty or redacted."""
    return is_live(match["value"])


def _field(match: re.Match[str]) -> bool:
    """Accept a field whose name carries a credential and whose value is live."""
    return names_credential(match["name"]) and is_live(match["value"])


def _tag(match: re.Match[str]) -> bool:
    """Accept an HTML input or meta tag that carries a live credential."""
    found = {item["name"].lower(): item["double"] or item["single"] or "" for item in ATTRIBUTE.finditer(match[0])}
    value = found.get("value") or found.get("content") or ""
    named = found.get("type", "").lower() == "password" or names_credential(found.get("name", ""))
    return named and is_live(value)


def _bare_token(match: re.Match[str]) -> bool:
    """Accept a nameless URL part that reads as a token.

    From 16 characters on, everything does except separated words and numbers, such as a
    heading's anchor. Below that, it needs an unbroken run of 8 or more mixed letters and digits.
    """
    value = urllib.parse.unquote(match["value"])
    if not re.fullmatch(r"[\w~-]+", value, re.A):
        return False
    pieces = [piece for piece in re.split(r"[-_~]", value) if piece]
    if len(value) >= MIN_BARE_LENGTH and (len(pieces) == 1 or not all(map(WORD.fullmatch, pieces))):
        return True
    return any(map(SHORT_TOKEN.fullmatch, pieces))


def _parameter(match: re.Match[str]) -> bool:
    """Accept a parameter whose name carries a credential and whose value is live."""
    return names_credential_parameter(urllib.parse.unquote_plus(match["name"])) and is_live(match["value"])


def _header(match: re.Match[str]) -> bool:
    """Accept a credential header with a scheme or an opaque value, not a list of header names."""
    return is_live(match["value"]) and (bool(match["scheme"]) or _opaque(match["value"]))


@dataclass(frozen=True)
class TextRule:
    """One credential shape in text.

    Attributes:
        name: The name the report uses.
        pattern: What to look for.
        accept: Whether a match counts.
    """

    name: str
    pattern: re.Pattern[str]
    accept: Callable[[re.Match[str]], bool] = _always


TEXT_RULES: Final[tuple[TextRule, ...]] = (
    TextRule("jwt", re.compile(r"eyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]*|eyJ[\w-]{8,}(?:\.[\w-]*){4}", re.ASCII)),
    TextRule("bearer-auth", re.compile(r"\bbearer(?:\s+|%20|\+)(?P<value>[\w.~+/=-]+)", re.I | re.ASCII), _bearer),
    TextRule("basic-auth", re.compile(r"\bbasic(?:\s+|%20|\+)(?P<value>[A-Za-z0-9+/]{4,}={0,2})", re.I), _basic),
    TextRule(
        "credential-header",
        re.compile(
            r"\b(?:(?:proxy-)?authorization|x-api-key|x-origin-verify)"
            r"(?:[\"']?\s*[:=]\s*|[\"']\s*,\s*(?=b?[\"']))b?[\"']?"
            r"(?P<scheme>(?:basic|bearer|digest|token)\s+)?(?P<value>[^\s\"'<>,;]+)",
            re.I,
        ),
        _header,
    ),
    TextRule(
        "cookie",
        re.compile(
            r"\b(?:set-)?cookie[\"']?\s*[:=,]\s*b?[\"']?\s*"
            r"(?:[^\s=;,\"'<>]{1,256}=(?:\[redacted\]|\*\*\*)?;\s*)*"
            r"[^\s=;,\"'<>]{1,256}=(?P<value>[^\s;,\"'<>]+)",
            re.I,
        ),
        _live,
    ),
    TextRule(
        "cloudfront-cookie",
        re.compile(
            rf"\b(?:{'|'.join(GATE_COOKIES)})"
            r"(?:[\"']?\s*[:=]\s*|[\"']\s*,\s*(?:[\"']value[\"']\s*:\s*)?(?=b?[\"']))"
            r"b?[\"']?(?!CloudFront-)(?P<value>[\w~+/=%-]{12,})",
            re.I | re.ASCII,
        ),
        _live,
    ),
    TextRule("aws-access-key-id", re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}(?![A-Za-z0-9])")),
    TextRule("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}")),
    TextRule("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")),
    TextRule(
        "credential-field",
        re.compile(
            r"(?P<quote>[\"'])(?P<name>[\w.-]{1,128})(?P=quote)\s*:\s*b?"
            r"(?P<open>[\"'])(?P<value>(?:\\.|(?!(?P=open))[^\\])+)(?P=open)",
            re.S,
        ),
        _field,
    ),
    TextRule("credential-field", re.compile(r"<(?:input|meta)\b[^>]{1,4096}>", re.I), _tag),
    TextRule(
        "credential-field",
        re.compile(
            r"form-data;\s*name=\\?\"(?P<name>[^\"\\]{1,128})\\?\"(?:(?:\r?\n|(?:\\r)?\\n)[^\r\n\\]{1,256}){0,4}"
            r"(?:\r?\n|(?:\\r)?\\n){2}(?P<value>[^\r\n\\]+)"
        ),
        _field,
    ),
    TextRule(
        "credential-parameter",
        re.compile(r"[?&#](?P<name>[\w.%\[\]+-]{1,128})=(?P<value>[^\s&#\"'<>]+)"),
        _parameter,
    ),
    TextRule(
        "credential-fragment",
        re.compile(
            r"(?:://|(?:^|(?<=[\s\"'(=\\]))/)[\w./~%?&=:@,+;\[\]-]{0,2048}(?<!&)#(?P<value>[\w~%-]{8,1024}+)(?![=&/.])",
            re.M,
        ),
        _bare_token,
    ),
    TextRule(
        "credential-path",
        re.compile(rf"/(?:{TOKEN_ROUTES})/(?P<value>[\w~%-]{{8,1024}}+)(?![=.])", re.I),
        _bare_token,
    ),
    TextRule(
        "url-credentials",
        re.compile(r"(?<=[A-Za-z0-9])://[^\s/:@\"'<>]{0,256}:(?P<value>[^\s/@\"'<>]{1,1024})@"),
        _live,
    ),
)


def text_hits(text: str) -> Counter[str]:
    """Count each credential shape in a text.

    Args:
        text: The text to search.

    Returns:
        How often each rule matched, without the rules that did not.
    """
    hits: Counter[str] = Counter()
    for rule in TEXT_RULES:
        count = sum(1 for match in rule.pattern.finditer(text) if rule.accept(match))
        if count:
            hits[rule.name] = count
    return hits


@dataclass
class JsonWalk:
    """Walks parsed JSON for values whose name or position says they are credentials.

    Attributes:
        hits: How often each rule matched.
        strings: Every string seen, decoded, for the text rules and the known values.
        bodies: Base64 bodies, decoded, to scan as files of their own.
        undecodable: How many bodies said they were base64 and were not.
    """

    hits: Counter[str] = field(default_factory=Counter)
    strings: list[str] = field(default_factory=list)
    bodies: list[bytes] = field(default_factory=list)
    undecodable: int = 0

    def walk(self, node: JsonValue) -> None:
        """Look at one JSON value and everything under it.

        Args:
            node: The parsed value.
        """
        if isinstance(node, str):
            self.strings.append(node)
        elif isinstance(node, list):
            for item in node:
                self.walk(item)
        elif isinstance(node, dict):
            self._walk_object(node)

    def _count(self, rule: str, value: JsonValue) -> None:
        """Count every leaf in a credential position that is not empty, redacted or a flag."""
        if isinstance(value, (dict, list)):
            for item in value.values() if isinstance(value, dict) else value:
                self._count(rule, item)
            return
        if isinstance(value, bool) or value is None:
            return
        if is_live(str(value)):
            self.hits[rule] += 1

    def _walk_object(self, node: dict[str, JsonValue]) -> None:
        """Look at one object by its keys and its shape."""
        for key, value in node.items():
            self.strings.append(key)
            self._member(key, value)
            self.walk(value)
        name = node.get("name")
        if isinstance(name, str) and names.is_credential_header(name):
            self._count("credential-header", node.get("value"))
        if isinstance(name, str) and names_gate_cookie(name):
            self._count("cloudfront-cookie", node.get("value"))
        kind = node.get("type")
        if isinstance(kind, str) and kind.lower() == "password":
            for key in names.SNAPSHOT_VALUE_KEYS:
                self._count("password-input", node.get(key))
        self._body(node)

    def _member(self, key: str, value: JsonValue) -> None:
        """Count what one member's key says about its value."""
        lowered = names.normalised(key)
        if names_gate_cookie(key):
            self._count("cloudfront-cookie", value)
        if isinstance(value, list) and (lowered == "cookies" or lowered in names.STORAGE_KEYS):
            rule = "cookie" if lowered == "cookies" else "web-storage"
            for item in value:
                if isinstance(item, dict):
                    self._count(rule, item.get("value"))
        elif isinstance(value, list) and lowered == "querystring":
            for item in value:
                if isinstance(item, dict) and names_credential_parameter(str(item.get("name"))):
                    self._count("credential-parameter", item.get("value"))
        elif isinstance(value, dict) and lowered == "headers":
            for name, item in value.items():
                if names.is_credential_header(name):
                    self._count("credential-header", item)
        elif names_credential(key):
            self._count("credential-field", value)

    def _body(self, node: dict[str, JsonValue]) -> None:
        """Take a request or response body out of its entry, by its MIME type and encoding."""
        text, mime = node.get("text"), node.get("mimeType")
        if not isinstance(text, str):
            return
        if node.get("encoding") == "base64":
            try:
                self.bodies.append(base64.b64decode(text, validate=True))
            except (binascii.Error, ValueError):
                self.undecodable += 1
        elif isinstance(mime, str) and names.FORM_MIME in mime.lower():
            for name, value in urllib.parse.parse_qsl(text):
                if names_credential_parameter(name):
                    self._count("credential-parameter", value)
