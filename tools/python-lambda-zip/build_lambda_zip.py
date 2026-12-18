"""Build, check, size and seed the arm64 Lambda zip that python-lambda-zip.yml ships."""

from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

AWS_SDK_DISTRIBUTIONS = ("boto3", "botocore", "s3transfer")
TEST_DIRECTORY_NAMES = frozenset({"tests", "test"})
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
ZIP_COMPRESSLEVEL = 9
MEBIBYTE = 1024 * 1024
COMMIT_FILE = "DEPLOY_COMMIT_SHA"
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
HANDLER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")
MODULE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
EXECUTE_BITS = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
REQUIREMENT_NAME_PATTERN = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
IMPORTTIME_LINE = re.compile(r"^import time:\s+(\d+)\s+\|\s+(\d+)\s+\|(\s*)(\S+)\s*$")
HEAD_NOT_FOUND_MARKERS = ("(404)", "(NoSuchKey)")
LAMBDA_TASK_ROOT = "/var/task"
BYTECODE_HASH_SEED = "0"
PYTHON_VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)(?:\.\d+)?$")
VERSION_PROBE = "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"
UNPUBLISHED = "unpublished"
ROLE_ARN_PATTERN = re.compile(r"^arn:aws(-[a-z]+)*:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$")

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class BuildError(Exception):
    """A build failure reported to the workflow as an annotation."""


@dataclass(frozen=True)
class BuildResult:
    """What one build produced and where it left it."""

    content_hash: str
    zip_path: Path
    zip_sha256_base64: str
    unzipped_bytes: int
    zipped_bytes: int
    file_count: int
    aws_sdk_kept: bool
    stage_dir: Path
    bytecode_files: int

    def outputs(self) -> dict[str, str]:
        """Render the result as GitHub step outputs.

        Returns:
            The output names mapped to their string values.
        """
        return {
            "content-hash": self.content_hash,
            "zip-path": str(self.zip_path),
            "zip-sha256-base64": self.zip_sha256_base64,
            "unzipped-bytes": str(self.unzipped_bytes),
            "zipped-bytes": str(self.zipped_bytes),
            "file-count": str(self.file_count),
            "aws-sdk-kept": "true" if self.aws_sdk_kept else "false",
            "stage-dir": str(self.stage_dir),
            "bytecode-files": str(self.bytecode_files),
        }


@dataclass(frozen=True)
class UploadPlan:
    """Whether the zip is uploaded, where to, and whether the job needs AWS credentials."""

    bucket: str
    skipped: bool
    reason: str
    needs_aws: bool

    def outputs(self) -> dict[str, str]:
        """Render the plan as GitHub step outputs.

        Returns:
            The output names mapped to their string values.
        """
        return {
            "bucket": self.bucket,
            "skipped": "true" if self.skipped else "false",
            "reason": self.reason,
            "needs-aws": "true" if self.needs_aws else "false",
        }


def plan_upload(
    upload: bool,
    require_bucket: bool,
    bucket: str,
    bucket_variable: str,
    environment: str,
    role: str,
    role_variable: str,
    codeartifact_domain: str,
) -> UploadPlan:
    """Decide whether the zip is uploaded, and check the values the decision depends on.

    The upload is skipped when upload is false, or when no bucket is set and require_bucket is
    false. A skipped upload needs AWS credentials only for CodeArtifact.

    Args:
        upload: The upload input.
        require_bucket: Fail instead of skipping when no bucket is set.
        bucket: The resolved bucket, empty when neither the input nor the variable sets one.
        bucket_variable: Name of the environment variable the bucket is read from.
        environment: The GitHub Environment the job binds to.
        role: The resolved role ARN, possibly empty.
        role_variable: Name of the environment variable the role is read from.
        codeartifact_domain: The CodeArtifact domain, empty for public PyPI.

    Returns:
        The upload plan.

    Raises:
        BuildError: require_bucket is set and no bucket is, a bucket the upload needs or a role the
            job needs still holds Platform's "unpublished" placeholder, or AWS credentials are
            needed and the role is unset or not an IAM role ARN.
    """
    if upload and bucket == UNPUBLISHED:
        raise BuildError(
            f"artifact-bucket or vars.{bucket_variable} is unpublished on {environment}: apply the workspace, then re-run Platform."
        )
    if not upload:
        plan = UploadPlan(bucket="", skipped=True, reason="upload is false", needs_aws=bool(codeartifact_domain))
    elif not bucket:
        if require_bucket:
            raise BuildError(f"artifact-bucket is empty and vars.{bucket_variable} is not set on the {environment} environment.")
        plan = UploadPlan(
            bucket="",
            skipped=True,
            reason=f"artifact-bucket is empty and vars.{bucket_variable} is not set on the {environment} environment",
            needs_aws=bool(codeartifact_domain),
        )
    else:
        plan = UploadPlan(bucket=bucket, skipped=False, reason="", needs_aws=True)
    if plan.needs_aws and not role:
        raise BuildError(f"role-to-assume is empty and vars.{role_variable} is not set on the {environment} environment.")
    if plan.needs_aws and role == UNPUBLISHED:
        raise BuildError(f"role-to-assume or vars.{role_variable} is unpublished on {environment}: apply the workspace, then re-run Platform.")
    if plan.needs_aws and not ROLE_ARN_PATTERN.fullmatch(role):
        raise BuildError(f"role-to-assume or vars.{role_variable} on {environment} is not an IAM role ARN (arn:aws:iam::<account>:role/<name>).")
    return plan


@dataclass(frozen=True)
class SeedResult:
    """Whether the bootstrap key was seeded from the uploaded zip."""

    bootstrap_key: str
    seeded: bool

    def outputs(self) -> dict[str, str]:
        """Render the result as GitHub step outputs.

        Returns:
            The output names mapped to their string values.
        """
        return {"bootstrap-key": self.bootstrap_key, "seeded": "true" if self.seeded else "false"}


def aws_runner(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run an AWS CLI command and capture its output.

    Args:
        command: The command and its arguments.

    Returns:
        The completed process, whatever its exit code.
    """
    return subprocess.run(list(command), capture_output=True, text=True, check=False)


def last_error_line(result: subprocess.CompletedProcess[str]) -> str:
    """Pick the line of a failed command's stderr that names the error.

    Args:
        result: The failed process.

    Returns:
        The last non-empty stderr line, or the exit code when stderr is empty.
    """
    stderr = result.stderr.strip()
    return stderr.splitlines()[-1] if stderr else f"exit code {result.returncode}"


def object_exists(bucket: str, key: str, region: str, runner: Runner) -> bool:
    """Look an object up with HeadObject.

    Args:
        bucket: The bucket.
        key: The object key.
        region: The AWS region.
        runner: Runs the AWS CLI command.

    Returns:
        True when the object exists, False when S3 answers 404 or NoSuchKey.

    Raises:
        BuildError: The lookup failed for any other reason, such as access denied or throttling.
    """
    result = runner(["aws", "s3api", "head-object", "--region", region, "--bucket", bucket, "--key", key, "--output", "json"])
    if result.returncode == 0:
        return True
    if any(marker in result.stderr for marker in HEAD_NOT_FOUND_MARKERS):
        return False
    raise BuildError(f"Could not check whether s3://{bucket}/{key} exists: {last_error_line(result)}.")


def seed_bootstrap(bucket: str, source_key: str, bootstrap_key: str, region: str, runner: Runner) -> SeedResult:
    """Copy the uploaded zip to the bootstrap key when that key does not exist yet.

    The bootstrap key is the object a lambda-api function is created from on its first apply. An
    existing object is never overwritten, so the bootstrap stays fixed once it is seeded.

    Args:
        bucket: The artifact bucket, holding both keys.
        source_key: Key of the zip this run uploaded or found.
        bootstrap_key: Key to seed, empty to seed nothing.
        region: The AWS region.
        runner: Runs the AWS CLI commands.

    Returns:
        The seed result.

    Raises:
        BuildError: A key or the bucket is malformed, the lookup failed for a reason other than
            the object not existing, or the copy failed.
    """
    if not bootstrap_key:
        return SeedResult(bootstrap_key="", seeded=False)
    if not bucket or not source_key:
        raise BuildError("seed-bootstrap-key is set, but no bucket or zip key was resolved to copy from.")
    if bootstrap_key.startswith("/") or bootstrap_key.endswith("/"):
        raise BuildError(f"seed-bootstrap-key '{bootstrap_key}' must be an object key, without a leading or trailing slash.")
    if object_exists(bucket, bootstrap_key, region, runner):
        print(f"s3://{bucket}/{bootstrap_key} already exists, so it is left as it is.")
        return SeedResult(bootstrap_key=bootstrap_key, seeded=False)
    result = runner(
        [
            "aws",
            "s3api",
            "copy-object",
            "--region",
            region,
            "--bucket",
            bucket,
            "--key",
            bootstrap_key,
            "--copy-source",
            f"{bucket}/{source_key}",
            "--output",
            "json",
        ]
    )
    if result.returncode != 0:
        raise BuildError(f"Could not seed s3://{bucket}/{bootstrap_key} from {source_key}: {last_error_line(result)}.")
    print(f"Seeded s3://{bucket}/{bootstrap_key} from {source_key}.")
    return SeedResult(bootstrap_key=bootstrap_key, seeded=True)


def normalize_name(name: str) -> str:
    """Normalize a distribution name the way PEP 503 does.

    Args:
        name: A distribution or directory name.

    Returns:
        The lowercased name with runs of dashes, underscores and dots collapsed to one dash.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


def expand_lines(values: list[str]) -> list[str]:
    """Split repeated, possibly multi-line argument values into trimmed non-empty items.

    Args:
        values: Raw argument values, each of which may hold several lines.

    Returns:
        Every non-blank line, stripped, in order.
    """
    return [line.strip() for value in values for line in value.splitlines() if line.strip()]


def split_handler(handler: str) -> tuple[str, str]:
    """Split a dotted handler into its module and attribute.

    Args:
        handler: A handler such as app.main.handler.

    Returns:
        The module path and the attribute name.

    Raises:
        BuildError: The handler is not a dotted module path ending in an attribute.
    """
    if not HANDLER_PATTERN.match(handler):
        raise BuildError(f"handler {handler!r} must be a dotted module path ending in an attribute, like app.main.handler.")
    module, _, attribute = handler.rpartition(".")
    return module, attribute


def is_file_handler(handler: str) -> bool:
    """Tell a handler file such as run.sh from a module.attribute handler.

    Args:
        handler: The Lambda handler setting.

    Returns:
        True when the handler names a file in the package rather than a Python attribute.
    """
    return "/" in handler or not HANDLER_PATTERN.match(handler) or handler.endswith(".sh")


def resolve_import_target(handler: str, import_target: str) -> tuple[str, str | None]:
    """Decide what the import smoke imports.

    Args:
        handler: The Lambda handler setting.
        import_target: A dotted module path, or empty to derive it from a module.attribute handler.

    Returns:
        The module to import, and the attribute that must be callable on it or None.

    Raises:
        BuildError: The import target is malformed, or it is empty and the handler is a file.
    """
    if import_target:
        if not MODULE_PATTERN.match(import_target):
            raise BuildError(f"import-target {import_target!r} must be a dotted module path, like app.domains.public.entrypoint.")
        return import_target, None
    if is_file_handler(handler):
        raise BuildError(f"handler {handler!r} is a file, so import-targets must name the modules to import.")
    return split_handler(handler)


def import_target_names(values: list[str]) -> list[str]:
    """Split import-target and import-targets values into distinct module names.

    Args:
        values: Raw argument values, each holding zero or more whitespace-separated names.

    Returns:
        Every name, in first-seen order, without repeats.
    """
    return list(dict.fromkeys(name for value in values for name in value.split()))


def resolve_import_targets(handler: str, names: list[str]) -> list[tuple[str, str | None]]:
    """Decide every module the import smoke imports.

    Args:
        handler: The Lambda handler setting.
        names: Dotted module paths, or none to derive the one target from a module.attribute handler.

    Returns:
        Pairs of the module to import and the attribute that must be callable on it or None.

    Raises:
        BuildError: A name is malformed, or there are none and the handler is a file.
    """
    if not names:
        return [resolve_import_target(handler, "")]
    return [resolve_import_target(handler, name) for name in names]


def lockfile_kind(lockfile: Path) -> str:
    """Classify a lockfile.

    Args:
        lockfile: Path to a uv.lock or a requirements file.

    Returns:
        uv or requirements.

    Raises:
        BuildError: The file is neither.
    """
    if lockfile.name == "uv.lock":
        return "uv"
    if lockfile.suffix == ".txt":
        return "requirements"
    raise BuildError(f"{lockfile} is neither a uv.lock nor a requirements .txt file.")


def declared_runtime_names(lockfile: Path) -> set[str]:
    """Read the distribution names the project itself declares.

    Args:
        lockfile: Path to a uv.lock or a requirements file.

    Returns:
        Normalized names from the root package's requires-dist, or every requirement line.

    Raises:
        BuildError: A uv.lock has no root package.
    """
    if lockfile_kind(lockfile) == "requirements":
        names = set()
        for line in lockfile.read_text().splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "-")):
                continue
            match = REQUIREMENT_NAME_PATTERN.match(stripped)
            if match:
                names.add(normalize_name(match.group(1)))
        return names

    lock = tomllib.loads(lockfile.read_text())
    roots = [
        package
        for package in lock.get("package", [])
        if isinstance(package.get("source"), dict)
        and "." in (package["source"].get("virtual"), package["source"].get("editable"))
    ]
    if not roots:
        raise BuildError(f"{lockfile} has no root package with source '.', so its declared dependencies cannot be read.")
    requires = roots[0].get("metadata", {}).get("requires-dist", [])
    return {normalize_name(entry["name"]) for entry in requires}


def resolve_keep_aws_sdk(mode: str, lockfile: Path) -> bool:
    """Decide whether boto3, botocore and s3transfer stay in the package.

    Args:
        mode: auto, true or false.
        lockfile: The project's lockfile, read when mode is auto.

    Returns:
        True to keep the AWS SDK.

    Raises:
        BuildError: The mode is not one of the three values.
    """
    if mode == "true":
        return True
    if mode == "false":
        return False
    if mode != "auto":
        raise BuildError(f"keep-aws-sdk must be auto, true or false, not {mode!r}.")
    declared = declared_runtime_names(lockfile)
    return any(normalize_name(name) in declared for name in AWS_SDK_DISTRIBUTIONS)


def run(command: list[str], cwd: Path | None = None) -> None:
    """Run a command, echoing it first.

    Args:
        command: The argument vector.
        cwd: Working directory, or the current one.

    Raises:
        BuildError: The command exited non-zero.
    """
    print("+ " + " ".join(command), flush=True)
    completed = subprocess.run(command, cwd=cwd)
    if completed.returncode != 0:
        raise BuildError(f"{command[0]} exited with {completed.returncode}.")


def export_requirements(lockfile: Path, work_dir: Path, upgrade_packages: list[str], export_args: list[str]) -> tuple[Path, bool]:
    """Turn the lockfile into a pinned requirements file without touching the checkout.

    Args:
        lockfile: A uv.lock or a requirements file.
        work_dir: Scratch directory the copies and the export are written to.
        upgrade_packages: Packages re-resolved to their newest version first. uv.lock only.
        export_args: Extra uv export arguments.

    Returns:
        The requirements file and whether it carries hashes.

    Raises:
        BuildError: The pyproject.toml is missing or uv fails.
    """
    if lockfile_kind(lockfile) == "requirements":
        text = lockfile.read_text()
        target = work_dir / "requirements.txt"
        target.write_text(text)
        return target, "--hash=" in text

    project_dir = lockfile.parent
    pyproject = project_dir / "pyproject.toml"
    if not pyproject.is_file():
        raise BuildError(f"{lockfile} has no pyproject.toml beside it.")

    project_copy = work_dir / "project"
    project_copy.mkdir()
    shutil.copy2(pyproject, project_copy / "pyproject.toml")
    shutil.copy2(lockfile, project_copy / "uv.lock")

    if upgrade_packages:
        command = ["uv", "lock", "--project", str(project_copy)]
        for package in upgrade_packages:
            command += ["--upgrade-package", package]
        run(command)

    target = work_dir / "requirements.txt"
    run(
        [
            "uv",
            "export",
            "--project",
            str(project_copy),
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--no-header",
            "--no-annotate",
            "--format",
            "requirements.txt",
            "--output-file",
            str(target),
            *export_args,
        ]
    )
    return target, True


def install_dependencies(
    requirements: Path,
    has_hashes: bool,
    target: Path,
    python_version: str,
    python_platform: str,
    cwd: Path,
) -> None:
    """Install binary wheels for the target platform into a flat directory.

    Args:
        requirements: The pinned requirements file.
        has_hashes: Whether to require hashes for every requirement.
        target: Directory the packages land in.
        python_version: Target interpreter version.
        python_platform: uv target platform.
        cwd: Working directory, kept away from any project configuration.

    Raises:
        BuildError: uv fails, including when a requirement has no matching wheel.
    """
    command = [
        "uv",
        "pip",
        "install",
        "--no-config",
        "--target",
        str(target),
        "--python-version",
        python_version,
        "--python-platform",
        python_platform,
        "--only-binary",
        ":all:",
        "--no-deps",
        "--link-mode",
        "copy",
        "--requirements",
        str(requirements),
    ]
    if has_hashes:
        command.append("--require-hashes")
    run(command, cwd=cwd)


def remove_install_leftovers(stage: Path) -> list[str]:
    """Remove what uv pip install --target leaves at the package root beside the packages.

    uv writes an empty .lock file into the target, and console-script launchers into bin/
    whose shebangs name the build runner's interpreter, so none of them can run in Lambda.
    A bin/ holding __init__.py is an importable package and stays. dist-info directories,
    RECORD included, stay because importlib.metadata reads them.

    Args:
        stage: The package directory, before any source path is copied into it.

    Returns:
        The package-relative paths removed.
    """
    removed = []
    lock = stage / ".lock"
    if lock.is_file() and not lock.is_symlink():
        lock.unlink()
        removed.append(".lock")
    scripts = stage / "bin"
    if scripts.is_dir() and not scripts.is_symlink() and not (scripts / "__init__.py").exists():
        shutil.rmtree(scripts)
        removed.append("bin")
    return removed


def copy_sources(sources: list[Path], stage: Path) -> None:
    """Copy each source path into the package root under its basename.

    Args:
        sources: Files or directories to copy.
        stage: The package directory.

    Raises:
        BuildError: A source is missing or would overwrite an existing entry.
    """
    for source in sources:
        if not source.exists():
            raise BuildError(f"source path {source} does not exist.")
        destination = stage / source.name
        if destination.exists():
            raise BuildError(f"source path {source} would overwrite {destination.name} already in the package.")
        if source.is_dir():
            shutil.copytree(source, destination, symlinks=False)
        else:
            shutil.copy2(source, destination)


def aws_sdk_top_level(stage: Path) -> list[Path]:
    """Find the AWS SDK packages and their dist-info directories at the package root.

    Args:
        stage: The package directory.

    Returns:
        The top-level entries belonging to boto3, botocore or s3transfer.
    """
    found = []
    for entry in stage.iterdir():
        name = entry.name
        if entry.is_dir() and name.endswith(".dist-info"):
            distribution = normalize_name(name[: -len(".dist-info")].rsplit("-", 1)[0])
            if distribution in AWS_SDK_DISTRIBUTIONS:
                found.append(entry)
        elif normalize_name(name) in AWS_SDK_DISTRIBUTIONS:
            found.append(entry)
    return found


def matches_any(relative: str, patterns: list[str]) -> bool:
    """Test a package-relative path against fnmatch patterns.

    Args:
        relative: A POSIX path relative to the package root.
        patterns: fnmatch patterns.

    Returns:
        True when any pattern matches.
    """
    return any(fnmatch.fnmatchcase(relative, pattern) for pattern in patterns)


def strip_tree(stage: Path, keep_aws_sdk: bool, exclude_patterns: list[str]) -> list[str]:
    """Remove test directories, bytecode, excluded paths and optionally the AWS SDK.

    Args:
        stage: The package directory.
        keep_aws_sdk: Leave boto3, botocore and s3transfer in place.
        exclude_patterns: Further fnmatch patterns to remove.

    Returns:
        The package-relative paths removed.
    """
    removed: list[str] = []

    if not keep_aws_sdk:
        for entry in aws_sdk_top_level(stage):
            removed.append(entry.name)
            remove_path(entry)

    for directory, subdirectories, files in os.walk(stage, topdown=True):
        current = Path(directory)
        depth = len(current.relative_to(stage).parts)
        kept = []
        for name in sorted(subdirectories):
            path = current / name
            relative = path.relative_to(stage).as_posix()
            if name == "__pycache__" or (depth >= 1 and name in TEST_DIRECTORY_NAMES) or matches_any(relative, exclude_patterns):
                removed.append(relative)
                remove_path(path)
            else:
                kept.append(name)
        subdirectories[:] = kept
        for name in files:
            path = current / name
            relative = path.relative_to(stage).as_posix()
            if name.endswith((".pyc", ".pyo")) or matches_any(relative, exclude_patterns):
                removed.append(relative)
                path.unlink()

    return removed


def target_minor_version(python_version: str) -> str:
    """Reduce a runtime Python version to major.minor.

    Args:
        python_version: The version the Lambda runtime runs, such as 3.13 or 3.13.5.

    Returns:
        The major.minor version, such as 3.13.

    Raises:
        BuildError: The version is not major.minor or major.minor.patch.
    """
    match = PYTHON_VERSION_PATTERN.match(python_version.strip())
    if match is None:
        raise BuildError(f"python-version must be major.minor or major.minor.patch, not {python_version!r}.")
    return f"{match.group(1)}.{match.group(2)}"


def interpreter_minor_version(python: str) -> str:
    """Ask an interpreter for its major.minor version.

    Args:
        python: The interpreter path.

    Returns:
        The interpreter's major.minor version.

    Raises:
        BuildError: The interpreter cannot be run.
    """
    try:
        completed = subprocess.run([python, "-c", VERSION_PROBE], capture_output=True, text=True, check=False)
    except OSError as error:
        raise BuildError(f"cannot run {python} to compile bytecode: {error}.") from error
    if completed.returncode != 0:
        raise BuildError(f"{python} exited with {completed.returncode} reporting its version: {last_error_line(completed)}")
    return completed.stdout.strip()


def compile_bytecode(stage: Path, python: str, python_version: str) -> int:
    """Compile every module in the package to unchecked-hash bytecode with the runtime's Python.

    The zip fixes every timestamp, so timestamp-validated bytecode would look stale on Lambda.
    Unchecked-hash bytecode is trusted as is, which suits the read-only /var/task. Source paths
    are rewritten to /var/task and the hash seed is pinned, so the bytes do not depend on where
    or when the build ran. A file that does not compile is reported and imports from source.

    Args:
        stage: The package directory.
        python: The interpreter that compiles; its major.minor must match python_version.
        python_version: The version the Lambda runtime runs.

    Returns:
        How many .pyc files the package holds afterwards.

    Raises:
        BuildError: The interpreter does not match the runtime version or cannot be run.
    """
    expected = target_minor_version(python_version)
    actual = interpreter_minor_version(python)
    if actual != expected:
        raise BuildError(
            f"bytecode must be compiled by Python {expected} to load on the runtime, but {python} is {actual}. "
            "Run the build under the python-version interpreter, or pass --compile-bytecode false."
        )
    command = [
        python,
        "-m",
        "compileall",
        "-q",
        "-j",
        "0",
        "--invalidation-mode",
        "unchecked-hash",
        "-s",
        str(stage),
        "-p",
        LAMBDA_TASK_ROOT,
        str(stage),
    ]
    print("+ " + " ".join(command), flush=True)
    completed = subprocess.run(command, env={**os.environ, "PYTHONHASHSEED": BYTECODE_HASH_SEED}, check=False)
    if completed.returncode != 0:
        print("::warning::Some files did not compile to bytecode; they import from source as before.", flush=True)
    return sum(1 for _ in stage.rglob("*.pyc"))


def remove_path(path: Path) -> None:
    """Delete a file, link or directory tree.

    Args:
        path: What to delete.
    """
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def collect_files(stage: Path) -> list[tuple[str, Path]]:
    """List every file in the package in sorted archive order.

    Args:
        stage: The package directory.

    Returns:
        Pairs of archive name and file path, sorted by archive name.

    Raises:
        BuildError: The package holds a symlink.
    """
    files = []
    for directory, subdirectories, names in os.walk(stage):
        subdirectories.sort()
        for name in names:
            path = Path(directory) / name
            if path.is_symlink():
                raise BuildError(f"{path.relative_to(stage)} is a symlink, which a Lambda zip cannot carry faithfully.")
            files.append((path.relative_to(stage).as_posix(), path))
    files.sort(key=lambda item: item[0])
    return files


def file_mode(path: Path) -> int:
    """Reduce a file's permissions to 0755 or 0644.

    Args:
        path: The file.

    Returns:
        0o755 when any execute bit is set, otherwise 0o644.
    """
    return 0o755 if path.stat().st_mode & EXECUTE_BITS else 0o644


def write_deterministic_zip(files: list[tuple[str, Path]], zip_path: Path) -> tuple[str, int]:
    """Write a zip whose bytes depend only on file names, modes and contents.

    Args:
        files: Pairs of archive name and file path, already sorted.
        zip_path: Where the zip is written.

    Returns:
        The hex content hash over names, modes and file digests, and the unzipped size in bytes.
    """
    tree = hashlib.sha256()
    unzipped = 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=ZIP_COMPRESSLEVEL) as archive:
        for arcname, path in files:
            data = path.read_bytes()
            mode = file_mode(path)
            unzipped += len(data)
            tree.update(f"{arcname}\0{mode:o}\0{hashlib.sha256(data).hexdigest()}\n".encode())
            info = zipfile.ZipInfo(arcname, date_time=ZIP_EPOCH)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=ZIP_COMPRESSLEVEL)
    return tree.hexdigest(), unzipped


def check_module_source(stage: Path, module: str) -> None:
    """Confirm a module's source file is in the package.

    Args:
        stage: The package directory.
        module: A dotted module path.

    Raises:
        BuildError: Neither module.py nor module/__init__.py exists.
    """
    parts = module.split(".")
    candidates = [stage.joinpath(*parts).with_suffix(".py"), stage.joinpath(*parts, "__init__.py")]
    if not any(candidate.is_file() for candidate in candidates):
        raise BuildError(f"module {module} is not in the package; looked for {', '.join(str(c.relative_to(stage)) for c in candidates)}.")


def check_handler(stage: Path, handler: str) -> None:
    """Confirm the handler is in the package.

    A handler file such as run.sh must be a regular executable file inside the package. A
    module.attribute handler must have its module's source in the package.

    Args:
        stage: The package directory.
        handler: The Lambda handler setting.

    Raises:
        BuildError: The handler file is missing, outside the package, a symlink or not executable,
            or the handler module is missing.
    """
    if not handler:
        raise BuildError("handler is empty.")
    if not is_file_handler(handler):
        check_module_source(stage, split_handler(handler)[0])
        return
    path = stage / handler
    if stage.resolve() not in path.resolve().parents:
        raise BuildError(f"handler file {handler} resolves outside the package.")
    if path.is_symlink() or not path.is_file():
        raise BuildError(f"handler file {handler} is not a regular file in the package. Add it to source-paths.")
    if not path.stat().st_mode & EXECUTE_BITS:
        raise BuildError(f"handler file {handler} is not executable. Commit it with mode 0755 (git update-index --chmod=+x).")


def packaged_scripts(sources: list[Path]) -> list[str]:
    """List the archive names of the shell scripts at the root of each source path.

    A source that is itself a .sh file lands at the package root; a directory source
    contributes the .sh files directly inside it.

    Args:
        sources: The source paths copied into the package.

    Returns:
        Archive names such as run.sh or app/start.sh, sorted and without repeats.
    """
    names: set[str] = set()
    for source in sources:
        if source.is_dir():
            names.update(f"{source.name}/{script.name}" for script in source.glob("*.sh") if script.is_file())
        elif source.suffix == ".sh":
            names.add(source.name)
    return sorted(names)


def check_zip_executables(zip_path: Path, handler: str, scripts: list[str]) -> list[str]:
    """Confirm the handler file and every packaged script carry an execute bit inside the zip.

    The modes are read from the zip entries' external attributes, so this checks the
    artifact Lambda runs rather than the checkout it was built from.

    Args:
        zip_path: The built zip.
        handler: The Lambda handler setting. A module.attribute handler adds nothing.
        scripts: Archive names of scripts to check when present; a script removed by
            exclude-patterns is skipped.

    Returns:
        The archive names that were checked, sorted.

    Raises:
        BuildError: The handler file is not in the zip, or a checked entry lacks an execute bit.
    """
    required = handler if is_file_handler(handler) else None
    with zipfile.ZipFile(zip_path) as archive:
        entries = {info.filename: info for info in archive.infolist()}
    if required is not None and required not in entries:
        raise BuildError(f"handler file {required} is not in the built zip.")
    checked = sorted({name for name in [*scripts, required] if name is not None and name in entries})
    missing_bit = [name for name in checked if not (entries[name].external_attr >> 16) & EXECUTE_BITS]
    if missing_bit:
        raise BuildError(
            f"{', '.join(missing_bit)} {'is' if len(missing_bit) == 1 else 'are'} not executable in the built zip. "
            "Commit each with mode 0755 (git update-index --chmod=+x)."
        )
    return checked


def largest_top_level(stage: Path, count: int = 8) -> list[tuple[str, int]]:
    """Rank the package's top-level entries by size.

    Args:
        stage: The package directory.
        count: How many entries to return.

    Returns:
        Pairs of entry name and size in bytes, largest first.
    """
    sizes = []
    for entry in stage.iterdir():
        if entry.is_dir():
            size = sum(path.stat().st_size for path in entry.rglob("*") if path.is_file())
        else:
            size = entry.stat().st_size
        sizes.append((entry.name, size))
    sizes.sort(key=lambda item: (-item[1], item[0]))
    return sizes[:count]


def stamp_commit(stage: Path, commit_sha: str) -> None:
    """Write the commit being built to DEPLOY_COMMIT_SHA at the package root, for /health to report.

    Args:
        stage: The package directory.
        commit_sha: The full lowercase 40 character commit sha.

    Raises:
        BuildError: The sha is not a full lowercase hex sha.
    """
    if not COMMIT_SHA.fullmatch(commit_sha):
        raise BuildError(f"--commit-sha must be a full 40 character lowercase hex sha, got '{commit_sha}'.")
    (stage / COMMIT_FILE).write_text(commit_sha, encoding="ascii")


def build(args: argparse.Namespace) -> BuildResult:
    """Install, copy, strip, compile, size-check and zip one Lambda package.

    Args:
        args: Parsed build arguments.

    Returns:
        The build result.

    Raises:
        BuildError: Any step fails or the package passes the size limit.
    """
    lockfile = Path(args.lockfile).resolve()
    if not lockfile.is_file():
        raise BuildError(f"lockfile {lockfile} does not exist.")
    sources = [Path(source).resolve() for source in expand_lines(args.source)]
    if not sources:
        raise BuildError("no source paths were given.")
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stage = out_dir / "package"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir()

    keep_aws_sdk = resolve_keep_aws_sdk(args.keep_aws_sdk, lockfile)

    with tempfile.TemporaryDirectory(prefix="lambda-zip-") as scratch:
        work_dir = Path(scratch)
        requirements, has_hashes = export_requirements(
            lockfile, work_dir, expand_lines(args.upgrade_package), expand_lines(args.export_arg)
        )
        install_dependencies(requirements, has_hashes, stage, args.python_version, args.python_platform, work_dir)

    removed = remove_install_leftovers(stage)
    copy_sources(sources, stage)
    check_handler(stage, args.handler)
    names = import_target_names(args.import_targets)
    if names:
        for module, _ in resolve_import_targets(args.handler, names):
            check_module_source(stage, module)
    removed += strip_tree(stage, keep_aws_sdk, expand_lines(args.exclude))
    bytecode_files = compile_bytecode(stage, args.compile_python, args.python_version) if args.compile_bytecode == "true" else 0

    if args.commit_sha:
        stamp_commit(stage, args.commit_sha)

    files = collect_files(stage)
    if not files:
        raise BuildError("the package is empty.")
    zip_path = out_dir / "package.zip"
    content_hash, unzipped = write_deterministic_zip(files, zip_path)
    executables = check_zip_executables(zip_path, args.handler, packaged_scripts(sources))

    limit = int(args.max_unzipped_mb * MEBIBYTE)
    if unzipped > limit:
        detail = ", ".join(f"{name} {size / MEBIBYTE:.1f} MiB" for name, size in largest_top_level(stage))
        raise BuildError(
            f"the unzipped package is {unzipped / MEBIBYTE:.1f} MiB, over the {args.max_unzipped_mb} MiB limit. Largest entries: {detail}."
        )

    zip_bytes = zip_path.read_bytes()
    result = BuildResult(
        content_hash=content_hash,
        zip_path=zip_path,
        zip_sha256_base64=base64.b64encode(hashlib.sha256(zip_bytes).digest()).decode(),
        unzipped_bytes=unzipped,
        zipped_bytes=len(zip_bytes),
        file_count=len(files),
        aws_sdk_kept=keep_aws_sdk,
        stage_dir=stage,
        bytecode_files=bytecode_files,
    )
    print(f"Stripped {len(removed)} paths. AWS SDK {'kept' if keep_aws_sdk else 'stripped'}. Compiled {bytecode_files} bytecode files.")
    print(f"Executable in the zip: {', '.join(executables) if executables else 'no scripts to check'}.")
    return result


def write_outputs(outputs: dict[str, str]) -> None:
    """Append outputs to $GITHUB_OUTPUT when it is set, and print them.

    Args:
        outputs: Output names mapped to values.
    """
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a") as handle:
            for key, value in outputs.items():
                handle.write(f"{key}={value}\n")
    print(json.dumps(outputs, indent=2))


def parse_importtime(stderr: str) -> list[tuple[int, int, int, str]]:
    """Parse python -X importtime output.

    Args:
        stderr: The interpreter's standard error.

    Returns:
        Tuples of cumulative microseconds, self microseconds, nesting depth and module name.
    """
    rows = []
    for line in stderr.splitlines():
        match = IMPORTTIME_LINE.match(line)
        if match:
            self_us, cumulative_us, indent, name = match.groups()
            rows.append((int(cumulative_us), int(self_us), len(indent) // 2, name))
    return rows


def import_env(values: list[str]) -> dict[str, str]:
    """Parse KEY=VALUE lines for the import smoke.

    Args:
        values: Raw argument values, each of which may hold several lines.

    Returns:
        The variables to set.

    Raises:
        BuildError: A line is not KEY=VALUE.
    """
    env = {}
    for line in expand_lines(values):
        key, separator, value = line.partition("=")
        if not separator or not key.strip():
            raise BuildError(f"import-env line {line!r} is not KEY=VALUE.")
        env[key.strip()] = value
    return env


def probe_import(module: str, attribute: str | None, handler: str, python: str, env: dict[str, str], top: int) -> int:
    """Import one module under -X importtime and write the slowest imports to the job summary.

    Args:
        module: The dotted module to import.
        attribute: An attribute that must be callable on the module, or None.
        handler: The Lambda handler setting, named in the failure message.
        python: The interpreter to run the probe with.
        env: The probe's environment.
        top: How many imports the summary lists.

    Returns:
        The probe's exit code, zero when the module imported and the attribute, if any, is callable.
    """
    probe = f"import {module} as module\n"
    if attribute is not None:
        probe += (
            "import sys\n"
            f"target = getattr(module, {attribute!r}, None)\n"
            "if target is None or not callable(target):\n"
            f"    sys.exit('handler {handler} is missing or not callable')\n"
        )
    completed = subprocess.run(
        [python, "-X", "importtime", "-c", probe],
        cwd=tempfile.gettempdir(),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    rows = parse_importtime(completed.stderr)
    other_stderr = "\n".join(line for line in completed.stderr.splitlines() if not IMPORTTIME_LINE.match(line))
    summary = render_summary(module, rows, top, completed.returncode, other_stderr)
    print(summary)
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a") as handle:
            handle.write(summary + "\n")
    if completed.returncode != 0:
        print(other_stderr, file=sys.stderr)
    return completed.returncode


def importtime(args: argparse.Namespace) -> int:
    """Import every target module under -X importtime and write the slowest imports to the job summary.

    Every target is probed even after one fails, so a single run reports all broken entrypoints.

    Args:
        args: Parsed importtime arguments.

    Returns:
        Zero when every module imported and, for a module.attribute handler with no import
        targets, the attribute is callable; otherwise the first failing probe's exit code.

    Raises:
        BuildError: The handler, an import target or an import-env line is malformed.
    """
    targets = resolve_import_targets(args.handler, import_target_names(args.import_targets))
    stage = Path(args.stage_dir).resolve()
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PYTHON", "VIRTUAL_ENV"))}
    env.update(import_env(args.env))
    env["PYTHONPATH"] = str(stage)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    failures: list[tuple[str, int]] = []
    for module, attribute in targets:
        returncode = probe_import(module, attribute, args.handler, args.python, env, args.top)
        if returncode != 0:
            failures.append((module, returncode))
    if failures:
        print(f"::error::{len(failures)} of {len(targets)} import targets failed: {', '.join(module for module, _ in failures)}.", file=sys.stderr)
        return failures[0][1]
    return 0


def render_summary(module: str, rows: list[tuple[int, int, int, str]], top: int, returncode: int, other_stderr: str) -> str:
    """Render the import timing as Markdown.

    Args:
        module: The dotted module the probe imported.
        rows: Parsed importtime rows.
        top: How many imports to list.
        returncode: The probe's exit code.
        other_stderr: Non-timing standard error, shown when the import failed.

    Returns:
        The Markdown section.
    """
    lines = [f"### Import time for `{module}`", ""]
    if returncode != 0:
        lines += ["Importing the module failed:", "", "```", other_stderr.strip()[-4000:], "```", ""]
    target_row = next((row for row in rows if row[3] == module), None)
    if target_row:
        lines += [f"Cumulative import: **{target_row[0] / 1000:.1f} ms** across {len(rows)} modules.", ""]
    lines += ["| Cumulative ms | Self ms | Depth | Module |", "| ---: | ---: | ---: | --- |"]
    for cumulative_us, self_us, depth, name in sorted(rows, key=lambda row: (-row[0], row[3]))[:top]:
        lines.append(f"| {cumulative_us / 1000:.1f} | {self_us / 1000:.1f} | {depth} | `{name}` |")
    return "\n".join(lines)


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Arguments after the program name.

    Returns:
        The parsed namespace, with command set to build, importtime, upload-plan or seed-bootstrap.
    """
    parser = argparse.ArgumentParser(description="Build a deterministic Python Lambda zip.")
    commands = parser.add_subparsers(dest="command", required=True)

    build_parser = commands.add_parser("build")
    build_parser.add_argument("--lockfile", required=True)
    build_parser.add_argument("--source", action="append", required=True)
    build_parser.add_argument("--handler", required=True)
    build_parser.add_argument("--import-target", "--import-targets", dest="import_targets", action="append", default=[])
    build_parser.add_argument("--out-dir", required=True)
    build_parser.add_argument("--python-version", default="3.13")
    build_parser.add_argument("--python-platform", default="aarch64-manylinux_2_28")
    build_parser.add_argument("--max-unzipped-mb", type=float, default=200)
    build_parser.add_argument("--keep-aws-sdk", default="auto")
    build_parser.add_argument("--upgrade-package", action="append", default=[])
    build_parser.add_argument("--export-arg", action="append", default=[])
    build_parser.add_argument("--exclude", action="append", default=[])
    build_parser.add_argument("--compile-bytecode", choices=("true", "false"), default="true")
    build_parser.add_argument("--compile-python", default=sys.executable)
    build_parser.add_argument("--commit-sha", default="")

    importtime_parser = commands.add_parser("importtime")
    importtime_parser.add_argument("--stage-dir", required=True)
    importtime_parser.add_argument("--handler", required=True)
    importtime_parser.add_argument("--import-target", "--import-targets", dest="import_targets", action="append", default=[])
    importtime_parser.add_argument("--python", default=sys.executable)
    importtime_parser.add_argument("--top", type=int, default=25)
    importtime_parser.add_argument("--env", action="append", default=[])

    plan_parser = commands.add_parser("upload-plan")
    plan_parser.add_argument("--upload", choices=("true", "false"), required=True)
    plan_parser.add_argument("--require-bucket", choices=("true", "false"), default="false")
    plan_parser.add_argument("--bucket", default="")
    plan_parser.add_argument("--bucket-variable", default="LAMBDA_ARTIFACT_BUCKET")
    plan_parser.add_argument("--environment", default="")
    plan_parser.add_argument("--role", default="")
    plan_parser.add_argument("--role-variable", default="AWS_DEPLOY_ROLE_ARN")
    plan_parser.add_argument("--codeartifact-domain", default="")

    seed_parser = commands.add_parser("seed-bootstrap")
    seed_parser.add_argument("--bucket", required=True)
    seed_parser.add_argument("--source-key", required=True)
    seed_parser.add_argument("--bootstrap-key", default="")
    seed_parser.add_argument("--region", required=True)

    return parser.parse_args(argv)


def upload_plan(args: argparse.Namespace) -> UploadPlan:
    """Build the upload plan from parsed upload-plan arguments.

    Args:
        args: Parsed upload-plan arguments.

    Returns:
        The upload plan.

    Raises:
        BuildError: The plan's checks fail.
    """
    return plan_upload(
        upload=args.upload == "true",
        require_bucket=args.require_bucket == "true",
        bucket=args.bucket,
        bucket_variable=args.bucket_variable,
        environment=args.environment,
        role=args.role,
        role_variable=args.role_variable,
        codeartifact_domain=args.codeartifact_domain,
    )


def main(argv: list[str], runner: Runner = aws_runner) -> int:
    """Run the build, importtime, upload-plan or seed-bootstrap command.

    Args:
        argv: Arguments after the program name.
        runner: Runs the AWS CLI commands of seed-bootstrap.

    Returns:
        The process exit code.
    """
    args = parse_args(argv)
    try:
        if args.command == "build":
            write_outputs(build(args).outputs())
            return 0
        if args.command == "upload-plan":
            write_outputs(upload_plan(args).outputs())
            return 0
        if args.command == "seed-bootstrap":
            write_outputs(seed_bootstrap(args.bucket, args.source_key, args.bootstrap_key, args.region, runner).outputs())
            return 0
        return importtime(args)
    except BuildError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
