"""Check that the copied credential names still match webbpulse's.

The copy must equal the source at the commit it records, or this fails. It is also compared
with the source on webbpulse's main branch, where a difference only warns, so a change there
does not break unrelated pull requests here.
"""

from __future__ import annotations

import ast
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parent))

import credential_names as names  # noqa: E402

COPY: Final = Path(names.__file__)
TIMEOUT_SECONDS: Final = 30


def definitions(source: str) -> dict[str, str]:
    """Each shared definition in a module, in a form that ignores layout.

    Args:
        source: The module's source.

    Returns:
        The syntax tree of each definition as text, by name.
    """
    found: dict[str, str] = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef):
            name = node.name
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
        else:
            continue
        if name in names.SHARED_DEFINITIONS:
            found[name] = ast.dump(node)
    return found


def differences(copy: str, source: str) -> list[str]:
    """The shared definitions that are missing from either module or differ.

    Args:
        copy: The source of the copy.
        source: The source of webbpulse's module.

    Returns:
        The names, in the order they are declared shared.
    """
    ours, theirs = definitions(copy), definitions(source)
    return [name for name in names.SHARED_DEFINITIONS if name not in ours or ours[name] != theirs.get(name)]


def fetch(ref: str) -> str:
    """Download webbpulse's module.

    Args:
        ref: The commit or branch.

    Returns:
        Its source.
    """
    url = f"https://raw.githubusercontent.com/{names.SOURCE_REPOSITORY}/{ref}/{names.SOURCE_PATH}"
    with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
        return str(response.read().decode("utf-8"))


def main() -> int:
    """Compare the copy with the recorded commit and with main.

    Returns:
        1 when the copy differs from the recorded commit or that cannot be read, else 0.
    """
    copy = COPY.read_text(encoding="utf-8")
    try:
        changed = differences(copy, fetch(names.SOURCE_COMMIT))
    except (urllib.error.URLError, TimeoutError) as error:
        print(f"::error::Could not read {names.SOURCE_PATH} at {names.SOURCE_COMMIT}: {error}")
        return 1
    if changed:
        print(f"::error::credential_names.py differs from webbpulse at {names.SOURCE_COMMIT}: {', '.join(changed)}")
        return 1
    try:
        drifted = differences(copy, fetch("main"))
    except (urllib.error.URLError, TimeoutError) as error:
        print(f"::warning::Could not compare credential_names.py with webbpulse main: {error}")
        return 0
    if drifted:
        print(f"::warning::webbpulse main has changed {', '.join(drifted)}; copy it and move SOURCE_COMMIT.")
    print(f"credential_names.py matches webbpulse at {names.SOURCE_COMMIT}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
