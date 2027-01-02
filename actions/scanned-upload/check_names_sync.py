"""Check that the copied credential names still match webbpulse's.

The copy must equal the source at the commit it records, or this fails. It is also compared
with the source on webbpulse's main branch, where a difference only warns, so a change there
does not break unrelated pull requests here.

Both are read over git, like the checkout this job starts with, and not from the raw file host,
whose outages failed unrelated pull requests. Git also verifies that the pinned read is that commit.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parent))

import credential_names as names  # noqa: E402

COPY: Final = Path(names.__file__)
SOURCE_URL: Final = f"https://github.com/{names.SOURCE_REPOSITORY}.git"
TIMEOUT_SECONDS: Final = 60
FETCH_ATTEMPTS: Final = 3
FETCH_BACKOFF_SECONDS: Final = 5.0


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


def git(repository: Path, *arguments: str) -> str:
    """Run git in a repository.

    Args:
        repository: The repository.
        *arguments: The git arguments.

    Returns:
        Standard output.
    """
    command = ["git", "-C", str(repository), *arguments]
    result = subprocess.run(command, check=True, capture_output=True, timeout=TIMEOUT_SECONDS)
    return result.stdout.decode("utf-8")


def fetch(ref: str, *, url: str = SOURCE_URL, sleep: Callable[[float], None] = time.sleep) -> str:
    """Read webbpulse's module over git, trying again after a failure.

    Args:
        ref: The commit or branch.
        url: The repository to read.
        sleep: Waits between attempts.

    Returns:
        Its source.

    Raises:
        subprocess.SubprocessError: When every attempt fails, or the ref has no such module.
    """
    with tempfile.TemporaryDirectory() as temporary:
        repository = Path(temporary)
        git(repository, "init", "--quiet", "--bare")
        for attempt in range(1, FETCH_ATTEMPTS + 1):
            try:
                git(repository, "fetch", "--quiet", "--depth=1", "--no-tags", url, ref)
                break
            except subprocess.SubprocessError:
                if attempt == FETCH_ATTEMPTS:
                    raise
                sleep(FETCH_BACKOFF_SECONDS * attempt)
        return git(repository, "show", f"FETCH_HEAD:{names.SOURCE_PATH}")


def main() -> int:
    """Compare the copy with the recorded commit and with main.

    Returns:
        1 when the copy differs from the recorded commit or that cannot be read, else 0.
    """
    copy = COPY.read_text(encoding="utf-8")
    try:
        changed = differences(copy, fetch(names.SOURCE_COMMIT))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"::error::Could not read {names.SOURCE_PATH} at {names.SOURCE_COMMIT}: {error}")
        return 1
    if changed:
        print(f"::error::credential_names.py differs from webbpulse at {names.SOURCE_COMMIT}: {', '.join(changed)}")
        return 1
    try:
        drifted = differences(copy, fetch("main"))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"::warning::Could not compare credential_names.py with webbpulse main: {error}")
        return 0
    if drifted:
        print(f"::warning::webbpulse main has changed {', '.join(drifted)}; copy it and move SOURCE_COMMIT.")
    print(f"credential_names.py matches webbpulse at {names.SOURCE_COMMIT}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
