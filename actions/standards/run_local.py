"""Run the Standards checker against a local checkout, the way the action runs it.

`python -I path/to/.github/actions/standards/run_local.py [REPO] [--pin REF]` builds a
throwaway virtual environment from the hashed `requirements.txt`, then runs
`standards.py` over REPO with the defaults of `actions/standards/action.yml`: the
`.github/standards.toml` allowlist, the `templates/tflint.hcl` preset and no pull
request event, so only the tree rules run. With `--pin`, the checker comes from that
ref of the `.github` checkout this script lives in instead of the working tree.
"""

from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import venv
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

TOOLING_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_ALLOWLIST = ".github/standards.toml"
STANDARDS_DIRECTORY = Path("actions/standards")
TFLINT_PRESET = Path("templates/tflint.hcl")
ARCHIVED_PATHS = ("actions", "templates")
EVENT_VARIABLES = ("GITHUB_EVENT_NAME", "GITHUB_EVENT_PATH")


@dataclass(frozen=True)
class LocalOptions:
    """The local run's command line.

    Attributes:
        repo: The repository to check.
        pin: The `.github` ref whose checker runs, or None for the working tree.
        allowlist: The standards file, relative to the repository root.
        tooling_root: The `.github` checkout that holds the checker.

    """

    repo: Path
    pin: str | None
    allowlist: str
    tooling_root: Path


def parse_arguments(argv: Sequence[str] | None) -> LocalOptions:
    """Parse the command line.

    Args:
        argv: Command line arguments; defaults to `sys.argv[1:]`.

    Returns:
        The options, defaulting to the current directory, the working tree's checker
        and the action's allowlist.

    """
    parser = argparse.ArgumentParser(
        description="Run the WebbPulse Standards checker over a local checkout."
    )
    parser.add_argument(
        "repo",
        nargs="?",
        type=Path,
        default=Path.cwd(),
        help="Repository to check; defaults to the current directory.",
    )
    parser.add_argument(
        "--pin",
        default=None,
        help="Ref or SHA of WebbPulse/.github whose checker runs; fetched from "
        "origin when it is not local. Defaults to this checkout's working tree.",
    )
    parser.add_argument(
        "--allowlist",
        default=DEFAULT_ALLOWLIST,
        help="Standards file relative to the repository root; default "
        f"{DEFAULT_ALLOWLIST}.",
    )
    arguments = parser.parse_args(argv)
    return LocalOptions(
        repo=Path(arguments.repo).resolve(),
        pin=arguments.pin,
        allowlist=arguments.allowlist,
        tooling_root=TOOLING_ROOT,
    )


def checker_command(python: Path, tooling: Path, options: LocalOptions) -> list[str]:
    """Build the `standards.py` invocation the action makes.

    Args:
        python: The virtual environment's interpreter.
        tooling: The `.github` tree whose checker runs.
        options: The local run's options.

    Returns:
        The command line.

    """
    return [
        str(python),
        "-E",
        str(tooling / STANDARDS_DIRECTORY / "standards.py"),
        "--repo-root",
        str(options.repo),
        "--allowlist",
        options.allowlist,
        "--tflint-preset",
        str(tooling / TFLINT_PRESET),
        "--event-name",
        "",
    ]


def checker_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """Drop the event variables so the pull request rules stay off.

    Args:
        environ: The caller's environment.

    Returns:
        The environment without `GITHUB_EVENT_NAME` and `GITHUB_EVENT_PATH`.

    """
    return {key: value for key, value in environ.items() if key not in EVENT_VARIABLES}


def git(root: Path, *arguments: str) -> bytes:
    """Run git in a checkout.

    Args:
        root: The checkout.
        *arguments: The git arguments.

    Returns:
        Standard output.

    Raises:
        subprocess.CalledProcessError: When git fails.

    """
    return subprocess.run(
        ["git", "-C", str(root), *arguments], check=True, capture_output=True
    ).stdout


def resolve_pin(root: Path, pin: str) -> str:
    """Find the commit a ref names, fetching it from origin when it is not local.

    Args:
        root: The `.github` checkout.
        pin: A branch, tag or SHA.

    Returns:
        The commit SHA.

    """
    try:
        return git(root, "rev-parse", "--verify", f"{pin}^{{commit}}").decode().strip()
    except subprocess.CalledProcessError:
        git(root, "fetch", "--quiet", "origin", pin)
        return (
            git(root, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
        )


def export_tooling(root: Path, commit: str, destination: Path) -> Path:
    """Write the checker's files at a commit into a directory.

    Args:
        root: The `.github` checkout.
        commit: The commit to export.
        destination: An empty directory.

    Returns:
        The exported tree.

    """
    archive = git(root, "archive", "--format=tar", commit, *ARCHIVED_PATHS)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(destination, filter="data")
    return destination


def build_environment(tooling: Path, destination: Path) -> Path:
    """Create a virtual environment holding the checker's hashed dependencies.

    Args:
        tooling: The `.github` tree whose requirements install.
        destination: Where the environment goes.

    Returns:
        The environment's interpreter.

    """
    venv.EnvBuilder(with_pip=True).create(destination)
    bin_directory = "Scripts" if os.name == "nt" else "bin"
    python = (
        destination / bin_directory / ("python.exe" if os.name == "nt" else "python")
    )
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--quiet",
            "--require-hashes",
            "-r",
            str(tooling / STANDARDS_DIRECTORY / "requirements.txt"),
        ],
        check=True,
    )
    return python


def main(argv: Sequence[str] | None = None) -> int:
    """Check a local repository with the Standards checker.

    Args:
        argv: Command line arguments; defaults to `sys.argv[1:]`.

    Returns:
        The checker's exit status: 0 when nothing was found, 1 otherwise.

    """
    options = parse_arguments(argv)
    with tempfile.TemporaryDirectory(prefix="standards-local-") as scratch:
        workspace = Path(scratch)
        tooling = options.tooling_root
        if options.pin is not None:
            commit = resolve_pin(options.tooling_root, options.pin)
            tooling = export_tooling(
                options.tooling_root, commit, workspace / "tooling"
            )
        python = build_environment(tooling, workspace / "venv")
        return subprocess.run(
            checker_command(python, tooling, options),
            check=False,
            cwd=options.repo,
            env=checker_environment(os.environ),
        ).returncode


if __name__ == "__main__":
    sys.exit(main())
