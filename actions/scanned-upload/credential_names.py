"""Which field and header names carry a credential, copied from webbpulse's trace scrubber.

`webbpulse.e2e.trace_scrub` decides what the trace scrubber replaces, and this copy decides
what the upload scan refuses, so both have to agree. The jobs that upload often have no
CodeArtifact login, so the definitions are copied instead of installed. `check_names_sync.py`
compares every definition in `SHARED_DEFINITIONS` with `SOURCE_PATH` at `SOURCE_COMMIT` in CI.
Change them in webbpulse first, then copy them here and move the commit.
"""

from __future__ import annotations

import re
from typing import Final

SOURCE_REPOSITORY: Final = "WebbPulse/webbpulse-python"
SOURCE_PATH: Final = "src/webbpulse/e2e/trace_scrub.py"
SOURCE_COMMIT: Final = "92f22e8f198d5cd4d14dadeb67f3011cc9c12c74"
SHARED_DEFINITIONS: Final = (
    "SCRUB_MARKER",
    "CREDENTIAL_HEADERS",
    "_HEADER_HINT",
    "_CREDENTIAL_KEYS",
    "_CREDENTIAL_SUFFIXES",
    "_STORAGE_KEYS",
    "_SNAPSHOT_VALUE_KEYS",
    "_JSON_LINES_SUFFIXES",
    "_JSON_SUFFIXES",
    "_FORM_MIME",
    "_NON_ALNUM",
    "_QUERY_CREDENTIAL_KEYS",
    "_PAIRED_WITH_CODE",
    "_normalised",
    "is_credential_key",
    "is_credential_query_param",
    "is_credential_header",
)

SCRUB_MARKER: Final = "[redacted]"
CREDENTIAL_HEADERS: Final = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-origin-verify", "x-api-key"}
)
_HEADER_HINT: Final = re.compile(r"token|secret|auth|session|api-?key|signature|verify|password|credential", re.I)
_CREDENTIAL_KEYS: Final = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "passcode",
        "secret",
        "token",
        "authorization",
        "cookie",
        "setcookie",
        "apikey",
        "devicecode",
        "usercode",
        "jwt",
        "credential",
        "credentials",
        "sessionid",
        "privatekey",
        "signature",
        "otp",
    }
)
_CREDENTIAL_SUFFIXES: Final = ("token", "secret", "password", "passwd", "apikey", "cookie")
_STORAGE_KEYS: Final = frozenset({"localstorage", "sessionstorage"})
_SNAPSHOT_VALUE_KEYS: Final = ("value", "__playwright_value_")
_JSON_LINES_SUFFIXES: Final = (".trace", ".network")
_JSON_SUFFIXES: Final = (".json", ".stacks")
_FORM_MIME: Final = "application/x-www-form-urlencoded"
_NON_ALNUM: Final = re.compile(r"[^a-z0-9]")
_QUERY_CREDENTIAL_KEYS: Final = frozenset(
    {"code", "codeverifier", "key", "sig", "signature", "xamzsignature", "xamzcredential"}
)
_PAIRED_WITH_CODE: Final = "state"


def _normalised(name: str) -> str:
    """A key or header name lowercased with everything but letters and digits removed."""
    return _NON_ALNUM.sub("", name.lower())


def is_credential_key(name: str) -> bool:
    """Whether a JSON field, query or form parameter of this name carries a credential.

    Args:
        name: The key, in any case and with any separators, such as `refresh_token`.

    Returns:
        True for a credential name such as `password`, `token` or `client_secret`, and any
        name ending in token, secret, password, apikey or cookie.
    """
    key = _normalised(name)
    return key in _CREDENTIAL_KEYS or key.endswith(_CREDENTIAL_SUFFIXES)


def is_credential_query_param(name: str, *, beside_code: bool = False) -> bool:
    """Whether a URL query, fragment or form parameter of this name carries a credential.

    Args:
        name: The decoded parameter name, in any case, such as `X-Amz-Signature`.
        beside_code: Whether the same query also carries a `code`, which makes `state` part
            of an OAuth callback's credential.

    Returns:
        True for every name `is_credential_key` accepts, for `code`, `code_verifier`, `key`,
        `sig`, `signature`, `X-Amz-Signature` and `X-Amz-Credential`, and for `state` beside
        a `code`.
    """
    key = _normalised(name)
    if beside_code and key == _PAIRED_WITH_CODE:
        return True
    return key in _QUERY_CREDENTIAL_KEYS or is_credential_key(name)


def is_credential_header(name: str) -> bool:
    """Whether an HTTP header of this name carries a credential.

    Args:
        name: The header name, in any case.

    Returns:
        True for the named credential headers and any whose name says it holds one. An
        HTTP/2 pseudo-header such as `:authority` never is: it names the host, and scrubbing
        it would blank the host across the whole trace.
    """
    lowered = name.strip().lower()
    if lowered.startswith(":"):
        return False
    return lowered in CREDENTIAL_HEADERS or bool(_HEADER_HINT.search(lowered)) or is_credential_key(lowered)


normalised = _normalised
STORAGE_KEYS: Final = _STORAGE_KEYS
SNAPSHOT_VALUE_KEYS: Final = _SNAPSHOT_VALUE_KEYS
JSON_LINES_SUFFIXES: Final = _JSON_LINES_SUFFIXES
JSON_SUFFIXES: Final = _JSON_SUFFIXES
FORM_MIME: Final = _FORM_MIME
