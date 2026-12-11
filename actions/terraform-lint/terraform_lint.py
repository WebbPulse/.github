"""Run terraform fmt, validate, test and tflint over a repository's Terraform.

Four gates run over every listed directory, and a fifth when the caller opts in, each
to completion so one run reports every finding:

* `terraform fmt -check -recursive -diff`.
* `tflint`, with the caller's config, the directory's own `.tflint.hcl`, or the org
  preset, in that order of preference. Each distinct config is initialised once, and
  a `tflint --init` that fails on a network error, such as a 5xx from the Sigstore TUF
  repository that verifies the plugin's signature, is retried like `terraform init`. A
  directory linted with any config other than the preset is linted with the preset
  as well, so a local config can add rules but not drop them. Module directories are
  also held to `terraform_standard_module_structure`.
* `tflint-disables`: every `tflint-ignore` annotation in the directory's `.tf` files,
  and every `rule` or `plugin` block a non-preset config sets to `enabled = false`,
  needs an unexpired `[[allow]]` entry in the TOML allowlist naming the rule, a path
  glob, a ticket and an expiry date. An invalid or expired entry fails the gate too.
  An allowlisted config disable of a terraform or aws rule is passed to the preset run
  as `--disable-rule`.
* `terraform init` then `terraform validate`. Init runs with `-backend=false` unless
  the caller opts in for root directories, and with `-lockfile=readonly` wherever a
  `.terraform.lock.hcl` exists. Providers go through `TF_PLUGIN_CACHE_DIR`, and an init
  that fails on a registry or network error is retried after 10 then 30 seconds, so
  three attempts in all. An init that fails for any other reason is not retried.
* `test`, only with `--run-tests true`: `terraform test` after init and a passing
  validate, in each directory holding a `*.tftest.hcl` or `*.tftest.json` file or a
  `tests/` directory. Other directories are skipped. Init never has backend
  credentials for it, so tests must use mock providers or `command = plan`.

Terraform asks the registry for a provider's versions even when the locked version is
already in the plugin cache, so a locked public provider whose cached copy matches one
of the lock file's `h1:` hashes is served from the cache as a filesystem mirror and
init does not contact its registry at all.

The private registry at terraform.webbpulse.com needs a token, so before init the
script can repoint registry module sources at the public git repository at the
newest tag the version constraint allows, or at this checkout, and can install
private providers from their public GitHub release into a filesystem mirror after
checking each archive against the lock file's `zh:` hashes. Rewritten files are
restored once validate finishes.

The exit status is 0 when every gate passed, 1 when any failed and 2 for a usage
error. The failed gates are written to `$GITHUB_OUTPUT` as `failed-gates`, and every
failure is listed in the step summary.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import fnmatch
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

Gate = Literal["fmt", "validate", "test", "tflint", "tflint-disables"]
RegistryMode = Literal["git", "checkout", "none"]

GATES: tuple[Gate, ...] = ("fmt", "validate", "test", "tflint", "tflint-disables")
DEFAULT_ALLOWLIST = ".github/terraform-lint.toml"
MODULE_STRUCTURE_RULE = "terraform_standard_module_structure"
PRESET_RULE_PREFIXES: tuple[str, ...] = ("terraform_", "aws_")
TICKET = re.compile(r"[A-Z][A-Z0-9]*-\d+")
ALLOWABLE_RULE = re.compile(r"(?:plugin:)?[A-Za-z0-9_-]+")
IGNORE_ANNOTATION = re.compile(
    r"(?:#|//|/\*)[ \t]*tflint-ignore(?:-file)?:[ \t]*"
    r"(?P<rules>[A-Za-z0-9_-]+(?:[ \t]*,[ \t]*[A-Za-z0-9_-]+)*)"
)
CONFIG_BLOCK = re.compile(
    r'^[ \t]*(?P<kind>rule|plugin)[ \t]+"(?P<name>[^"]+)"[ \t]*\{', re.MULTILINE
)
DISABLED_LINE = re.compile(r"^[ \t]*enabled[ \t]*=[ \t]*false\b", re.MULTILINE)
REGISTRY_HOST = "terraform.webbpulse.com"
GLOB_CHARACTERS = frozenset("*?[")
MODULE_BLOCK = re.compile(r'^[ \t]*module[ \t]+"[^"]*"[ \t]*\{', re.MULTILINE)
SOURCE_LINE = re.compile(
    r'^(?P<indent>[ \t]*)source(?P<pad>[ \t]*)=[ \t]*"'
    + re.escape(REGISTRY_HOST)
    + r'/(?P<namespace>[^/"]+)/(?P<name>[^/"]+)/(?P<provider>[^/"]+)'
    + r'(?://(?P<subdir>[^"?]*))?"[ \t]*$',
    re.MULTILINE,
)
VERSION_LINE = re.compile(
    r'^[ \t]*version[ \t]*=[ \t]*"(?P<constraint>[^"]*)"[ \t]*\n?', re.MULTILINE
)
REMAINING_REGISTRY_SOURCE = re.compile(
    r'source\s*=\s*"' + re.escape(REGISTRY_HOST) + r"/[^\"]*\""
)
LOCK_PROVIDER = re.compile(
    r'^provider[ \t]+"'
    + re.escape(REGISTRY_HOST)
    + r'/(?P<namespace>[^/"]+)/(?P<type>[^/"]+)"[ \t]*\{'
    r"(?P<body>.*?)^\}",
    re.MULTILINE | re.DOTALL,
)
LOCK_ANY_PROVIDER = re.compile(
    r'^provider[ \t]+"(?P<address>[^"/]+/[^"/]+/[^"/]+)"[ \t]*\{(?P<body>.*?)^\}',
    re.MULTILINE | re.DOTALL,
)
LOCK_DIRECTORY_HASH = re.compile(r'"(?P<hash>h1:[A-Za-z0-9+/=]+)"')
LOCK_VERSION = re.compile(r'^\s*version\s*=\s*"(?P<version>[^"]+)"', re.MULTILINE)
LOCK_ZIP_HASH = re.compile(r'"zh:(?P<digest>[0-9a-f]{64})"')
VERSION_TEXT = re.compile(
    r"^v?(?P<core>\d+(?:\.\d+){0,2})(?:-(?P<pre>[0-9A-Za-z.-]+))?$"
)
CONSTRAINT_TERM = re.compile(r"^(?P<operator>~>|>=|<=|!=|>|<|=)?\s*(?P<version>\S+)$")
INIT_BACKOFF_SECONDS: tuple[float, ...] = (10.0, 30.0)
TRANSIENT_INIT_ERROR = re.compile(
    r"request failed after \d+ attempts"
    r"|could not connect to"
    r"|connection (?:refused|reset|timed out)"
    r"|no such host"
    r"|could not resolve host"
    r"|temporary failure in name resolution"
    r"|i/o timeout"
    r"|tls handshake timeout"
    r"|context deadline exceeded"
    r"|client\.timeout exceeded"
    r"|unexpected eof"
    r"|too many requests"
    r"|internal server error"
    r"|bad gateway"
    r"|service unavailable"
    r"|gateway timeout"
    r"|http status code:? ?(?:429|5\d\d)\b",
    re.IGNORECASE,
)


class UsageError(Exception):
    """The caller's inputs cannot be acted on."""


class SetupError(Exception):
    """A directory could not be prepared for init: a source would not resolve."""


@dataclass(frozen=True, order=True)
class Version:
    """A release version, ordered by its numeric core then by prerelease.

    Attributes:
        core: Major, minor and patch, with missing parts as zero.
        prerelease: The prerelease label, or an empty string for a release.
    """

    core: tuple[int, int, int]
    prerelease: str

    @classmethod
    def parse(cls, text: str) -> Version | None:
        """Parse `1.2.3`, `v1.2`, `1.2.3-rc.1` and similar.

        Args:
            text: The version text, with or without a leading `v`.

        Returns:
            The version, or None when the text is not one.
        """
        match = VERSION_TEXT.match(text.strip())
        if match is None:
            return None
        parts = [int(part) for part in match.group("core").split(".")]
        parts.extend([0] * (3 - len(parts)))
        return cls((parts[0], parts[1], parts[2]), match.group("pre") or "")

    def render(self) -> str:
        """Format the version as `MAJOR.MINOR.PATCH[-PRERELEASE]`.

        Returns:
            The version text without a leading `v`.
        """
        text = ".".join(str(part) for part in self.core)
        return f"{text}-{self.prerelease}" if self.prerelease else text


def satisfies(version: Version, constraint: str) -> bool:
    """Say whether a version meets a Terraform version constraint.

    A prerelease only meets a constraint that names it exactly, as in Terraform.

    Args:
        version: The candidate version.
        constraint: Comma separated terms such as `~> 2.45` or `>= 1.0, < 2.0`.

    Returns:
        True when every term holds.

    Raises:
        UsageError: When a term cannot be parsed.
    """
    terms = [term.strip() for term in constraint.split(",") if term.strip()]
    if not terms:
        return not version.prerelease
    exact = False
    for term in terms:
        match = CONSTRAINT_TERM.match(term)
        bound = Version.parse(match.group("version")) if match else None
        if match is None or bound is None:
            message = f'cannot parse the version constraint "{constraint}"'
            raise UsageError(message)
        operator = match.group("operator") or "="
        exact = exact or (operator == "=" and version == bound)
        precision = match.group("version").lstrip("v").split("-", 1)[0].count(".") + 1
        if not term_holds(version, operator, bound, precision):
            return False
    return exact or not version.prerelease


def term_holds(version: Version, operator: str, bound: Version, precision: int) -> bool:
    """Evaluate one constraint term.

    Args:
        version: The candidate version.
        operator: One of `=`, `!=`, `>`, `>=`, `<`, `<=` or `~>`.
        bound: The term's version.
        precision: How many version parts the term wrote, which sets the `~>` range.

    Returns:
        True when the term holds.
    """
    if operator == "~>":
        bump = max(precision - 2, 0)
        upper = list(bound.core)
        upper[bump] += 1
        upper[bump + 1 :] = [0] * (2 - bump)
        return bound <= version and version.core < (upper[0], upper[1], upper[2])
    comparisons: dict[str, Callable[[Version, Version], bool]] = {
        "=": lambda left, right: left == right,
        "!=": lambda left, right: left != right,
        ">": lambda left, right: left > right,
        ">=": lambda left, right: left >= right,
        "<": lambda left, right: left < right,
        "<=": lambda left, right: left <= right,
    }
    return comparisons[operator](version, bound)


def newest_satisfying(tags: Iterable[str], constraint: str) -> str | None:
    """Pick the newest tag that meets a constraint.

    Args:
        tags: Tag names such as `v2.54.0`.
        constraint: A Terraform version constraint.

    Returns:
        The tag name, or None when no tag meets the constraint.
    """
    candidates = [
        (version, tag)
        for tag in tags
        if (version := Version.parse(tag)) is not None
        and satisfies(version, constraint)
    ]
    return max(candidates)[1] if candidates else None


@dataclass
class Report:
    """The result of every gate over every directory.

    Attributes:
        annotate: Print GitHub Actions annotations instead of plain lines.
        failures: Each failed gate with the directory it failed in, in order.
        messages: Each failure as `gate: directory: message`, in order.
        tested: The directories `terraform test` ran in, relative to the root.
    """

    annotate: bool
    failures: list[tuple[Gate, str]] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    tested: set[str] = field(default_factory=set)

    def fail(self, gate: Gate, directory: str, message: str) -> None:
        """Record and print one failed gate.

        Args:
            gate: The gate that failed.
            directory: The directory it failed in, relative to the repository root.
            message: What failed.
        """
        self.failures.append((gate, directory))
        self.messages.append(f"{gate}: {directory}: {message}")
        if self.annotate:
            print(f"::error title=terraform-lint {gate}::{directory}: {message}")
        else:
            print(f"error: {gate}: {directory}: {message}")

    def failed_gates(self) -> list[Gate]:
        """List the gates that failed anywhere, in gate order.

        Returns:
            Each failed gate once.
        """
        failed = {gate for gate, _ in self.failures}
        return [gate for gate in GATES if gate in failed]


@dataclass(frozen=True)
class Settings:
    """Everything the gates need besides the directory list.

    Attributes:
        root: The repository root.
        tflint_config: The caller's tflint config, or None to choose per directory.
        default_tflint_config: The org preset used when nothing else applies.
        init_backend: Initialise root directories with their backend.
        registry_modules: How to repoint private registry module sources before init.
        mirror_private_providers: Install private providers from GitHub releases.
        git_base: The base URL that `<namespace>/terraform-<provider>-<name>.git` joins.
        release_base: The base URL that provider release downloads join.
        environment: The environment every terraform and tflint command runs with.
        init_backoff: Seconds to wait before each retry of a `terraform init` or
            `tflint --init` that failed on a registry or network error; one more
            attempt than there are delays.
        allowlist: The tflint disable allowlist, relative to the repository root.
        today: The date allowlist expiry is judged against.
        run_tests: Run `terraform test` in directories that hold tests.
    """

    root: Path
    tflint_config: Path | None
    default_tflint_config: Path
    init_backend: bool
    registry_modules: RegistryMode
    mirror_private_providers: bool
    git_base: str
    release_base: str
    environment: dict[str, str]
    init_backoff: tuple[float, ...] = INIT_BACKOFF_SECONDS
    allowlist: str = DEFAULT_ALLOWLIST
    today: datetime.date = field(
        default_factory=lambda: datetime.datetime.now(tz=datetime.UTC).date()
    )
    run_tests: bool = False


def relative(root: Path, directory: Path) -> str:
    """Name a directory relative to the repository root.

    Args:
        root: The repository root.
        directory: A directory under it.

    Returns:
        The POSIX relative path, `.` for the root itself.
    """
    return directory.relative_to(root).as_posix() or "."


def is_hidden(root: Path, path: Path) -> bool:
    """Say whether any part of a path below the root starts with a dot.

    Args:
        root: The repository root.
        path: A path under it.

    Returns:
        True for `.terraform`, `.git`, `.claude` and every other dot directory.
    """
    return any(part.startswith(".") for part in path.relative_to(root).parts)


def has_terraform(directory: Path) -> bool:
    """Say whether a directory directly holds a `.tf` file.

    Args:
        directory: The directory to look in.

    Returns:
        True when it holds at least one `.tf` file.
    """
    return any(directory.glob("*.tf"))


def has_tests(directory: Path) -> bool:
    """Say whether `terraform test` has anything to run in a directory.

    Args:
        directory: The directory to look in.

    Returns:
        True when it holds a `*.tftest.hcl` or `*.tftest.json` file or a `tests/`
        directory.
    """
    return (
        any(directory.glob("*.tftest.hcl"))
        or any(directory.glob("*.tftest.json"))
        or (directory / "tests").is_dir()
    )


def expand_directories(patterns: str, root: Path) -> list[Path]:
    """Expand a whitespace separated list of directories and globs under the root.

    A literal directory must exist and hold `.tf` files. A glob keeps only the
    matches that hold `.tf` files and drops anything under a dot directory.

    Args:
        patterns: Directories or globs relative to the root, separated by whitespace.
        root: The repository root.

    Returns:
        The directories, resolved, de-duplicated and in the order first listed.

    Raises:
        UsageError: When a literal directory is missing, escapes the root or has no
            `.tf` files, or a glob matches nothing.
    """
    found: list[Path] = []
    for pattern in patterns.split():
        if GLOB_CHARACTERS.isdisjoint(pattern):
            directory = (root / pattern).resolve()
            if not directory.is_relative_to(root):
                message = f"{pattern} is outside the repository"
                raise UsageError(message)
            if not directory.is_dir() or not has_terraform(directory):
                message = f"{pattern} is not a directory holding .tf files"
                raise UsageError(message)
            matches = [directory]
        else:
            matches = sorted(
                path.resolve()
                for path in root.glob(pattern)
                if path.is_dir()
                and not is_hidden(root, path.resolve())
                and has_terraform(path)
            )
            if not matches:
                message = f"{pattern} matched no directory holding .tf files"
                raise UsageError(message)
        found.extend(path for path in matches if path not in found)
    return found


def run(
    command: Sequence[str], cwd: Path, environment: dict[str, str]
) -> tuple[int, str]:
    """Run a command inside a collapsed log group and return its status and output.

    Args:
        command: The program and its arguments.
        cwd: The working directory.
        environment: The full environment.

    Returns:
        The exit status and the combined stdout and stderr.
    """
    print(f"::group::{' '.join(command)} ({cwd})")
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    output = completed.stdout + completed.stderr
    print(output, end="" if output.endswith("\n") or not output else "\n")
    print("::endgroup::")
    return completed.returncode, output


def is_transient_init_failure(output: str) -> bool:
    """Say whether a failed init's output shows a registry or network error.

    Args:
        output: The combined output of the failed `terraform init` or `tflint --init`.

    Returns:
        True when a retry could succeed, False for configuration and other errors.
    """
    return TRANSIENT_INIT_ERROR.search(output) is not None


def init_with_retry(
    command: Sequence[str],
    directory: Path,
    environment: dict[str, str],
    backoff: Sequence[float],
) -> tuple[int, str]:
    """Run an init command, retrying only when it fails on a registry or network error.

    Used for `terraform init` and `tflint --init`. A failure the output does not show
    as transient, such as a plugin signature or checksum that does not verify, is
    returned after the first attempt, and every attempt verifies in full.

    Args:
        command: The init command, `terraform init` or `tflint --init` with flags.
        directory: The directory to run it in.
        environment: The full environment.
        backoff: Seconds to wait before each retry; one more attempt than delays.

    Returns:
        The exit status and output of the last attempt.
    """
    delays: list[float | None] = [*backoff, None]
    status, output = 0, ""
    for attempt, delay in enumerate(delays, start=1):
        status, output = run(command, directory, environment)
        if status == 0 or delay is None or not is_transient_init_failure(output):
            break
        print(
            f"{' '.join(command[:2])} attempt {attempt} of {len(delays)} hit a "
            f"registry or network error; retrying in {delay:g}s"
        )
        time.sleep(delay)
    return status, output


def last_line(output: str) -> str:
    """Pick the most telling line of a command's output for an annotation.

    Args:
        output: The command's combined output.

    Returns:
        The first line mentioning an error, else the last non-empty line.
    """
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    errors = [line for line in lines if "Error" in line or "error" in line]
    return (errors or lines or ["no output"])[0 if errors else -1]


def list_tags(repository_url: str, cache: dict[str, list[str]]) -> list[str]:
    """List a git repository's tags with `git ls-remote`.

    Args:
        repository_url: The repository's clone URL.
        cache: Tags already listed, by URL, filled in by this call.

    Returns:
        The tag names.

    Raises:
        SetupError: When the repository cannot be listed.
    """
    if repository_url not in cache:
        completed = subprocess.run(
            ["git", "ls-remote", "--tags", "--refs", repository_url],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            message = (
                f"cannot list the tags of {repository_url}: {completed.stderr.strip()}"
            )
            raise SetupError(message)
        cache[repository_url] = [
            line.split("refs/tags/", 1)[1]
            for line in completed.stdout.splitlines()
            if "refs/tags/" in line
        ]
    return cache[repository_url]


def module_block_spans(text: str) -> list[tuple[int, int]]:
    """Find the character span of every top-level `module` block.

    Args:
        text: A `.tf` file's contents.

    Returns:
        Start and end offsets, the end just past the closing brace.
    """
    return block_spans(text, MODULE_BLOCK)


def block_spans(text: str, header: re.Pattern[str]) -> list[tuple[int, int]]:
    """Find the character span of every block whose header matches a pattern.

    Args:
        text: An HCL file's contents.
        header: A pattern matching a block header up to and including its `{`.

    Returns:
        Start and end offsets, the end just past the closing brace.
    """
    spans: list[tuple[int, int]] = []
    for match in header.finditer(text):
        depth = 0
        in_string = False
        index = match.end() - 1
        while index < len(text):
            character = text[index]
            if in_string:
                if character == "\\":
                    index += 1
                elif character == '"':
                    in_string = False
            elif character == '"':
                in_string = True
            elif character == "{":
                depth += 1
            elif character == "}":
                depth -= 1
                if depth == 0:
                    spans.append((match.start(), index + 1))
                    break
            index += 1
    return spans


def rewrite_module_sources(
    text: str,
    file_directory: Path,
    settings: Settings,
    tag_cache: dict[str, list[str]],
) -> str:
    """Repoint every private registry module source in one file.

    Args:
        text: The file's contents.
        file_directory: The directory holding the file.
        settings: Which mode to rewrite in, and where.
        tag_cache: Tags already listed, by repository URL.

    Returns:
        The rewritten contents.

    Raises:
        SetupError: When a source cannot be repointed.
    """
    pieces: list[str] = []
    cursor = 0
    for start, end in module_block_spans(text):
        block = text[start:end]
        source = SOURCE_LINE.search(block)
        if source is None:
            continue
        version = VERSION_LINE.search(block)
        subdir = source.group("subdir") or ""
        if settings.registry_modules == "checkout":
            target = os.path.relpath(settings.root / subdir, file_directory)
            new_source = target if target.startswith("..") else f"./{target}"
        else:
            if version is None:
                written = source.group(0).strip()
                message = f"module source {written} has no version to resolve to a tag"
                raise SetupError(message)
            repository = (
                f"{settings.git_base}/{source.group('namespace')}/"
                f"terraform-{source.group('provider')}-{source.group('name')}.git"
            )
            tag = newest_satisfying(
                list_tags(repository, tag_cache), version.group("constraint")
            )
            if tag is None:
                message = (
                    f'no tag of {repository} satisfies "{version.group("constraint")}"'
                )
                raise SetupError(message)
            path = f"//{subdir}" if subdir else ""
            new_source = f"git::{repository}{path}?ref={tag}"
        replaced = (
            f'{source.group("indent")}source{source.group("pad")}= "{new_source}"'
        )
        block = block[: source.start()] + replaced + block[source.end() :]
        if version is not None:
            block = VERSION_LINE.sub("", block, count=1)
        pieces.append(text[cursor:start] + block)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def terraform_files(root: Path, directory: Path) -> list[Path]:
    """List the `.tf` files under a directory, skipping dot directories.

    Args:
        root: The repository root.
        directory: The directory to walk.

    Returns:
        The files, sorted.
    """
    return sorted(path for path in directory.rglob("*.tf") if not is_hidden(root, path))


def repoint_modules(
    directory: Path,
    settings: Settings,
    tag_cache: dict[str, list[str]],
) -> dict[Path, str]:
    """Rewrite registry module sources under a directory in place.

    Args:
        directory: The directory about to be initialised.
        settings: Which mode to rewrite in.
        tag_cache: Tags already listed, by repository URL.

    Returns:
        The original contents of every file changed, so the caller can restore them.

    Raises:
        SetupError: When a source cannot be repointed or a registry source remains.
    """
    originals: dict[Path, str] = {}
    if settings.registry_modules == "none":
        return originals
    for path in terraform_files(settings.root, directory):
        text = path.read_text(encoding="utf-8")
        try:
            rewritten = rewrite_module_sources(text, path.parent, settings, tag_cache)
        except SetupError:
            restore(originals)
            raise
        if rewritten != text:
            originals[path] = text
            path.write_text(rewritten, encoding="utf-8")
        if any(
            REMAINING_REGISTRY_SOURCE.search(rewritten[start:end])
            for start, end in module_block_spans(rewritten)
        ):
            restore(originals)
            name = relative(settings.root, path)
            message = f"{name} has a registry module source that was not rewritten"
            raise SetupError(message)
    return originals


def restore(originals: dict[Path, str]) -> None:
    """Write back the original contents of rewritten files.

    Args:
        originals: Each rewritten file and its original contents.
    """
    for path, text in originals.items():
        path.write_text(text, encoding="utf-8")


def terraform_platform(environment: dict[str, str]) -> str:
    """Ask terraform which platform it runs on.

    Args:
        environment: The environment terraform runs with.

    Returns:
        The platform, such as `linux_amd64`.

    Raises:
        SetupError: When terraform does not say.
    """
    completed = subprocess.run(
        ["terraform", "version", "-json"],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )
    try:
        platform = json.loads(completed.stdout)["platform"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        message = "terraform version -json did not report a platform"
        raise SetupError(message) from error
    if not isinstance(platform, str):
        message = "terraform version -json reported a platform that is not a string"
        raise SetupError(message)
    return platform


def mirror_providers(
    directory: Path, settings: Settings, mirror: Path, platform: str
) -> int:
    """Install every private provider in a directory's lock file into the mirror.

    Args:
        directory: The directory about to be initialised.
        settings: Where provider releases are downloaded from.
        mirror: The filesystem mirror's root.
        platform: The platform to download, such as `linux_amd64`.

    Returns:
        How many provider archives the lock file names.

    Raises:
        SetupError: When a release cannot be downloaded or its hash is not in the lock.
    """
    lock = directory / ".terraform.lock.hcl"
    if not lock.is_file():
        return 0
    count = 0
    for entry in LOCK_PROVIDER.finditer(lock.read_text(encoding="utf-8")):
        namespace, provider_type, body = (
            entry.group("namespace"),
            entry.group("type"),
            entry.group("body"),
        )
        version_match = LOCK_VERSION.search(body)
        if version_match is None:
            address = f"{REGISTRY_HOST}/{namespace}/{provider_type}"
            message = f"the lock entry for {address} has no version"
            raise SetupError(message)
        version = version_match.group("version")
        archive = f"terraform-provider-{provider_type}_{version}_{platform}.zip"
        target = mirror / REGISTRY_HOST / namespace / provider_type / archive
        count += 1
        if target.is_file():
            continue
        url = (
            f"{settings.release_base}/{namespace}/terraform-provider-{provider_type}"
            f"/releases/download/v{version}/{archive}"
        )
        try:
            with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310
                payload: bytes = response.read()
        except OSError as error:
            message = f"cannot download {url}: {error}"
            raise SetupError(message) from error
        digest = hashlib.sha256(payload).hexdigest()
        allowed = {match.group("digest") for match in LOCK_ZIP_HASH.finditer(body)}
        if digest not in allowed:
            message = (
                f"{archive} has sha256 {digest}, which the lock file does not list"
            )
            raise SetupError(message)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    return count


def directory_hash(directory: Path) -> str:
    """Compute Terraform's `h1:` hash of an unpacked provider directory.

    Args:
        directory: The provider's directory for one version and platform.

    Returns:
        The hash, as a lock file records it.
    """
    files = sorted(
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file()
    )
    summary = "".join(
        f"{hashlib.sha256((directory / name).read_bytes()).hexdigest()}  {name}\n"
        for name in files
    )
    digest = hashlib.sha256(summary.encode("utf-8")).digest()
    return "h1:" + base64.b64encode(digest).decode("ascii")


def cached_providers(directory: Path, cache: Path, platform: str) -> list[str]:
    """List the locked public providers the plugin cache already holds intact.

    Args:
        directory: The directory about to be initialised.
        cache: The plugin cache directory.
        platform: The platform terraform runs on, such as `linux_amd64`.

    Returns:
        The addresses, such as `registry.terraform.io/hashicorp/aws`, whose locked
        version is cached for this platform with an `h1:` hash the lock file lists.
    """
    lock = directory / ".terraform.lock.hcl"
    if not lock.is_file():
        return []
    addresses: list[str] = []
    for entry in LOCK_ANY_PROVIDER.finditer(lock.read_text(encoding="utf-8")):
        address, body = entry.group("address"), entry.group("body")
        version = LOCK_VERSION.search(body)
        if address.startswith(f"{REGISTRY_HOST}/") or version is None:
            continue
        cached = cache / address / version.group("version") / platform
        allowed = {match.group("hash") for match in LOCK_DIRECTORY_HASH.finditer(body)}
        if cached.is_dir() and directory_hash(cached) in allowed:
            addresses.append(address)
    return addresses


def cli_config(mirrors: Sequence[tuple[Path, Sequence[str]]]) -> str:
    """Render a Terraform CLI config that installs some providers from mirrors.

    Args:
        mirrors: Each filesystem mirror's root with the provider patterns it serves.
            Every other provider is installed directly from its registry.

    Returns:
        The config file's contents.
    """
    blocks: list[str] = []
    excluded: list[str] = []
    for path, patterns in mirrors:
        blocks.append(
            "  filesystem_mirror {\n"
            f"    path    = {json.dumps(str(path))}\n"
            f"    include = {json.dumps(list(patterns))}\n"
            "  }\n"
        )
        excluded.extend(patterns)
    return (
        "provider_installation {\n"
        + "".join(blocks)
        + "  direct {\n"
        + f"    exclude = {json.dumps(excluded)}\n"
        + "  }\n"
        + "}\n"
    )


@dataclass(frozen=True)
class Disable:
    """One place a repository switches a tflint rule or plugin off.

    Attributes:
        rule: The rule name, `all`, or `plugin:<name>` for a disabled plugin.
        path: The file it is in, relative to the repository root.
        line: The 1-based line of the annotation or block.
        kind: `annotation` for a `tflint-ignore` comment, `config` for a config block.
    """

    rule: str
    path: str
    line: int
    kind: Literal["annotation", "config"]

    def describe(self) -> str:
        """Say what the disable is, for a failure message.

        Returns:
            The location and what it switches off.
        """
        what = (
            "tflint-ignore annotation"
            if self.kind == "annotation"
            else "enabled = false in a tflint config"
        )
        return f"{self.path}:{self.line}: {what} disables {self.rule}"


@dataclass(frozen=True)
class AllowEntry:
    """One exception from the tflint disable allowlist.

    Attributes:
        rule: The rule the entry allows to be disabled.
        path: A glob matched against the disable's repository-relative path.
        ticket: The ticket that tracks removing the exception.
        expires: The last day the entry is honoured.
        line: The 1-based line of the entry in the allowlist file.
    """

    rule: str
    path: str
    ticket: str
    expires: datetime.date
    line: int

    def matches(self, disable: Disable) -> bool:
        """Say whether the entry allows a disable.

        Args:
            disable: A disable found in the repository.

        Returns:
            True when the rule and the path glob both match.
        """
        return disable.rule == self.rule and fnmatch.fnmatchcase(
            disable.path, self.path
        )


@dataclass(frozen=True)
class Allowlist:
    """The parsed tflint disable allowlist.

    Attributes:
        entries: The valid entries that have not expired.
        problems: Each invalid or expired entry, as its line and what is wrong.
    """

    entries: tuple[AllowEntry, ...]
    problems: tuple[tuple[int, str], ...]

    def allows(self, disable: Disable) -> AllowEntry | None:
        """Find the entry that allows a disable.

        Args:
            disable: A disable found in the repository.

        Returns:
            The first matching entry, or None.
        """
        return next((entry for entry in self.entries if entry.matches(disable)), None)


def parse_date(value: object) -> datetime.date | None:
    """Read an allowlist expiry, written as a TOML date or an ISO date string.

    Args:
        value: The raw `expires` value.

    Returns:
        The date, or None when it is missing or malformed.
    """
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            return None
    return None


def allow_entry(
    raw: object, line: int, today: datetime.date
) -> tuple[AllowEntry | None, str | None]:
    """Check one `[[allow]]` table.

    Args:
        raw: The parsed table.
        line: Its 1-based line in the allowlist.
        today: The date expiry is judged against.

    Returns:
        The entry when it is valid and current, else None and what is wrong.
    """
    if not isinstance(raw, dict):
        return None, "an [[allow]] entry must be a table"
    rule = raw.get("rule")
    glob = raw.get("path")
    ticket = raw.get("ticket")
    expires = parse_date(raw.get("expires"))
    problems: list[str] = []
    if not isinstance(rule, str) or not ALLOWABLE_RULE.fullmatch(rule):
        problems.append("`rule` must name a tflint rule, `all` or `plugin:<name>`")
    if not isinstance(glob, str) or not glob:
        problems.append("`path` must be a glob of repository paths")
    if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
        problems.append(
            "`ticket` must name the ticket that removes the exception, e.g. PLAT-123"
        )
    if expires is None:
        problems.append("`expires` must be a date, e.g. 2027-01-31")
    if (
        problems
        or not isinstance(rule, str)
        or not isinstance(glob, str)
        or not isinstance(ticket, str)
        or expires is None
    ):
        return None, "; ".join(problems)
    if expires < today:
        return None, (
            f"the exception for {ticket} expired on {expires.isoformat()}; remove "
            "the disable or renew the entry with a new date"
        )
    return AllowEntry(
        rule=rule, path=glob, ticket=ticket, expires=expires, line=line
    ), None


def load_allowlist(root: Path, relative_path: str, today: datetime.date) -> Allowlist:
    """Parse the allowlist, collecting invalid and expired entries as problems.

    Args:
        root: The repository root.
        relative_path: The allowlist path, relative to the root.
        today: The date expiry is judged against.

    Returns:
        The usable entries and the problems with the file itself.
    """
    path = root / relative_path
    if not path.is_file():
        return Allowlist(entries=(), problems=())
    text = path.read_text(encoding="utf-8")
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return Allowlist(
            entries=(), problems=((1, f"the allowlist is not valid TOML: {error}"),)
        )
    raw_entries = document.get("allow", [])
    entry_lines = [
        text.count("\n", 0, match.start()) + 1
        for match in re.finditer(r"^\s*\[\[allow\]\]", text, re.MULTILINE)
    ]
    entries: list[AllowEntry] = []
    problems: list[tuple[int, str]] = []
    for index, raw in enumerate(raw_entries if isinstance(raw_entries, list) else []):
        line = entry_lines[index] if index < len(entry_lines) else 1
        entry, problem = allow_entry(raw, line, today)
        if entry is not None:
            entries.append(entry)
        if problem is not None:
            problems.append((line, problem))
    return Allowlist(entries=tuple(entries), problems=tuple(problems))


def annotation_disables(root: Path, directory: Path) -> list[Disable]:
    """Find every `tflint-ignore` and `tflint-ignore-file` annotation under a directory.

    Args:
        root: The repository root.
        directory: The directory to search, skipping dot directories.

    Returns:
        One disable per rule each annotation names.
    """
    disables: list[Disable] = []
    for path in terraform_files(root, directory):
        text = path.read_text(encoding="utf-8")
        for match in IGNORE_ANNOTATION.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            disables.extend(
                Disable(
                    rule=rule.strip(),
                    path=relative(root, path),
                    line=line,
                    kind="annotation",
                )
                for rule in match.group("rules").split(",")
            )
    return disables


def config_disables(root: Path, config: Path) -> list[Disable]:
    """Find every `rule` and `plugin` block a tflint config sets to `enabled = false`.

    Args:
        root: The repository root.
        config: The config file, under the root.

    Returns:
        One disable per disabled block; plugins are named `plugin:<name>`.
    """
    text = config.read_text(encoding="utf-8")
    disables: list[Disable] = []
    for start, end in block_spans(text, CONFIG_BLOCK):
        header = CONFIG_BLOCK.match(text, start)
        if header is None or not DISABLED_LINE.search(text, header.end(), end):
            continue
        name = header.group("name")
        disables.append(
            Disable(
                rule=name if header.group("kind") == "rule" else f"plugin:{name}",
                path=relative(root, config),
                line=text.count("\n", 0, start) + 1,
                kind="config",
            )
        )
    return disables


def check_disables(
    directories: Sequence[Path], settings: Settings, report: Report
) -> dict[Path, frozenset[str]]:
    """Fail every tflint disable that no current allowlist entry allows.

    Args:
        directories: The directories being linted.
        settings: The configs, root, allowlist path and date.
        report: Where failures are recorded.

    Returns:
        For each directory, the rules its non-preset config disables with an
        allowlist entry, which the preset run then disables too.
    """
    allowlist = load_allowlist(settings.root, settings.allowlist, settings.today)
    for line, problem in allowlist.problems:
        report.fail("tflint-disables", f"{settings.allowlist}:{line}", problem)
    used: set[AllowEntry] = set()
    seen: set[Disable] = set()
    allowed_rules: dict[Path, frozenset[str]] = {}
    for directory in directories:
        config = tflint_config_for(directory, settings)
        found = annotation_disables(settings.root, directory)
        from_config: list[Disable] = []
        if config != settings.default_tflint_config and config.is_relative_to(
            settings.root
        ):
            from_config = config_disables(settings.root, config)
        allowed: set[str] = set()
        for disable in [*from_config, *found]:
            entry = allowlist.allows(disable)
            if entry is not None:
                used.add(entry)
                if disable.kind == "config":
                    allowed.add(disable.rule)
                continue
            if disable in seen:
                continue
            seen.add(disable)
            report.fail(
                "tflint-disables",
                relative(settings.root, directory),
                f"{disable.describe()} with no unexpired [[allow]] entry in "
                f"{settings.allowlist}",
            )
        allowed_rules[directory] = frozenset(allowed)
    for entry in allowlist.entries:
        if entry not in used:
            print(
                f"warning: {settings.allowlist}:{entry.line}: the exception for "
                f"{entry.ticket} allows nothing; remove it"
            )
    return allowed_rules


def tflint_config_for(directory: Path, settings: Settings) -> Path:
    """Choose the tflint config for a directory.

    Args:
        directory: The directory to lint.
        settings: The caller's config and the org preset.

    Returns:
        The caller's config, else the directory's `.tflint.hcl`, else the preset.
    """
    if settings.tflint_config is not None:
        return settings.tflint_config
    local = directory / ".tflint.hcl"
    return local if local.is_file() else settings.default_tflint_config


def run_fmt(directories: Sequence[Path], settings: Settings, report: Report) -> None:
    """Run `terraform fmt -check -recursive -diff` in every directory.

    Args:
        directories: The directories to check.
        settings: The root and environment.
        report: Where failures are recorded.
    """
    for directory in directories:
        status, output = run(
            ["terraform", "fmt", "-check", "-recursive", "-diff"],
            directory,
            settings.environment,
        )
        if status != 0:
            files = [
                line
                for line in output.splitlines()
                if line.endswith(".tf") and " " not in line
            ]
            detail = (
                f"not formatted: {', '.join(files)}" if files else last_line(output)
            )
            report.fail(
                "fmt",
                relative(settings.root, directory),
                f"{detail}. Run terraform fmt -recursive.",
            )


def tflint_runs(
    directory: Path,
    is_module: bool,
    allowed: frozenset[str],
    settings: Settings,
) -> list[tuple[Path, list[str], str]]:
    """List the tflint runs a directory needs.

    Args:
        directory: The directory to lint.
        is_module: Whether it was listed as a module directory.
        allowed: Rules its config disables with an allowlist entry.
        settings: The caller's config and the org preset.

    Returns:
        Each run's config, extra flags and failure message prefix: the directory's
        config, then the preset when the config is anything else.
    """
    preset = settings.default_tflint_config
    preset_flags = [
        f"--disable-rule={rule}"
        for rule in sorted(allowed)
        if rule.startswith(PRESET_RULE_PREFIXES) and rule != MODULE_STRUCTURE_RULE
    ]
    if is_module and MODULE_STRUCTURE_RULE not in allowed:
        preset_flags.insert(0, f"--enable-rule={MODULE_STRUCTURE_RULE}")
    config = tflint_config_for(directory, settings)
    if config == preset:
        return [(preset, preset_flags, "")]
    return [(config, [], ""), (preset, preset_flags, "org preset: ")]


def run_tflint(
    directories: Sequence[Path],
    modules: Collection[Path],
    allowed: Mapping[Path, frozenset[str]],
    settings: Settings,
    report: Report,
) -> None:
    """Initialise each distinct tflint config once, then lint every directory.

    Args:
        directories: The directories to lint.
        modules: The directories listed as modules.
        allowed: For each directory, the rules its config disables with an
            allowlist entry.
        settings: The configs, root and environment.
        report: Where failures are recorded.
    """
    initialised: dict[Path, bool] = {}
    for directory in directories:
        name = relative(settings.root, directory)
        runs = tflint_runs(
            directory,
            directory in modules,
            allowed.get(directory, frozenset()),
            settings,
        )
        for config, flags, prefix in runs:
            if config not in initialised:
                status, output = init_with_retry(
                    ["tflint", "--init", f"--config={config}"],
                    settings.root,
                    settings.environment,
                    settings.init_backoff,
                )
                initialised[config] = status == 0
                if status != 0:
                    report.fail(
                        "tflint",
                        name,
                        f"tflint --init failed for {config}: {last_line(output)}",
                    )
                    continue
            if not initialised[config]:
                report.fail("tflint", name, f"tflint --init failed for {config}")
                continue
            status, output = run(
                [
                    "tflint",
                    f"--chdir={directory}",
                    f"--config={config}",
                    *flags,
                    "--format=compact",
                    "--no-color",
                ],
                settings.root,
                settings.environment,
            )
            if status != 0:
                issues = [
                    line
                    for line in output.splitlines()
                    if re.match(r"^\S+:\d+:\d+: ", line)
                ]
                detail = (
                    f"{len(issues)} issue(s); first: {issues[0]}"
                    if issues
                    else last_line(output)
                )
                report.fail("tflint", name, prefix + detail)


def run_validate(
    roots: Sequence[Path],
    modules: Sequence[Path],
    settings: Settings,
    report: Report,
) -> None:
    """Initialise, validate and optionally test every directory.

    Private sources are repointed first and restored afterwards. `terraform test` runs
    only when the settings ask for it, validate passed and the directory holds tests.

    Args:
        roots: Root module directories, which may be initialised with their backend.
        modules: Module directories, always initialised without a backend.
        settings: How to init, repoint and test, and the environment.
        report: Where failures are recorded.
    """
    tag_cache: dict[str, list[str]] = {}
    environment = dict(settings.environment)
    scratch = (
        Path(environment.get("RUNNER_TEMP") or tempfile.gettempdir()) / "terraform-lint"
    )
    mirror = scratch / "provider-mirror"
    plugin_cache = environment.get("TF_PLUGIN_CACHE_DIR")
    platform: str | None = None
    is_root = dict.fromkeys(modules, False) | dict.fromkeys(roots, True)
    for directory, root_module in is_root.items():
        name = relative(settings.root, directory)
        originals: dict[Path, str] = {}
        try:
            originals = repoint_modules(directory, settings, tag_cache)
            mirrors: list[tuple[Path, Sequence[str]]] = []
            has_lock = (directory / ".terraform.lock.hcl").is_file()
            if has_lock and (settings.mirror_private_providers or plugin_cache):
                platform = platform or terraform_platform(environment)
            if settings.mirror_private_providers and platform:
                if mirror_providers(directory, settings, mirror, platform):
                    mirrors.append((mirror, [f"{REGISTRY_HOST}/*/*"]))
            if plugin_cache and platform:
                cached = cached_providers(directory, Path(plugin_cache), platform)
                if cached:
                    mirrors.append((Path(plugin_cache), cached))
            if mirrors:
                config_file = scratch / "terraformrc"
                config_file.parent.mkdir(parents=True, exist_ok=True)
                config_file.write_text(cli_config(mirrors), encoding="utf-8")
                environment["TF_CLI_CONFIG_FILE"] = str(config_file)
            elif "TF_CLI_CONFIG_FILE" in settings.environment:
                environment["TF_CLI_CONFIG_FILE"] = settings.environment[
                    "TF_CLI_CONFIG_FILE"
                ]
            else:
                environment.pop("TF_CLI_CONFIG_FILE", None)
        except SetupError as error:
            restore(originals)
            report.fail("validate", name, str(error))
            continue
        try:
            init = ["terraform", "init", "-input=false", "-no-color"]
            if not (root_module and settings.init_backend):
                init.append("-backend=false")
            if (directory / ".terraform.lock.hcl").is_file():
                init.append("-lockfile=readonly")
            status, output = init_with_retry(
                init, directory, environment, settings.init_backoff
            )
            if status != 0:
                report.fail(
                    "validate", name, f"terraform init failed: {last_line(output)}"
                )
                continue
            status, output = run(
                ["terraform", "validate", "-no-color"], directory, environment
            )
            if status != 0:
                report.fail("validate", name, last_line(output))
                continue
            if settings.run_tests and has_tests(directory):
                report.tested.add(name)
                status, output = run(
                    ["terraform", "test", "-no-color"], directory, environment
                )
                if status != 0:
                    report.fail("test", name, last_line(output))
        finally:
            restore(originals)


def write_outputs(report: Report, directories: Sequence[Path], root: Path) -> None:
    """Write `failed-gates` and a step summary when running in GitHub Actions.

    Args:
        report: The finished report.
        directories: Every directory checked.
        root: The repository root.
    """
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as handle:
            handle.write(f"failed-gates={' '.join(report.failed_gates())}\n")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        rows = [
            f"| Directory | {' | '.join(GATES)} |",
            f"| --- |{' --- |' * len(GATES)}",
        ]
        for directory in directories:
            name = relative(root, directory)
            marks = [mark(report, gate, name) for gate in GATES]
            rows.append(f"| `{name}` | {' | '.join(marks)} |")
        if report.messages:
            rows.extend(["", "### Failures", ""])
            rows.extend(f"- {message}" for message in report.messages)
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write("## terraform-lint\n\n" + "\n".join(rows) + "\n")


def mark(report: Report, gate: Gate, name: str) -> str:
    """Say how one gate went in one directory, for the step summary.

    Args:
        report: The finished report.
        gate: The gate.
        name: The directory, relative to the repository root.

    Returns:
        `fail`, `skip` for a test gate that did not run there, or `pass`.
    """
    if (gate, name) in report.failures:
        return "fail"
    if gate == "test" and name not in report.tested:
        return "skip"
    return "pass"


def parse_flag(value: str, name: str) -> bool:
    """Parse a `true` or `false` input.

    Args:
        value: The input's value.
        name: The input's name, for the error.

    Returns:
        The boolean.

    Raises:
        UsageError: When the value is neither.
    """
    if value not in {"true", "false"}:
        message = f'{name} must be "true" or "false", not "{value}"'
        raise UsageError(message)
    return value == "true"


def parse_backoff(value: str) -> tuple[float, ...]:
    """Parse the init retry delays, in seconds, separated by whitespace.

    Args:
        value: The delays, such as `10 30`; empty means no retry.

    Returns:
        The delays.

    Raises:
        UsageError: When a delay is not a non-negative number.
    """
    delays: list[float] = []
    for word in value.split():
        try:
            delay = float(word)
        except ValueError:
            delay = math.nan
        if not math.isfinite(delay) or delay < 0:
            message = (
                f'init backoff "{word}" is not a finite, non-negative number of seconds'
            )
            raise UsageError(message)
        delays.append(delay)
    return tuple(delays)


def parse_today(value: str) -> datetime.date:
    """Parse the date allowlist expiry is judged against.

    Args:
        value: An ISO date, or empty for today in UTC.

    Returns:
        The date.

    Raises:
        UsageError: When the value is not an ISO date.
    """
    if not value:
        return datetime.datetime.now(tz=datetime.UTC).date()
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        message = f'today must be an ISO date such as 2027-01-31, not "{value}"'
        raise UsageError(message) from None


def build_settings(arguments: argparse.Namespace) -> Settings:
    """Turn parsed arguments into settings, checking each one.

    Args:
        arguments: The parsed command line.

    Returns:
        The settings.

    Raises:
        UsageError: When an argument is invalid.
    """
    root = Path(arguments.repo_root).resolve()
    mode = arguments.registry_modules
    if mode not in {"git", "checkout", "none"}:
        message = f'registry-modules must be "git", "checkout" or "none", not "{mode}"'
        raise UsageError(message)
    tflint_config: Path | None = None
    if arguments.tflint_config:
        candidate = (root / arguments.tflint_config).resolve()
        if not candidate.is_file():
            message = f"tflint-config {arguments.tflint_config} does not exist"
            raise UsageError(message)
        tflint_config = candidate
    environment = dict(os.environ)
    environment["TF_IN_AUTOMATION"] = "1"
    environment.setdefault(
        "TF_PLUGIN_CACHE_DIR",
        str(
            Path(environment.get("RUNNER_TEMP") or tempfile.gettempdir())
            / "terraform-plugin-cache"
        ),
    )
    Path(environment["TF_PLUGIN_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
    return Settings(
        root=root,
        tflint_config=tflint_config,
        default_tflint_config=Path(arguments.default_tflint_config).resolve(),
        init_backend=parse_flag(arguments.init_backend, "init-backend"),
        registry_modules=mode,
        mirror_private_providers=parse_flag(
            arguments.mirror_private_providers, "mirror-private-providers"
        ),
        git_base=os.environ.get("TERRAFORM_LINT_GIT_BASE", "https://github.com").rstrip(
            "/"
        ),
        release_base=os.environ.get(
            "TERRAFORM_LINT_RELEASE_BASE", "https://github.com"
        ).rstrip("/"),
        environment=environment,
        init_backoff=parse_backoff(
            os.environ.get(
                "TERRAFORM_LINT_INIT_BACKOFF",
                " ".join(f"{delay:g}" for delay in INIT_BACKOFF_SECONDS),
            )
        ),
        allowlist=arguments.allowlist,
        today=parse_today(arguments.today),
        run_tests=parse_flag(arguments.run_tests, "run-tests"),
    )


def resolve_directories(
    arguments: argparse.Namespace, root: Path
) -> tuple[list[Path], list[Path]]:
    """Expand the root and module directory lists.

    Args:
        arguments: The parsed command line.
        root: The repository root.

    Returns:
        The root directories, and the module directories not already listed as roots.

    Raises:
        UsageError: When a list is invalid or both are empty.
    """
    roots = expand_directories(arguments.working_directories, root)
    modules = [
        path
        for path in expand_directories(arguments.module_directories, root)
        if path not in roots
    ]
    if not roots and not modules:
        message = (
            "no directories to check: set working-directories or module-directories"
        )
        raise UsageError(message)
    return roots, modules


def main(argv: Sequence[str] | None = None) -> int:
    """Run the gates over the listed directories.

    Args:
        argv: Command line arguments; defaults to `sys.argv[1:]`.

    Returns:
        0 when every gate passed, 1 when any failed, 2 for a usage error.
    """
    parser = argparse.ArgumentParser(
        description="Run terraform fmt, validate, test and tflint."
    )
    parser.add_argument(
        "--repo-root", default=os.environ.get("GITHUB_WORKSPACE") or str(Path.cwd())
    )
    parser.add_argument("--working-directories", default="terraform")
    parser.add_argument("--module-directories", default="")
    parser.add_argument("--tflint-config", default="")
    parser.add_argument("--default-tflint-config", required=True)
    parser.add_argument("--init-backend", default="false")
    parser.add_argument("--registry-modules", default="git")
    parser.add_argument("--mirror-private-providers", default="true")
    parser.add_argument("--allowlist", default=DEFAULT_ALLOWLIST)
    parser.add_argument("--today", default="")
    parser.add_argument("--run-tests", default="false")
    arguments = parser.parse_args(argv)
    report = Report(annotate=os.environ.get("GITHUB_ACTIONS") == "true")
    try:
        settings = build_settings(arguments)
        roots, modules = resolve_directories(arguments, settings.root)
    except UsageError as error:
        print(
            f"::error title=terraform-lint::{error}"
            if report.annotate
            else f"error: {error}"
        )
        return 2
    directories = [*roots, *modules]
    run_fmt(directories, settings, report)
    allowed = check_disables(directories, settings, report)
    run_tflint(directories, set(modules), allowed, settings, report)
    run_validate(roots, modules, settings, report)
    write_outputs(report, directories, settings.root)
    failed = report.failed_gates()
    names = ", ".join(relative(settings.root, path) for path in directories)
    print(
        f"Checked {len(directories)} directories ({names}). "
        f"Failed gates: {', '.join(failed) or 'none'}."
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
