"""Behaviour of tools/python-lambda-zip/build_lambda_zip.py, the packager behind python-lambda-zip.yml."""

import hashlib
import marshal
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "python-lambda-zip"))

import build_lambda_zip as subject  # noqa: E402

UV_LOCK = """
version = 1

[[package]]
name = "demo"
version = "0.1.0"
source = {{ virtual = "." }}
dependencies = [{deps}]

[package.metadata]
requires-dist = [{requires}]

[[package]]
name = "boto3"
version = "1.0.0"
source = {{ registry = "https://pypi.org/simple" }}
"""


def write_uv_lock(directory: Path, requires: list[str]) -> Path:
    """Write a minimal uv.lock whose root package declares the given names.

    Args:
        directory: Where the lock is written.
        requires: Distribution names the root package declares.

    Returns:
        The lock path.
    """
    lock = directory / "uv.lock"
    entries = ", ".join(f'{{ name = "{name}" }}' for name in requires)
    lock.write_text(UV_LOCK.format(deps=entries, requires=entries))
    return lock


def make_tree(root: Path, files: dict[str, bytes]) -> None:
    """Create files under a root.

    Args:
        root: The directory files are created under.
        files: Relative paths mapped to their contents.
    """
    for relative, data in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


class HandlerTests(unittest.TestCase):
    """split_handler."""
    def test_splits_module_and_attribute(self):
        """It splits module and attribute."""
        self.assertEqual(subject.split_handler("app.main.handler"), ("app.main", "handler"))

    def test_rejects_a_bare_name(self):
        """It rejects a bare name."""
        with self.assertRaises(subject.BuildError):
            subject.split_handler("handler")

    def test_rejects_a_colon_form(self):
        """It rejects a colon form."""
        with self.assertRaises(subject.BuildError):
            subject.split_handler("app.main:handler")


class ImportTargetTests(unittest.TestCase):
    """is_file_handler and resolve_import_target."""
    def test_tells_file_handlers_from_dotted_ones(self):
        """It treats run.sh, paths and bare names as files and module.attr as Python."""
        self.assertTrue(subject.is_file_handler("run.sh"))
        self.assertTrue(subject.is_file_handler("bin/run"))
        self.assertTrue(subject.is_file_handler("bootstrap"))
        self.assertFalse(subject.is_file_handler("app.main.handler"))

    def test_an_explicit_target_wins_with_no_callable_check(self):
        """It imports the explicit target and checks no attribute."""
        self.assertEqual(subject.resolve_import_target("run.sh", "app.domains.public.entrypoint"), ("app.domains.public.entrypoint", None))

    def test_derives_the_target_from_a_dotted_handler(self):
        """It falls back to the handler's module and attribute."""
        self.assertEqual(subject.resolve_import_target("app.main.handler", ""), ("app.main", "handler"))

    def test_requires_a_target_for_a_file_handler(self):
        """It refuses a file handler with no import target."""
        with self.assertRaises(subject.BuildError):
            subject.resolve_import_target("run.sh", "")

    def test_rejects_a_malformed_target(self):
        """It refuses a target that is not a dotted module path."""
        with self.assertRaises(subject.BuildError):
            subject.resolve_import_target("run.sh", "python -m app")

    def test_names_split_on_whitespace_and_drop_repeats(self):
        """It merges the alias and the list, splitting on any whitespace and keeping first-seen order."""
        names = subject.import_target_names(["app.api", "app.worker  app.api\napp.jobs", ""])
        self.assertEqual(names, ["app.api", "app.worker", "app.jobs"])

    def test_resolves_every_listed_target_with_no_callable_check(self):
        """It imports each listed module and checks no attribute."""
        self.assertEqual(
            subject.resolve_import_targets("run.sh", ["app.api", "app.worker"]),
            [("app.api", None), ("app.worker", None)],
        )

    def test_with_no_targets_it_falls_back_to_the_handler(self):
        """It keeps the single dotted-handler target when no names are given."""
        self.assertEqual(subject.resolve_import_targets("app.main.handler", []), [("app.main", "handler")])
        with self.assertRaisesRegex(subject.BuildError, "import-targets"):
            subject.resolve_import_targets("run.sh", [])

    def test_rejects_any_malformed_listed_target(self):
        """It refuses the list when one name is not a dotted module path."""
        with self.assertRaises(subject.BuildError):
            subject.resolve_import_targets("run.sh", ["app.api", "-m"])


class CheckHandlerTests(unittest.TestCase):
    """check_handler, and that a run.sh from the sources keeps 0755 in the zip."""
    def stage_with_run_sh(self, scratch: str, mode: int) -> Path:
        """Copy a source tree holding run.sh into a stage directory.

        Args:
            scratch: A temporary directory.
            mode: The permission bits to give run.sh in the source tree.

        Returns:
            The stage directory.
        """
        source = Path(scratch) / "src"
        make_tree(source, {"run.sh": b"#!/bin/sh\nexec python -m app.entrypoint\n", "app/__init__.py": b"", "app/entrypoint.py": b""})
        (source / "run.sh").chmod(mode)
        stage = Path(scratch) / "stage"
        stage.mkdir()
        subject.copy_sources([source / "run.sh", source / "app"], stage)
        return stage

    def test_run_sh_stays_0755_in_the_zip(self):
        """It passes an executable run.sh and writes it to the zip as 0755 with a fixed external_attr."""
        with tempfile.TemporaryDirectory() as scratch:
            stage = self.stage_with_run_sh(scratch, 0o755)
            subject.check_handler(stage, "run.sh")
            subject.check_module_source(stage, "app.entrypoint")
            zip_path = Path(scratch) / "out.zip"
            subject.write_deterministic_zip(subject.collect_files(stage), zip_path)
            with zipfile.ZipFile(zip_path) as archive:
                info = archive.getinfo("run.sh")
                entrypoint = archive.getinfo("app/entrypoint.py")
            self.assertEqual(info.external_attr, (stat.S_IFREG | 0o755) << 16)
            self.assertEqual(entrypoint.external_attr, (stat.S_IFREG | 0o644) << 16)
            self.assertEqual(info.create_system, 3)

    def test_rejects_a_run_sh_that_is_not_executable(self):
        """It fails the build when run.sh lacks the execute bit."""
        with tempfile.TemporaryDirectory() as scratch:
            stage = self.stage_with_run_sh(scratch, 0o644)
            with self.assertRaisesRegex(subject.BuildError, "not executable"):
                subject.check_handler(stage, "run.sh")

    def test_rejects_a_missing_handler_file(self):
        """It fails the build when the handler file is not in the package."""
        with tempfile.TemporaryDirectory() as scratch:
            stage = self.stage_with_run_sh(scratch, 0o755)
            with self.assertRaisesRegex(subject.BuildError, "not a regular file"):
                subject.check_handler(stage, "bin/start.sh")

    def test_rejects_a_handler_outside_the_package(self):
        """It fails the build when the handler path escapes the package."""
        with tempfile.TemporaryDirectory() as scratch:
            stage = self.stage_with_run_sh(scratch, 0o755)
            with self.assertRaisesRegex(subject.BuildError, "outside the package"):
                subject.check_handler(stage, "../src/run.sh")

    def test_checks_the_module_of_a_dotted_handler(self):
        """It fails the build when a dotted handler's module is missing."""
        with tempfile.TemporaryDirectory() as scratch:
            stage = self.stage_with_run_sh(scratch, 0o755)
            subject.check_handler(stage, "app.entrypoint.handler")
            with self.assertRaisesRegex(subject.BuildError, "app.nope"):
                subject.check_handler(stage, "app.nope.handler")


class ExpandLinesTests(unittest.TestCase):
    """expand_lines."""

    def test_splits_multi_line_and_repeated_values(self):
        """It splits multi line and repeated values."""
        self.assertEqual(subject.expand_lines(["backend/app\n  \n shared \n", "extra"]), ["backend/app", "shared", "extra"])


class AwsSdkTests(unittest.TestCase):
    """resolve_keep_aws_sdk."""
    def test_auto_keeps_a_declared_boto3_in_uv_lock(self):
        """It auto keeps a declared boto3 in uv lock."""
        with tempfile.TemporaryDirectory() as scratch:
            lock = write_uv_lock(Path(scratch), ["boto3", "fastapi"])
            self.assertTrue(subject.resolve_keep_aws_sdk("auto", lock))

    def test_auto_strips_a_transitive_boto3_in_uv_lock(self):
        """It auto strips a transitive boto3 in uv lock."""
        with tempfile.TemporaryDirectory() as scratch:
            lock = write_uv_lock(Path(scratch), ["fastapi"])
            self.assertFalse(subject.resolve_keep_aws_sdk("auto", lock))

    def test_auto_reads_requirements(self):
        """It auto reads requirements."""
        with tempfile.TemporaryDirectory() as scratch:
            requirements = Path(scratch) / "requirements.txt"
            requirements.write_text("--index-url https://example\nBotocore==1.2.3 \\\n    --hash=sha256:00\nfastapi==1\n")
            self.assertTrue(subject.resolve_keep_aws_sdk("auto", requirements))
            requirements.write_text("fastapi==1\n")
            self.assertFalse(subject.resolve_keep_aws_sdk("auto", requirements))

    def test_explicit_modes_win(self):
        """It explicit modes win."""
        with tempfile.TemporaryDirectory() as scratch:
            lock = write_uv_lock(Path(scratch), ["boto3"])
            self.assertFalse(subject.resolve_keep_aws_sdk("false", lock))
            self.assertTrue(subject.resolve_keep_aws_sdk("true", lock))


class StripTests(unittest.TestCase):
    """strip_tree."""
    def tree(self, root: Path) -> None:
        """Populate a package with every kind of entry strip_tree handles.

        Args:
            root: The package directory.
        """
        make_tree(
            root,
            {
                "boto3/__init__.py": b"",
                "boto3-1.0.0.dist-info/METADATA": b"",
                "botocore/__init__.py": b"",
                "s3transfer/__init__.py": b"",
                "pkg/__init__.py": b"",
                "pkg/tests/test_pkg.py": b"",
                "pkg/__pycache__/x.cpython-313.pyc": b"",
                "pkg/stray.pyc": b"",
                "pkg/data/keep.txt": b"",
                "app/main.py": b"",
                "app/docs/readme.md": b"",
            },
        )

    def test_strips_tests_caches_and_aws_sdk(self):
        """It strips tests caches and aws sdk."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            self.tree(root)
            subject.strip_tree(root, keep_aws_sdk=False, exclude_patterns=["app/docs"])
            remaining = sorted(name for name, _ in subject.collect_files(root))
            self.assertEqual(remaining, ["app/main.py", "pkg/__init__.py", "pkg/data/keep.txt"])

    def test_keeps_aws_sdk_when_asked(self):
        """It keeps aws sdk when asked."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            self.tree(root)
            subject.strip_tree(root, keep_aws_sdk=True, exclude_patterns=[])
            remaining = {name for name, _ in subject.collect_files(root)}
            self.assertIn("boto3/__init__.py", remaining)
            self.assertIn("botocore/__init__.py", remaining)


class InstallLeftoverTests(unittest.TestCase):
    """remove_install_leftovers, and that it runs before the sources are copied."""

    def test_removes_the_lock_and_script_launchers_but_keeps_metadata(self):
        """It removes .lock and bin/ and keeps every dist-info file, RECORD included."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            make_tree(
                root,
                {
                    ".lock": b"",
                    "bin/fastapi": b"#!/runner/python\n",
                    "fastapi/__init__.py": b"",
                    "fastapi-1.0.dist-info/METADATA": b"",
                    "fastapi-1.0.dist-info/RECORD": b"",
                    "fastapi-1.0.dist-info/entry_points.txt": b"",
                },
            )
            self.assertEqual(subject.remove_install_leftovers(root), [".lock", "bin"])
            remaining = sorted(name for name, _ in subject.collect_files(root))
            self.assertEqual(
                remaining,
                [
                    "fastapi-1.0.dist-info/METADATA",
                    "fastapi-1.0.dist-info/RECORD",
                    "fastapi-1.0.dist-info/entry_points.txt",
                    "fastapi/__init__.py",
                ],
            )

    def test_keeps_an_importable_bin_package(self):
        """It leaves a bin/ that holds __init__.py."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            make_tree(root, {"bin/__init__.py": b""})
            self.assertEqual(subject.remove_install_leftovers(root), [])
            self.assertTrue((root / "bin/__init__.py").is_file())

    def test_a_source_named_bin_survives_the_build(self):
        """It cleans the install before copy_sources, so a caller's bin/ source stays in the zip."""
        with tempfile.TemporaryDirectory() as scratch:
            base = Path(scratch)
            project = base / "backend"
            make_tree(
                project,
                {
                    "pyproject.toml": b"[project]\nname = 'demo'\nversion = '0.1.0'\n",
                    "requirements.txt": b"",
                    "bin/start": b"#!/bin/sh\n",
                    "app/__init__.py": b"",
                    "app/main.py": b"def handler(event, context):\n    return event\n",
                },
            )

            def fake_install(requirements, has_hashes, target, python_version, python_platform, cwd):
                """Stand in for uv pip install --target.

                Args:
                    requirements: Unused.
                    has_hashes: Unused.
                    target: The package directory.
                    python_version: Unused.
                    python_platform: Unused.
                    cwd: Unused.
                """
                make_tree(target, {".lock": b"", "bin/uvicorn": b"#!/runner/python\n", "uvicorn/__init__.py": b""})

            original = subject.install_dependencies
            subject.install_dependencies = fake_install
            try:
                args = subject.parse_args(
                    [
                        "build",
                        "--lockfile", str(project / "requirements.txt"),
                        "--source", f"{project / 'app'}\n{project / 'bin'}",
                        "--handler", "app.main.handler",
                        "--out-dir", str(base / "out"),
                        "--compile-bytecode", "false",
                    ]
                )
                result = subject.build(args)
            finally:
                subject.install_dependencies = original
            with zipfile.ZipFile(result.zip_path) as archive:
                names = sorted(archive.namelist())
            self.assertEqual(names, ["app/__init__.py", "app/main.py", "bin/start", "uvicorn/__init__.py"])


class ZipExecutableTests(unittest.TestCase):
    """packaged_scripts, check_zip_executables, and the build failing on a script without its execute bit."""

    def build_project(self, base: Path, modes: dict[str, int], extra: list[str] | None = None) -> "subject.BuildResult":
        """Build a CarModPicker-shaped project with run.sh and run_worker.sh beside app/.

        Args:
            base: A directory the project and output are created under.
            modes: Permission bits for files in the project, by project-relative path.
            extra: Further build arguments.

        Returns:
            The build result.
        """
        project = base / "backend"
        make_tree(
            project,
            {
                "requirements.txt": b"",
                "run.sh": b"#!/bin/sh\nexec python -m app.api\n",
                "run_worker.sh": b"#!/bin/sh\nexec python -m app.worker\n",
                "app/__init__.py": b"",
                "app/api.py": b"",
                "app/worker.py": b"",
                "app/migrate.sh": b"#!/bin/sh\n",
            },
        )
        for name in ("run.sh", "run_worker.sh", "app/migrate.sh"):
            (project / name).chmod(modes.get(name, 0o755))

        def fake_install(requirements, has_hashes, target, python_version, python_platform, cwd):
            """Stand in for uv pip install --target.

            Args:
                requirements: Unused.
                has_hashes: Unused.
                target: The package directory.
                python_version: Unused.
                python_platform: Unused.
                cwd: Unused.
            """
            make_tree(target, {"dep/__init__.py": b""})

        original = subject.install_dependencies
        subject.install_dependencies = fake_install
        try:
            args = subject.parse_args(
                [
                    "build",
                    "--lockfile", str(project / "requirements.txt"),
                    "--source", f"{project / 'app'}\n{project / 'run.sh'}\n{project / 'run_worker.sh'}",
                    "--handler", "run.sh",
                    "--import-target", "app.api",
                    "--import-targets", "app.worker",
                    "--out-dir", str(base / "out"),
                    "--compile-bytecode", "false",
                    *(extra or []),
                ]
            )
            return subject.build(args)
        finally:
            subject.install_dependencies = original

    def write_zip(self, path: Path, entries: dict[str, int]) -> None:
        """Write a zip whose entries carry the given modes in their external attributes.

        Args:
            path: Where the zip is written.
            entries: Archive names mapped to permission bits.
        """
        with zipfile.ZipFile(path, "w") as archive:
            for name, mode in entries.items():
                info = zipfile.ZipInfo(name, date_time=subject.ZIP_EPOCH)
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | mode) << 16
                archive.writestr(info, b"#!/bin/sh\n")

    def test_lists_root_scripts_of_file_and_directory_sources(self):
        """It takes a .sh source as is and the .sh files directly inside a directory source, not deeper ones."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            make_tree(root, {"run.sh": b"", "README": b"", "app/start.sh": b"", "app/tools/deep.sh": b"", "app/main.py": b""})
            scripts = subject.packaged_scripts([root / "app", root / "run.sh", root / "README"])
            self.assertEqual(scripts, ["app/start.sh", "run.sh"])

    def test_a_good_build_reports_every_checked_script(self):
        """It passes when the handler and every root script are 0755 inside the zip."""
        with tempfile.TemporaryDirectory() as scratch:
            result = self.build_project(Path(scratch), {})
            with zipfile.ZipFile(result.zip_path) as archive:
                modes = {name: archive.getinfo(name).external_attr >> 16 & 0o777 for name in ("run.sh", "run_worker.sh", "app/migrate.sh")}
            self.assertEqual(modes, {"run.sh": 0o755, "run_worker.sh": 0o755, "app/migrate.sh": 0o755})

    def test_the_build_fails_when_a_worker_script_lacks_the_execute_bit(self):
        """It fails the build when run_worker.sh, which is not the handler, is packaged as 0644."""
        with tempfile.TemporaryDirectory() as scratch, self.assertRaisesRegex(subject.BuildError, r"^run_worker\.sh is not executable in the built zip"):
            self.build_project(Path(scratch), {"run_worker.sh": 0o644})

    def test_the_build_fails_when_a_directory_root_script_lacks_the_execute_bit(self):
        """It fails the build when a .sh at the root of a directory source is packaged as 0644."""
        with tempfile.TemporaryDirectory() as scratch, self.assertRaisesRegex(subject.BuildError, r"app/migrate\.sh"):
            self.build_project(Path(scratch), {"app/migrate.sh": 0o644})

    def test_a_script_removed_by_exclude_patterns_is_not_required(self):
        """It skips a listed script that exclude-patterns removed from the package."""
        with tempfile.TemporaryDirectory() as scratch:
            result = self.build_project(Path(scratch), {"app/migrate.sh": 0o644}, ["--exclude", "app/migrate.sh"])
            with zipfile.ZipFile(result.zip_path) as archive:
                self.assertNotIn("app/migrate.sh", archive.namelist())

    def test_reads_the_mode_from_the_zip_not_the_checkout(self):
        """It fails on a zip entry stored as 0644 whatever the files on disk say."""
        with tempfile.TemporaryDirectory() as scratch:
            zip_path = Path(scratch) / "package.zip"
            self.write_zip(zip_path, {"run.sh": 0o644, "run_worker.sh": 0o755})
            with self.assertRaisesRegex(subject.BuildError, r"^run\.sh is not executable"):
                subject.check_zip_executables(zip_path, "run.sh", ["run_worker.sh"])
            self.write_zip(zip_path, {"run.sh": 0o755, "run_worker.sh": 0o644, "app/start.sh": 0o600})
            with self.assertRaisesRegex(subject.BuildError, r"^app/start\.sh, run_worker\.sh are not executable"):
                subject.check_zip_executables(zip_path, "run.sh", ["run_worker.sh", "app/start.sh"])

    def test_a_dotted_handler_checks_only_the_scripts(self):
        """It requires nothing for a module.attribute handler and fails on a missing handler file."""
        with tempfile.TemporaryDirectory() as scratch:
            zip_path = Path(scratch) / "package.zip"
            self.write_zip(zip_path, {"app/main.py": 0o644})
            self.assertEqual(subject.check_zip_executables(zip_path, "app.main.handler", ["run_worker.sh"]), [])
            with self.assertRaisesRegex(subject.BuildError, "not in the built zip"):
                subject.check_zip_executables(zip_path, "run.sh", [])


RUNNING_VERSION = f"{sys.version_info[0]}.{sys.version_info[1]}"
CACHE_TAG = sys.implementation.cache_tag
UNCHECKED_HASH_FLAGS = 0b01


class BytecodeTests(unittest.TestCase):
    """Bytecode compilation in build and compile_bytecode."""

    def build_once(self, base: Path, extra: list[str] | None = None) -> "subject.BuildResult":
        """Build a small package with a faked dependency install.

        Args:
            base: A directory the project and output are created under.
            extra: Further build arguments.

        Returns:
            The build result.
        """
        project = base / "backend"
        make_tree(
            project,
            {
                "requirements.txt": b"",
                "app/__init__.py": b"",
                "app/main.py": b"NAMES = frozenset({'alpha', 'beta', 'gamma', 'delta'})\n\ndef handler(event, context):\n    return event in {'a', 'b', 'c'}\n",
                "app/tests/test_main.py": b"def test():\n    pass\n",
            },
        )

        def fake_install(requirements, has_hashes, target, python_version, python_platform, cwd):
            """Stand in for uv pip install --target.

            Args:
                requirements: Unused.
                has_hashes: Unused.
                target: The package directory.
                python_version: Unused.
                python_platform: Unused.
                cwd: Unused.
            """
            make_tree(
                target,
                {
                    "dep/__init__.py": b"from dep.core import VALUE\n",
                    "dep/core.py": b"VALUE = {'x': 1, 'y': 2}\n",
                    "dep/__pycache__/stale.cpython-39.pyc": b"stale",
                    "dep/broken.py": b"print 'python 2'\n",
                },
            )

        original = subject.install_dependencies
        subject.install_dependencies = fake_install
        try:
            args = subject.parse_args(
                [
                    "build",
                    "--lockfile", str(project / "requirements.txt"),
                    "--source", str(project / "app"),
                    "--handler", "app.main.handler",
                    "--out-dir", str(base / "out"),
                    "--python-version", RUNNING_VERSION,
                    *(extra or []),
                ]
            )
            return subject.build(args)
        finally:
            subject.install_dependencies = original

    def test_ships_unchecked_hash_bytecode_for_app_and_dependencies(self):
        """It adds unchecked-hash pycs beside the sources, pointing at /var/task, and drops stale ones."""
        with tempfile.TemporaryDirectory() as scratch:
            result = self.build_once(Path(scratch))
            with zipfile.ZipFile(result.zip_path) as archive:
                names = set(archive.namelist())
                main_pyc = archive.read(f"app/__pycache__/main.{CACHE_TAG}.pyc")
        self.assertIn("app/main.py", names)
        self.assertIn(f"app/__pycache__/__init__.{CACHE_TAG}.pyc", names)
        self.assertIn(f"dep/__pycache__/__init__.{CACHE_TAG}.pyc", names)
        self.assertIn(f"dep/__pycache__/core.{CACHE_TAG}.pyc", names)
        self.assertNotIn("dep/__pycache__/stale.cpython-39.pyc", names)
        self.assertNotIn(f"dep/__pycache__/broken.{CACHE_TAG}.pyc", names)
        self.assertIn("dep/broken.py", names)
        self.assertFalse(any("tests" in name for name in names))
        self.assertEqual(result.bytecode_files, 4)
        self.assertEqual(int.from_bytes(main_pyc[4:8], "little"), UNCHECKED_HASH_FLAGS)
        self.assertEqual(marshal.loads(main_pyc[16:]).co_filename, "/var/task/app/main.py")

    def test_two_builds_of_the_same_input_are_byte_identical(self):
        """It gives the same zip bytes from different directories, mtimes and hash seeds."""
        with tempfile.TemporaryDirectory() as first_scratch, tempfile.TemporaryDirectory() as second_scratch:
            first = self.build_once(Path(first_scratch) / "one")
            os.environ["PYTHONHASHSEED"] = "12345"
            try:
                second = self.build_once(Path(second_scratch) / "elsewhere" / "two")
            finally:
                del os.environ["PYTHONHASHSEED"]
            first_bytes = first.zip_path.read_bytes()
            second_bytes = second.zip_path.read_bytes()
        self.assertGreater(first.bytecode_files, 0)
        self.assertEqual(first.content_hash, second.content_hash)
        self.assertEqual(first.zip_sha256_base64, second.zip_sha256_base64)
        self.assertEqual(first_bytes, second_bytes)

    def test_the_bytecode_counts_against_the_size_limit(self):
        """It includes the pycs in the unzipped size."""
        with tempfile.TemporaryDirectory() as scratch:
            with_bytecode = self.build_once(Path(scratch) / "on")
            without_bytecode = self.build_once(Path(scratch) / "off", ["--compile-bytecode", "false"])
        self.assertGreater(with_bytecode.unzipped_bytes, without_bytecode.unzipped_bytes)

    def test_compile_bytecode_false_ships_sources_only(self):
        """It leaves every pyc out when compilation is off."""
        with tempfile.TemporaryDirectory() as scratch:
            result = self.build_once(Path(scratch), ["--compile-bytecode", "false"])
            with zipfile.ZipFile(result.zip_path) as archive:
                names = archive.namelist()
        self.assertEqual(result.bytecode_files, 0)
        self.assertFalse(any(name.endswith(".pyc") for name in names))

    def test_rejects_an_interpreter_that_does_not_match_the_runtime(self):
        """It refuses to compile with a Python whose minor version differs from python-version."""
        with tempfile.TemporaryDirectory() as scratch, self.assertRaisesRegex(subject.BuildError, "must be compiled by Python 2.7"):
            self.build_once(Path(scratch), ["--python-version", "2.7"])

    def test_target_minor_version_accepts_patch_versions(self):
        """It reduces major.minor.patch to major.minor and rejects anything else."""
        self.assertEqual(subject.target_minor_version("3.13.5"), "3.13")
        self.assertEqual(subject.target_minor_version("3.13"), "3.13")
        with self.assertRaises(subject.BuildError):
            subject.target_minor_version("3.x")

    def test_a_missing_interpreter_is_a_build_error(self):
        """It reports an interpreter it cannot run as a BuildError."""
        with self.assertRaisesRegex(subject.BuildError, "cannot run"):
            subject.interpreter_minor_version("/nonexistent/python3")


class UploadPlanTests(unittest.TestCase):
    """plan_upload and the upload-plan command."""

    def plan(self, **overrides) -> "subject.UploadPlan":
        """Call plan_upload with defaults for a bucket and role that are both set.

        Args:
            **overrides: plan_upload arguments to replace.

        Returns:
            The upload plan.
        """
        arguments = {
            "upload": True,
            "require_bucket": False,
            "bucket": "artifacts",
            "bucket_variable": "LAMBDA_ARTIFACT_BUCKET",
            "environment": "staging",
            "role": "arn:aws:iam::111111111111:role/deploy",
            "role_variable": "AWS_DEPLOY_ROLE_ARN",
            "codeartifact_domain": "webbpulse",
        }
        arguments.update(overrides)
        return subject.plan_upload(**arguments)

    def test_uploads_when_a_bucket_is_set(self):
        """It plans an upload to the bucket."""
        plan = self.plan()
        self.assertEqual(plan.outputs(), {"bucket": "artifacts", "skipped": "false", "reason": "", "needs-aws": "true"})

    def test_skips_softly_when_no_bucket_is_set(self):
        """It skips, empties the bucket and names the variable when neither input nor variable sets a bucket."""
        plan = self.plan(bucket="")
        self.assertTrue(plan.skipped)
        self.assertEqual(plan.bucket, "")
        self.assertIn("vars.LAMBDA_ARTIFACT_BUCKET", plan.reason)
        self.assertIn("staging", plan.reason)

    def test_require_bucket_keeps_the_hard_failure(self):
        """It fails when require_bucket is set and no bucket is."""
        with self.assertRaisesRegex(subject.BuildError, "LAMBDA_ARTIFACT_BUCKET"):
            self.plan(bucket="", require_bucket=True)

    def test_upload_false_skips_even_with_a_bucket(self):
        """It skips and reports an empty bucket when upload is false."""
        plan = self.plan(upload=False)
        self.assertEqual(plan.outputs(), {"bucket": "", "skipped": "true", "reason": "upload is false", "needs-aws": "true"})

    def test_a_skip_without_codeartifact_needs_no_role(self):
        """It needs no AWS credentials, and so no role, for a skipped upload from public PyPI."""
        plan = self.plan(bucket="", role="", codeartifact_domain="")
        self.assertFalse(plan.needs_aws)

    def test_a_skip_with_codeartifact_still_needs_a_role(self):
        """It fails when CodeArtifact needs credentials and no role is set."""
        with self.assertRaisesRegex(subject.BuildError, "AWS_DEPLOY_ROLE_ARN"):
            self.plan(bucket="", role="")

    def test_an_upload_needs_a_role(self):
        """It fails when an upload is planned and no role is set."""
        with self.assertRaisesRegex(subject.BuildError, "role-to-assume"):
            self.plan(role="", codeartifact_domain="")

    def test_an_unpublished_bucket_fails_naming_the_variable(self):
        """It fails, naming the bucket variable, when the bucket still holds Platform's placeholder."""
        with self.assertRaisesRegex(subject.BuildError, "vars.LAMBDA_ARTIFACT_BUCKET is unpublished on staging: apply the workspace"):
            self.plan(bucket="unpublished")

    def test_an_unpublished_bucket_is_ignored_when_nothing_uploads(self):
        """It does not check the bucket when upload is false."""
        self.assertTrue(self.plan(upload=False, bucket="unpublished").skipped)

    def test_an_unpublished_role_fails_naming_the_variable(self):
        """It fails, naming the role variable, when the role still holds Platform's placeholder."""
        with self.assertRaisesRegex(subject.BuildError, "vars.AWS_DEPLOY_ROLE_ARN is unpublished on staging: apply the workspace"):
            self.plan(role="unpublished")

    def test_an_unpublished_role_is_ignored_when_no_credentials_are_needed(self):
        """It does not check the role for a skipped upload from public PyPI."""
        self.assertFalse(self.plan(bucket="", role="unpublished", codeartifact_domain="").needs_aws)

    def test_a_role_that_is_not_an_arn_fails(self):
        """It fails when the role the job assumes is not an IAM role ARN."""
        for role in ("deploy", "arn:aws:iam::1:role/deploy", "arn:aws:s3:::bucket"):
            with self.subTest(role=role), self.assertRaisesRegex(subject.BuildError, "not an IAM role ARN"):
                self.plan(role=role)

    def test_a_partitioned_role_arn_with_a_path_passes(self):
        """It accepts a role ARN in another partition with a path."""
        self.assertFalse(self.plan(role="arn:aws-us-gov:iam::111111111111:role/ci/deploy").skipped)

    def test_the_command_writes_step_outputs(self):
        """It writes skipped and an empty bucket to GITHUB_OUTPUT and exits zero."""
        with tempfile.TemporaryDirectory() as scratch:
            output = Path(scratch) / "output"
            os.environ["GITHUB_OUTPUT"] = str(output)
            try:
                code = subject.main(["upload-plan", "--upload", "true", "--bucket", "", "--environment", "staging", "--role", "arn"])
            finally:
                del os.environ["GITHUB_OUTPUT"]
            self.assertEqual(code, 0)
            lines = output.read_text().splitlines()
            self.assertIn("bucket=", lines)
            self.assertIn("skipped=true", lines)
            self.assertIn("needs-aws=false", lines)

    def test_the_command_fails_when_the_bucket_is_required(self):
        """It exits non-zero when require-bucket is true and no bucket is set."""
        self.assertEqual(subject.main(["upload-plan", "--upload", "true", "--require-bucket", "true", "--role", "arn"]), 1)


HEAD_NOT_FOUND = "An error occurred (404) when calling the HeadObject operation: Not Found"
HEAD_FORBIDDEN = "An error occurred (403) when calling the HeadObject operation: Forbidden"
BOOTSTRAP_KEY = "lambda/demo-api/bootstrap.zip"
SOURCE_KEY = "lambda/demo-api/abc123.zip"


class FakeS3:
    """Answers head-object from a canned (exit code, stderr) and records every command."""

    def __init__(self, head: tuple[int, str], copy: tuple[int, str] = (0, "")) -> None:
        """Store the answers.

        Args:
            head: Exit code and stderr head-object returns.
            copy: Exit code and stderr copy-object returns.
        """
        self.head = head
        self.copy = copy
        self.calls: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        """Answer one command.

        Args:
            command: The AWS CLI command.

        Returns:
            The canned process result for head-object or copy-object.
        """
        arguments = list(command)
        self.calls.append(arguments)
        code, stderr = self.head if arguments[2] == "head-object" else self.copy
        return subprocess.CompletedProcess(arguments, code, stdout="{}" if code == 0 else "", stderr=stderr)

    def operations(self) -> list[str]:
        """List the s3api operations called, in order.

        Returns:
            The operation names.
        """
        return [call[2] for call in self.calls]


class SeedBootstrapTests(unittest.TestCase):
    """seed_bootstrap and the seed-bootstrap command."""

    def seed(self, fake: FakeS3, bootstrap_key: str = BOOTSTRAP_KEY) -> subject.SeedResult:
        """Call seed_bootstrap against the fake.

        Args:
            fake: The fake AWS CLI.
            bootstrap_key: The key to seed.

        Returns:
            The seed result.
        """
        return subject.seed_bootstrap("bucket", SOURCE_KEY, bootstrap_key, "us-west-2", fake)

    def test_a_missing_key_is_seeded(self) -> None:
        """It copies the zip to the bootstrap key when HeadObject answers 404."""
        fake = FakeS3(head=(254, HEAD_NOT_FOUND))
        result = self.seed(fake)
        self.assertTrue(result.seeded)
        self.assertEqual(fake.operations(), ["head-object", "copy-object"])
        copy = fake.calls[1]
        self.assertEqual(copy[copy.index("--key") + 1], BOOTSTRAP_KEY)
        self.assertEqual(copy[copy.index("--copy-source") + 1], f"bucket/{SOURCE_KEY}")

    def test_a_no_such_key_answer_is_seeded(self) -> None:
        """It treats NoSuchKey as missing too."""
        fake = FakeS3(head=(254, "An error occurred (NoSuchKey) when calling the HeadObject operation: Not Found"))
        self.assertTrue(self.seed(fake).seeded)

    def test_an_existing_key_is_left_untouched(self) -> None:
        """It never copies over a bootstrap key that already exists."""
        fake = FakeS3(head=(0, ""))
        result = self.seed(fake)
        self.assertFalse(result.seeded)
        self.assertEqual(fake.operations(), ["head-object"])

    def test_other_head_errors_fail(self) -> None:
        """It fails, without copying, when HeadObject fails for another reason."""
        fake = FakeS3(head=(254, HEAD_FORBIDDEN))
        with self.assertRaisesRegex(subject.BuildError, r"\(403\)"):
            self.seed(fake)
        self.assertEqual(fake.operations(), ["head-object"])

    def test_a_head_failure_with_no_stderr_fails(self) -> None:
        """It fails when HeadObject exits non-zero with nothing on stderr."""
        with self.assertRaisesRegex(subject.BuildError, "exit code 255"):
            self.seed(FakeS3(head=(255, "")))

    def test_a_failed_copy_fails(self) -> None:
        """It fails when the copy itself fails."""
        fake = FakeS3(head=(254, HEAD_NOT_FOUND), copy=(254, "An error occurred (AccessDenied) when calling the CopyObject operation"))
        with self.assertRaisesRegex(subject.BuildError, "AccessDenied"):
            self.seed(fake)

    def test_an_empty_key_calls_nothing(self) -> None:
        """It seeds nothing and calls no AWS command when no bootstrap key is set."""
        fake = FakeS3(head=(0, ""))
        self.assertFalse(self.seed(fake, bootstrap_key="").seeded)
        self.assertEqual(fake.calls, [])

    def test_a_slash_bounded_key_fails(self) -> None:
        """It rejects a key with a leading or trailing slash before calling S3."""
        fake = FakeS3(head=(0, ""))
        for key in ("/lambda/bootstrap.zip", "lambda/demo-api/"):
            with self.subTest(key=key), self.assertRaisesRegex(subject.BuildError, "slash"):
                self.seed(fake, bootstrap_key=key)
        self.assertEqual(fake.calls, [])

    def run_command(self, fake: FakeS3) -> tuple[int, list[str]]:
        """Run the seed-bootstrap command with GITHUB_OUTPUT pointed at a scratch file.

        Args:
            fake: The fake AWS CLI.

        Returns:
            The exit code and the lines written to GITHUB_OUTPUT.
        """
        with tempfile.TemporaryDirectory() as scratch:
            output = Path(scratch) / "output"
            output.touch()
            os.environ["GITHUB_OUTPUT"] = str(output)
            try:
                code = subject.main(
                    ["seed-bootstrap", "--bucket", "bucket", "--source-key", SOURCE_KEY, "--bootstrap-key", BOOTSTRAP_KEY, "--region", "us-west-2"],
                    runner=fake,
                )
            finally:
                del os.environ["GITHUB_OUTPUT"]
            return code, output.read_text().splitlines()

    def test_the_command_reports_a_seed(self) -> None:
        """It writes seeded=true to GITHUB_OUTPUT when it seeds."""
        code, lines = self.run_command(FakeS3(head=(254, HEAD_NOT_FOUND)))
        self.assertEqual(code, 0)
        self.assertIn("seeded=true", lines)
        self.assertIn(f"bootstrap-key={BOOTSTRAP_KEY}", lines)

    def test_the_command_reports_an_existing_key(self) -> None:
        """It writes seeded=false to GITHUB_OUTPUT when the key exists."""
        code, lines = self.run_command(FakeS3(head=(0, "")))
        self.assertEqual(code, 0)
        self.assertIn("seeded=false", lines)

    def test_the_command_fails_on_other_errors(self) -> None:
        """It exits non-zero and writes no outputs when HeadObject is forbidden."""
        code, lines = self.run_command(FakeS3(head=(254, HEAD_FORBIDDEN)))
        self.assertEqual(code, 1)
        self.assertEqual(lines, [])


class ZipTests(unittest.TestCase):
    """write_deterministic_zip."""
    def build_zip(self, root: Path, files: dict[str, bytes], zip_name: str) -> tuple[str, bytes]:
        """Create a tree with an executable bin/run and zip it.

        Args:
            root: The tree directory.
            files: Relative paths mapped to their contents.
            zip_name: File name of the zip, written beside the tree.

        Returns:
            The content hash and the zip bytes.
        """
        make_tree(root, files)
        script = root / "bin/run"
        script.chmod(0o755)
        zip_path = root.parent / zip_name
        content_hash, _ = subject.write_deterministic_zip(subject.collect_files(root), zip_path)
        return content_hash, zip_path.read_bytes()

    def test_identical_trees_give_identical_bytes_whatever_the_mtime(self):
        """It identical trees give identical bytes whatever the mtime."""
        files = {"b.py": b"b", "a/__init__.py": b"a", "bin/run": b"#!/bin/sh\n"}
        with tempfile.TemporaryDirectory() as scratch:
            first_root = Path(scratch) / "one" / "tree"
            second_root = Path(scratch) / "two" / "tree"
            first_hash, first_bytes = self.build_zip(first_root, files, "one.zip")
            second_hash, second_bytes = self.build_zip(second_root, dict(reversed(files.items())), "two.zip")
            os.utime(second_root / "b.py", (1, 1))
            third_hash, _ = subject.write_deterministic_zip(subject.collect_files(second_root), Path(scratch) / "three.zip")
            self.assertEqual(first_hash, second_hash)
            self.assertEqual(first_hash, third_hash)
            self.assertEqual(hashlib.sha256(first_bytes).digest(), hashlib.sha256(second_bytes).digest())

    def test_entries_are_sorted_with_fixed_time_and_modes(self):
        """It entries are sorted with fixed time and modes."""
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / "tree"
            self.build_zip(root, {"z.py": b"", "a.py": b"", "bin/run": b""}, "out.zip")
            with zipfile.ZipFile(Path(scratch) / "out.zip") as archive:
                infos = archive.infolist()
            self.assertEqual([info.filename for info in infos], ["a.py", "bin/run", "z.py"])
            self.assertTrue(all(info.date_time == subject.ZIP_EPOCH for info in infos))
            modes = {info.filename: stat.S_IMODE(info.external_attr >> 16) for info in infos}
            self.assertEqual(modes, {"a.py": 0o644, "bin/run": 0o755, "z.py": 0o644})

    def test_content_change_changes_the_hash(self):
        """It content change changes the hash."""
        with tempfile.TemporaryDirectory() as scratch:
            first, _ = self.build_zip(Path(scratch) / "one" / "tree", {"a.py": b"1", "bin/run": b""}, "one.zip")
            second, _ = self.build_zip(Path(scratch) / "two" / "tree", {"a.py": b"2", "bin/run": b""}, "two.zip")
            self.assertNotEqual(first, second)


class ImporttimeTests(unittest.TestCase):
    """The importtime parsing, rendering and probe."""
    def test_parses_and_ranks(self):
        """It parses and ranks."""
        stderr = "\n".join(
            [
                "import time: self [us] | cumulative | imported package",
                "import time:       100 |        100 |   json.decoder",
                "import time:       200 |        300 | json",
                "import time:      1000 |       5000 | app.main",
                "Traceback: unrelated",
            ]
        )
        rows = subject.parse_importtime(stderr)
        self.assertEqual([row[3] for row in rows], ["json.decoder", "json", "app.main"])
        summary = subject.render_summary("app.main", rows, 2, 0, "")
        self.assertIn("**5.0 ms**", summary)
        self.assertIn("`app.main`", summary)
        self.assertNotIn("json.decoder", summary)

    def test_runs_a_real_probe(self):
        """It runs a real probe."""
        with tempfile.TemporaryDirectory() as scratch:
            stage = Path(scratch)
            make_tree(stage, {"app/__init__.py": b"", "app/main.py": b"import json\n\ndef handler(event, context):\n    return event\n"})
            args = subject.parse_args(["importtime", "--stage-dir", str(stage), "--handler", "app.main.handler", "--top", "5"])
            summary_path = stage / "summary.md"
            os.environ["GITHUB_STEP_SUMMARY"] = str(summary_path)
            try:
                self.assertEqual(subject.importtime(args), 0)
            finally:
                del os.environ["GITHUB_STEP_SUMMARY"]
            self.assertIn("Cumulative import", summary_path.read_text())
            missing = subject.parse_args(["importtime", "--stage-dir", str(stage), "--handler", "app.main.nope"])
            self.assertNotEqual(subject.importtime(missing), 0)

    def test_imports_the_target_for_a_run_sh_handler(self):
        """It imports the import target, not the handler, when the handler is a file."""
        with tempfile.TemporaryDirectory() as scratch:
            stage = Path(scratch)
            make_tree(stage, {"app/__init__.py": b"", "app/entrypoint.py": b"import json\n"})
            args = subject.parse_args(
                ["importtime", "--stage-dir", str(stage), "--handler", "run.sh", "--import-target", "app.entrypoint"]
            )
            self.assertEqual(subject.importtime(args), 0)
            broken = subject.parse_args(
                ["importtime", "--stage-dir", str(stage), "--handler", "run.sh", "--import-target", "app.missing"]
            )
            self.assertNotEqual(subject.importtime(broken), 0)


    def test_fails_when_any_listed_target_fails_and_probes_them_all(self):
        """It imports every target, reports each one, and fails when the worker alone is broken."""
        with tempfile.TemporaryDirectory() as scratch:
            stage = Path(scratch) / "package"
            make_tree(
                stage,
                {
                    "app/__init__.py": b"",
                    "app/api.py": b"import json\n",
                    "app/worker.py": b"import json\n",
                    "app/broken_worker.py": b"import app.does_not_exist\n",
                },
            )
            summary_path = Path(scratch) / "summary.md"
            os.environ["GITHUB_STEP_SUMMARY"] = str(summary_path)
            try:
                good = subject.parse_args(
                    ["importtime", "--stage-dir", str(stage), "--handler", "run.sh", "--import-targets", "app.api app.worker"]
                )
                self.assertEqual(subject.importtime(good), 0)
                summary = summary_path.read_text()
                self.assertIn("Import time for `app.api`", summary)
                self.assertIn("Import time for `app.worker`", summary)
                summary_path.unlink()
                broken = subject.parse_args(
                    [
                        "importtime", "--stage-dir", str(stage), "--handler", "run.sh",
                        "--import-target", "app.broken_worker", "--import-targets", "app.api",
                    ]
                )
                self.assertNotEqual(subject.importtime(broken), 0)
                summary = summary_path.read_text()
            finally:
                del os.environ["GITHUB_STEP_SUMMARY"]
            self.assertIn("Import time for `app.broken_worker`", summary)
            self.assertIn("Importing the module failed", summary)
            self.assertIn("Import time for `app.api`", summary)

    def test_an_empty_alias_and_list_keep_the_dotted_handler_check(self):
        """It still imports the handler's module and checks the attribute when both inputs are empty."""
        with tempfile.TemporaryDirectory() as scratch:
            stage = Path(scratch)
            make_tree(stage, {"app/__init__.py": b"", "app/main.py": b"handler = 1\n"})
            args = subject.parse_args(
                ["importtime", "--stage-dir", str(stage), "--handler", "app.main.handler", "--import-target", "", "--import-targets", ""]
            )
            self.assertNotEqual(subject.importtime(args), 0)

SHA_A = "0123456789abcdef0123456789abcdef01234567"
SHA_B = "fedcba9876543210fedcba9876543210fedcba98"


class CommitStampTests(unittest.TestCase):
    """--commit-sha writes DEPLOY_COMMIT_SHA at the package root, where /health reads the deployed commit."""

    def build(self, base: Path, commit_sha: str | None) -> "subject.BuildResult":
        """Build the CarModPicker-shaped project, stamped with a commit when one is given.

        Args:
            base: A directory the project and output are created under.
            commit_sha: The value passed as --commit-sha, or None to leave the argument out.

        Returns:
            The build result.
        """
        extra = [] if commit_sha is None else ["--commit-sha", commit_sha]
        return ZipExecutableTests().build_project(base, {}, extra)

    def test_the_commit_lands_at_the_zip_root(self):
        """The zip holds DEPLOY_COMMIT_SHA at its root containing exactly the full sha."""
        with tempfile.TemporaryDirectory() as scratch:
            result = self.build(Path(scratch), SHA_A)
            with zipfile.ZipFile(result.zip_path) as archive:
                self.assertEqual(archive.read("DEPLOY_COMMIT_SHA"), SHA_A.encode())

    def test_no_commit_leaves_the_file_out(self):
        """An empty --commit-sha, and no argument at all, build a zip without the file."""
        for commit_sha in ("", None):
            with tempfile.TemporaryDirectory() as scratch:
                result = self.build(Path(scratch), commit_sha)
                with zipfile.ZipFile(result.zip_path) as archive:
                    self.assertNotIn("DEPLOY_COMMIT_SHA", archive.namelist())

    def test_the_commit_is_part_of_the_content_hash(self):
        """Two commits of the same sources get different content hashes, so neither reuses the other's zip."""
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            self.assertNotEqual(self.build(Path(first), SHA_A).content_hash, self.build(Path(second), SHA_B).content_hash)

    def test_rejects_anything_but_a_full_lowercase_sha(self):
        """A short, uppercase or non-hex value fails the build instead of shipping a sha /health cannot report."""
        for bad in (SHA_A[:7], SHA_A.upper(), "g" * 40, SHA_A + "\n"):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as scratch, self.assertRaisesRegex(subject.BuildError, r"^--commit-sha must be"):
                self.build(Path(scratch), bad)


if __name__ == "__main__":
    unittest.main()
