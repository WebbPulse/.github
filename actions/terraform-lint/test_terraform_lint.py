"""The terraform-lint script, run against stub terraform and tflint binaries."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "terraform_lint.py"
PRESET = HERE.parent.parent / "templates" / "tflint.hcl"
INIT_ATTEMPTS = 3

sys.path.insert(0, str(HERE))

from terraform_lint import directory_hash, newest_satisfying  # noqa: E402

TERRAFORM_STUB = """\
#!/usr/bin/env bash
set -euo pipefail
config="TF_CLI_CONFIG_FILE=${TF_CLI_CONFIG_FILE:-}"
cache="TF_PLUGIN_CACHE_DIR=${TF_PLUGIN_CACHE_DIR:-}"
echo "terraform $* (in $PWD) $config $cache" >> "$STUB_LOG"
case "$1" in
  version) echo '{"platform":"linux_amd64"}' ;;
  fmt) if [ -e FAIL_FMT ]; then echo main.tf; exit 3; fi ;;
  init) if [ -e FAIL_INIT ]; then echo "Error: init broke"; exit 1; fi
        if [ -e REGISTRY_DOWN ]; then
          remaining="$(cat REGISTRY_DOWN)"
          if [ "$remaining" -gt 0 ]; then
            echo "$((remaining - 1))" > REGISTRY_DOWN
            echo "Error: Failed to query available provider packages"
            reason="the request failed after 2 attempts"
            echo "registry.terraform.io/hashicorp/archive: $reason"
            exit 1
          fi
        fi
        if [ -e UNKNOWN_PROVIDER ]; then
          echo "Error: Failed to query available provider packages"
          echo "provider registry registry.terraform.io does not have a provider named"
          exit 1
        fi
        cat ./*.tf > "$STUB_LOG.init.$(basename "$PWD")" ;;
  validate) if [ -e FAIL_VALIDATE ]; then echo "Error: bad argument"; exit 1; fi ;;
  test) if [ -e FAIL_TEST ]; then
          echo 'run "echo"... fail'
          echo "Error: Test assertion failed"
          echo "Failure! 0 passed, 1 failed."
          exit 1
        fi
        echo "Success! 1 passed, 0 failed." ;;
esac
"""

TFLINT_STUB = """\
#!/usr/bin/env bash
set -euo pipefail
echo "tflint $*" >> "$STUB_LOG"
if [ "${1:-}" = "--init" ]; then
  if [ -e BAD_SIGNATURE ]; then
    echo "Failed to install a plugin; Failed to check checksums.txt signature:"
    echo "signature verification failed"
    exit 1
  fi
  if [ -e SIGSTORE_DOWN ]; then
    remaining="$(cat SIGSTORE_DOWN)"
    if [ "$remaining" -gt 0 ]; then
      echo "$((remaining - 1))" > SIGSTORE_DOWN
      echo "Failed to install a plugin; Failed to check checksums.txt signature:"
      echo "tuf refresh failed: failed to download snapshot.json, http status code: 504"
      exit 1
    fi
  fi
fi
for argument in "$@"; do
  case "$argument" in
    --chdir=*) directory="${argument#--chdir=}" ;;
    --config=*) config="${argument#--config=}" ;;
  esac
done
if [ -n "${directory:-}" ] && [ -e "$directory/FAIL_TFLINT" ]; then
  echo "$directory/main.tf:1:1: Warning - no type (terraform_typed_variables)"
  exit 2
fi
if [ -n "${directory:-}" ] && [ -e "$directory/FAIL_PRESET" ] \
  && [ "$(basename "${config:-}")" = "tflint.hcl" ]; then
  echo "$directory/main.tf:1:1: Notice - undocumented (terraform_documented_variables)"
  exit 2
fi
"""


@pytest.fixture
def stubs(tmp_path: Path) -> dict[str, str]:
    """Put stub terraform and tflint binaries first on PATH.

    Args:
        tmp_path: pytest's per-test directory.

    Returns:
        The environment to run the script with.
    """
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    for name, body in {"terraform": TERRAFORM_STUB, "tflint": TFLINT_STUB}.items():
        stub = bin_directory / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    return {
        "PATH": f"{bin_directory}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "STUB_LOG": str(tmp_path / "stub.log"),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_OUTPUT": str(tmp_path / "github_output"),
        "TERRAFORM_LINT_INIT_BACKOFF": "0 0",
    }


def write(path: Path, text: str) -> Path:
    """Write a file, creating its parents.

    Args:
        path: The file.
        text: Its contents, dedented.

    Returns:
        The path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


def run(
    repo: Path, environment: dict[str, str], *arguments: str
) -> subprocess.CompletedProcess[str]:
    """Run the script against a repository with the stubs on PATH.

    Args:
        repo: The repository root.
        environment: The stub environment.
        arguments: Extra command line arguments.

    Returns:
        The completed process.
    """
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo-root",
            str(repo),
            "--default-tflint-config",
            str(PRESET),
            *arguments,
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def failed_gates(environment: dict[str, str]) -> str:
    """Read the failed-gates output the script wrote.

    Args:
        environment: The stub environment.

    Returns:
        The output's value.
    """
    lines = Path(environment["GITHUB_OUTPUT"]).read_text(encoding="utf-8").splitlines()
    return next(line for line in lines if line.startswith("failed-gates=")).split(
        "=", 1
    )[1]


def log(environment: dict[str, str]) -> str:
    """Read every command the stubs saw.

    Args:
        environment: The stub environment.

    Returns:
        The log.
    """
    return Path(environment["STUB_LOG"]).read_text(encoding="utf-8")


def test_clean_directory_passes_every_gate(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A directory no stub objects to passes, with init run without a backend."""
    write(tmp_path / "repo" / "terraform" / "main.tf", "")
    result = run(tmp_path / "repo", stubs)
    assert result.returncode == 0, result.stdout + result.stderr
    assert failed_gates(stubs) == ""
    assert "init -input=false -no-color -backend=false" in log(stubs)
    assert f"tflint --init --config={PRESET}" in log(stubs)


@pytest.mark.parametrize(
    ("marker", "gate"),
    [
        ("FAIL_FMT", "fmt"),
        ("FAIL_VALIDATE", "validate"),
        ("FAIL_INIT", "validate"),
        ("FAIL_TFLINT", "tflint"),
    ],
)
def test_each_gate_fails_alone(
    tmp_path: Path, stubs: dict[str, str], marker: str, gate: str
) -> None:
    """A failure in one gate fails the run and names that gate only."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / marker, "")
    result = run(repo, stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == gate
    assert f"error: {gate}: terraform:" in result.stdout


def test_every_directory_is_checked_after_a_failure(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A failure in the first directory does not stop the second being checked."""
    repo = tmp_path / "repo"
    write(repo / "a" / "main.tf", "")
    write(repo / "a" / "FAIL_FMT", "")
    write(repo / "b" / "main.tf", "")
    write(repo / "b" / "FAIL_TFLINT", "")
    result = run(repo, stubs, "--working-directories", "a b")
    assert result.returncode == 1
    assert failed_gates(stubs) == "fmt tflint"


def test_globs_skip_dot_directories_and_directories_without_terraform(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A glob keeps directories holding .tf files outside dot directories."""
    repo = tmp_path / "repo"
    write(repo / "modules" / "one" / "main.tf", "")
    write(repo / "modules" / "two" / "README", "")
    write(repo / ".claude" / "worktrees" / "x" / "modules" / "three" / "main.tf", "")
    result = run(
        repo, stubs, "--working-directories", "", "--module-directories", "**/modules/*"
    )
    assert result.returncode == 0, result.stdout
    assert "Checked 1 directories (modules/one)" in result.stdout


def test_module_directories_never_init_a_backend(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """init-backend applies to roots; modules still pass -backend=false."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "modules" / "x" / "main.tf", "")
    result = run(
        repo, stubs, "--init-backend", "true", "--module-directories", "modules/x"
    )
    assert result.returncode == 0, result.stdout
    lines = [line for line in log(stubs).splitlines() if " init " in f" {line} "]
    root_line = next(line for line in lines if "/terraform)" in line)
    module_line = next(line for line in lines if "/modules/x)" in line)
    assert "-backend=false" not in root_line
    assert "-backend=false" in module_line


def test_lock_file_makes_init_readonly(tmp_path: Path, stubs: dict[str, str]) -> None:
    """A directory with a lock file is initialised with -lockfile=readonly."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / ".terraform.lock.hcl", "")
    assert run(repo, stubs).returncode == 0
    assert "-lockfile=readonly" in log(stubs)


def init_attempts(environment: dict[str, str]) -> int:
    """Count the terraform init calls the stub saw.

    Args:
        environment: The stub environment.

    Returns:
        The number of init calls.
    """
    return sum(
        line.startswith("terraform init ") for line in log(environment).splitlines()
    )


def test_registry_outage_is_retried_until_init_passes(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """Two registry failures then a success pass validate on the third attempt."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / "REGISTRY_DOWN", "2")
    result = run(repo, stubs)
    assert result.returncode == 0, result.stdout
    assert init_attempts(stubs) == INIT_ATTEMPTS
    assert "attempt 2 of 3 hit a registry or network error" in result.stdout


def test_registry_outage_gives_up_after_three_attempts(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A registry that stays down fails validate after three init attempts."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / "REGISTRY_DOWN", "5")
    result = run(repo, stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == "validate"
    assert init_attempts(stubs) == INIT_ATTEMPTS
    assert "the request failed after 2 attempts" in result.stdout


@pytest.mark.parametrize("marker", ["FAIL_INIT", "UNKNOWN_PROVIDER"])
def test_configuration_errors_are_not_retried(
    tmp_path: Path, stubs: dict[str, str], marker: str
) -> None:
    """An init that fails for a reason other than the network runs once."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / marker, "")
    result = run(repo, stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == "validate"
    assert init_attempts(stubs) == 1
    assert "retrying" not in result.stdout


def tflint_init_attempts(environment: dict[str, str]) -> int:
    """Count the tflint --init calls the stub saw.

    Args:
        environment: The stub environment.

    Returns:
        The number of tflint --init calls.
    """
    return sum(
        line.startswith("tflint --init ") for line in log(environment).splitlines()
    )


def test_sigstore_outage_is_retried_until_tflint_init_passes(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """Two Sigstore 504s then a verified install pass tflint on the third attempt."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "SIGSTORE_DOWN", "2")
    result = run(repo, stubs)
    assert result.returncode == 0, result.stdout
    assert tflint_init_attempts(stubs) == INIT_ATTEMPTS
    assert "tflint --init attempt 2 of 3 hit a registry or network error" in (
        result.stdout
    )


def test_sigstore_outage_fails_tflint_after_three_attempts(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A Sigstore outage that outlasts the retries fails the tflint gate."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "SIGSTORE_DOWN", "5")
    result = run(repo, stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == "tflint"
    assert tflint_init_attempts(stubs) == INIT_ATTEMPTS
    assert "tflint --init failed" in result.stdout
    assert "http status code: 504" in result.stdout


def test_plugin_signature_failure_is_not_retried(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A plugin signature that does not verify fails tflint on the first attempt."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "BAD_SIGNATURE", "")
    result = run(repo, stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == "tflint"
    assert tflint_init_attempts(stubs) == 1
    assert "retrying" not in result.stdout
    assert "signature verification failed" in result.stdout


@pytest.mark.parametrize("backoff", ["ten", "-1", "nan", "inf"])
def test_invalid_init_backoff_exits_2(
    tmp_path: Path, stubs: dict[str, str], backoff: str
) -> None:
    """A retry delay that is not a finite, non-negative number is a usage error."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    result = run(repo, stubs | {"TERRAFORM_LINT_INIT_BACKOFF": backoff})
    assert result.returncode == 2
    assert f'init backoff "{backoff}"' in result.stdout


def test_plugin_cache_dir_from_the_caller_is_used(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A TF_PLUGIN_CACHE_DIR set by the workflow reaches init and is created."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    cache = tmp_path / "plugin-cache"
    result = run(repo, stubs | {"TF_PLUGIN_CACHE_DIR": str(cache)})
    assert result.returncode == 0, result.stdout
    assert cache.is_dir()
    assert f"TF_PLUGIN_CACHE_DIR={cache}" in log(stubs)


NULL_PROVIDER_HASH = "h1:qVzfDbpvcMhLvTJp5AJAywW27ZE3uDhFmKbaqgKrAEM="


def cache_null_provider(cache: Path) -> Path:
    """Put a small stand-in hashicorp/null 3.2.3 for linux_amd64 into a plugin cache.

    `terraform providers lock -fs-mirror` hashes this exact directory to
    NULL_PROVIDER_HASH.

    Args:
        cache: The plugin cache directory.

    Returns:
        The provider's cached directory.
    """
    cached = cache / "registry.terraform.io" / "hashicorp" / "null" / "3.2.3"
    cached /= "linux_amd64"
    (cached / "terraform-provider-null_v3.2.3_x5").parent.mkdir(parents=True)
    (cached / "terraform-provider-null_v3.2.3_x5").write_bytes(b"provider")
    (cached / "LICENSE.txt").write_bytes(b"license")
    return cached


def null_lock(provider_hash: str) -> str:
    """Render a lock file locking hashicorp/null 3.2.3 to one h1 hash.

    Args:
        provider_hash: The `h1:` hash to list.

    Returns:
        The lock file's contents.
    """
    return f"""\
    provider "registry.terraform.io/hashicorp/null" {{
      version     = "3.2.3"
      constraints = "3.2.3"
      hashes = [
        "{provider_hash}",
      ]
    }}
    """


def test_directory_hash_matches_terraform(tmp_path: Path) -> None:
    """The h1 hash of a cached provider is the one Terraform writes to a lock file."""
    assert directory_hash(cache_null_provider(tmp_path)) == NULL_PROVIDER_HASH


def test_cached_provider_matching_the_lock_skips_the_registry(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A locked provider cached intact is installed from the cache, not the registry."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / ".terraform.lock.hcl", null_lock(NULL_PROVIDER_HASH))
    cache = tmp_path / "plugin-cache"
    cache_null_provider(cache)
    result = run(repo, stubs | {"TF_PLUGIN_CACHE_DIR": str(cache)})
    assert result.returncode == 0, result.stdout
    config = Path(stubs["RUNNER_TEMP"]) / "terraform-lint" / "terraformrc"
    text = config.read_text(encoding="utf-8")
    assert f'path    = "{cache}"' in text
    assert 'include = ["registry.terraform.io/hashicorp/null"]' in text
    assert 'exclude = ["registry.terraform.io/hashicorp/null"]' in text
    init_line = next(line for line in log(stubs).splitlines() if " init " in line)
    assert f"TF_CLI_CONFIG_FILE={config}" in init_line


def test_cached_provider_not_matching_the_lock_comes_from_the_registry(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A cached copy whose hash the lock does not list is left to direct install."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    other_hash = "h1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    write(repo / "terraform" / ".terraform.lock.hcl", null_lock(other_hash))
    cache = tmp_path / "plugin-cache"
    cache_null_provider(cache)
    result = run(repo, stubs | {"TF_PLUGIN_CACHE_DIR": str(cache)})
    assert result.returncode == 0, result.stdout
    init_line = next(line for line in log(stubs).splitlines() if " init " in line)
    assert "TF_CLI_CONFIG_FILE= " in init_line
    assert not (Path(stubs["RUNNER_TEMP"]) / "terraform-lint" / "terraformrc").exists()


def test_directory_tflint_config_runs_alongside_the_preset(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A directory's own .tflint.hcl is used, and the preset still runs after it."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    own = write(repo / "terraform" / ".tflint.hcl", "")
    assert run(repo, stubs).returncode == 0
    lint_lines = [line for line in log(stubs).splitlines() if "--chdir=" in line]
    assert [line.split("--config=")[1].split()[0] for line in lint_lines] == [
        str(own.resolve()),
        str(PRESET),
    ]


def test_a_local_config_cannot_drop_preset_findings(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A finding only the preset reports fails tflint even with a local config."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / ".tflint.hcl", "")
    write(repo / "terraform" / "FAIL_PRESET", "")
    result = run(repo, stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == "tflint"
    assert "error: tflint: terraform: org preset: 1 issue(s)" in result.stdout


def test_module_directories_hold_the_standard_module_structure(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """Only module directories lint with terraform_standard_module_structure."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "modules" / "x" / "main.tf", "")
    assert run(repo, stubs, "--module-directories", "modules/x").returncode == 0
    lint_lines = [line for line in log(stubs).splitlines() if "--chdir=" in line]
    root_line = next(line for line in lint_lines if "/terraform " in line)
    module_line = next(line for line in lint_lines if "/modules/x " in line)
    assert "--enable-rule=terraform_standard_module_structure" in module_line
    assert "--enable-rule" not in root_line


TODAY = "2026-12-09"


def disables_repo(root: Path, allowlist: str = "") -> Path:
    """Create a repository whose root module ignores one tflint rule inline.

    Args:
        root: Where to create it.
        allowlist: The allowlist file's contents; empty writes no allowlist.

    Returns:
        The repository root.
    """
    repo = root / "repo"
    write(
        repo / "terraform" / "main.tf",
        """\
        # tflint-ignore: terraform_unused_declarations
        locals {
          unused = 1
        }
        """,
    )
    if allowlist:
        write(repo / ".github" / "terraform-lint.toml", allowlist)
    return repo


def run_with_summary(
    repo: Path, environment: dict[str, str], *arguments: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the script with a step summary file and a fixed date.

    Args:
        repo: The repository root.
        environment: The stub environment.
        arguments: Extra command line arguments.

    Returns:
        The completed process and the step summary it wrote.
    """
    summary = Path(environment["HOME"]) / "summary.md"
    result = run(
        repo,
        environment | {"GITHUB_STEP_SUMMARY": str(summary)},
        "--today",
        TODAY,
        *arguments,
    )
    return result, summary.read_text(encoding="utf-8")


def test_unallowlisted_annotation_fails_tflint_disables(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A tflint-ignore with no allowlist entry fails its own gate and is summarised."""
    result, summary = run_with_summary(disables_repo(tmp_path), stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == "tflint-disables"
    message = (
        "terraform/main.tf:1: tflint-ignore annotation disables "
        "terraform_unused_declarations with no unexpired [[allow]] entry in "
        ".github/terraform-lint.toml"
    )
    assert f"error: tflint-disables: terraform: {message}" in result.stdout
    assert "| `terraform` | pass | pass | skip | pass | fail |" in summary
    assert f"- tflint-disables: terraform: {message}" in summary


def test_allowlisted_annotation_passes(tmp_path: Path, stubs: dict[str, str]) -> None:
    """A current entry naming the rule, a matching path and a ticket allows it."""
    allowlist = """\
        [[allow]]
        rule = "terraform_unused_declarations"
        path = "terraform/*.tf"
        ticket = "PLAT-1"
        expires = 2027-01-31
        """
    result, summary = run_with_summary(disables_repo(tmp_path, allowlist), stubs)
    assert result.returncode == 0, result.stdout
    assert failed_gates(stubs) == ""
    assert "### Failures" not in summary


@pytest.mark.parametrize(
    ("rule", "path"),
    [
        ("terraform_unused_declarations", "elsewhere/*.tf"),
        ("terraform_naming_convention", "terraform/*.tf"),
    ],
)
def test_entry_for_another_rule_or_path_allows_nothing(
    tmp_path: Path, stubs: dict[str, str], rule: str, path: str
) -> None:
    """An entry must match both the rule and the path."""
    allowlist = f"""\
        [[allow]]
        rule = "{rule}"
        path = "{path}"
        ticket = "PLAT-1"
        expires = 2027-01-31
        """
    result, _ = run_with_summary(disables_repo(tmp_path, allowlist), stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == "tflint-disables"
    assert "allows nothing; remove it" in result.stdout


def test_expired_entry_fails_and_allows_nothing(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """An expired entry is itself a failure, and the disable it named fails too."""
    allowlist = """\
        [[allow]]
        rule = "terraform_unused_declarations"
        path = "terraform/main.tf"
        ticket = "PLAT-1"
        expires = 2026-12-08
        """
    result, summary = run_with_summary(disables_repo(tmp_path, allowlist), stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == "tflint-disables"
    expired = (
        "tflint-disables: .github/terraform-lint.toml:1: the exception for PLAT-1 "
        "expired on 2026-12-08"
    )
    assert f"error: {expired}" in result.stdout
    assert "terraform/main.tf:1: tflint-ignore annotation" in result.stdout
    assert f"- {expired}" in summary


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ('rule = "x"\npath = "*"\nexpires = 2027-01-31\n', "`ticket` must name"),
        ('rule = "x"\npath = "*"\nticket = "PLAT-1"\n', "`expires` must be a date"),
        ('path = "*"\nticket = "PLAT-1"\nexpires = 2027-01-31\n', "`rule` must name"),
    ],
)
def test_invalid_entry_fails(
    tmp_path: Path, stubs: dict[str, str], entry: str, problem: str
) -> None:
    """An entry missing its ticket, expiry or rule fails the gate."""
    result, _ = run_with_summary(disables_repo(tmp_path, f"[[allow]]\n{entry}"), stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == "tflint-disables"
    assert problem in result.stdout


@pytest.mark.parametrize(
    ("annotation", "rules"),
    [
        ("// tflint-ignore: aws_a, aws_b", ["aws_a", "aws_b"]),
        (
            "# tflint-ignore-file: terraform_comment_syntax",
            ["terraform_comment_syntax"],
        ),
        ("/* tflint-ignore: all */", ["all"]),
    ],
)
def test_every_annotation_form_is_a_disable(
    tmp_path: Path, stubs: dict[str, str], annotation: str, rules: list[str]
) -> None:
    """Line, block and file-wide annotations each disable every rule they list."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "nested" / "main.tf", f"{annotation}\n")
    write(repo / "terraform" / "main.tf", "")
    result, _ = run_with_summary(repo, stubs)
    assert result.returncode == 1
    found = [
        line.split(" disables ")[1].split()[0]
        for line in result.stdout.splitlines()
        if line.startswith("error: tflint-disables: terraform: ")
    ]
    assert found == rules


def config_disable_repo(root: Path, allowlist: str = "") -> Path:
    """Create a repository whose own .tflint.hcl disables a rule and a plugin.

    Args:
        root: Where to create it.
        allowlist: The allowlist file's contents; empty writes no allowlist.

    Returns:
        The repository root.
    """
    repo = root / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(
        repo / "terraform" / ".tflint.hcl",
        """\
        plugin "aws" {
          enabled = false
        }

        rule "terraform_naming_convention" {
          enabled = false
        }

        rule "terraform_documented_outputs" {
          enabled = true
        }
        """,
    )
    if allowlist:
        write(repo / ".github" / "terraform-lint.toml", allowlist)
    return repo


def test_unallowlisted_config_disables_fail(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A local config switching a rule or plugin off fails; enabling one does not."""
    result, _ = run_with_summary(config_disable_repo(tmp_path), stubs)
    assert result.returncode == 1
    assert failed_gates(stubs) == "tflint-disables"
    assert (
        "terraform/.tflint.hcl:1: enabled = false in a tflint config disables "
        "plugin:aws"
    ) in result.stdout
    assert (
        "terraform/.tflint.hcl:5: enabled = false in a tflint config disables "
        "terraform_naming_convention"
    ) in result.stdout
    assert "terraform_documented_outputs" not in result.stdout


def test_allowlisted_config_disable_reaches_the_preset_run(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """An allowlisted rule disable is passed to the preset run as --disable-rule."""
    allowlist = """\
        [[allow]]
        rule = "plugin:aws"
        path = "terraform/.tflint.hcl"
        ticket = "PLAT-1"
        expires = 2027-01-31

        [[allow]]
        rule = "terraform_naming_convention"
        path = "terraform/.tflint.hcl"
        ticket = "PLAT-2"
        expires = "2027-01-31"
        """
    result, _ = run_with_summary(config_disable_repo(tmp_path, allowlist), stubs)
    assert result.returncode == 0, result.stdout
    preset_line = next(
        line
        for line in log(stubs).splitlines()
        if "--chdir=" in line and f"--config={PRESET}" in line
    )
    assert "--disable-rule=terraform_naming_convention" in preset_line
    assert "plugin:aws" not in preset_line


def terraform_test_runs(environment: dict[str, str]) -> list[str]:
    """List the terraform test commands the stub saw.

    Args:
        environment: The stub environment.

    Returns:
        Each `terraform test` log line.
    """
    return [
        line
        for line in log(environment).splitlines()
        if "terraform test -no-color" in line
    ]


@pytest.mark.parametrize(
    "test_file", ["main.tftest.hcl", "main.tftest.json", "tests/echo.tftest.hcl"]
)
def test_passing_tests_pass_the_test_gate(
    tmp_path: Path, stubs: dict[str, str], test_file: str
) -> None:
    """A directory holding tests runs terraform test after validate and passes."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / test_file, "")
    result, summary = run_with_summary(repo, stubs, "--run-tests", "true")
    assert result.returncode == 0, result.stdout
    assert failed_gates(stubs) == ""
    lines = log(stubs).splitlines()
    validate = next(i for i, line in enumerate(lines) if "terraform validate" in line)
    test = next(i for i, line in enumerate(lines) if "terraform test -no-color" in line)
    assert validate < test
    assert "| `terraform` | pass | pass | pass | pass | pass |" in summary


def test_failing_tests_fail_the_test_gate_alone(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A failing terraform test fails the run, names only the test gate, and says why."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / "main.tftest.hcl", "")
    write(repo / "terraform" / "FAIL_TEST", "")
    result, summary = run_with_summary(repo, stubs, "--run-tests", "true")
    assert result.returncode == 1
    assert failed_gates(stubs) == "test"
    assert "error: test: terraform: Error: Test assertion failed" in result.stdout
    assert "| `terraform` | pass | pass | fail | pass | pass |" in summary


def test_directories_without_tests_are_skipped(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """Only directories holding tests run terraform test; the rest show as skipped."""
    repo = tmp_path / "repo"
    write(repo / "tested" / "main.tf", "")
    write(repo / "tested" / "main.tftest.hcl", "")
    write(repo / "untested" / "main.tf", "")
    result, summary = run_with_summary(
        repo, stubs, "--working-directories", "tested untested", "--run-tests", "true"
    )
    assert result.returncode == 0, result.stdout
    runs = terraform_test_runs(stubs)
    assert len(runs) == 1
    assert f"(in {repo / 'tested'})" in runs[0]
    assert "| `untested` | pass | pass | skip | pass | pass |" in summary


def test_tests_do_not_run_unless_asked(tmp_path: Path, stubs: dict[str, str]) -> None:
    """Without run-tests, a failing test is never run, so existing callers are unchanged."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / "main.tftest.hcl", "")
    write(repo / "terraform" / "FAIL_TEST", "")
    result = run(repo, stubs)
    assert result.returncode == 0, result.stdout
    assert terraform_test_runs(stubs) == []


def test_tests_do_not_run_after_a_failed_validate(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """An invalid configuration fails validate only; its tests are not run."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    write(repo / "terraform" / "main.tftest.hcl", "")
    write(repo / "terraform" / "FAIL_VALIDATE", "")
    result = run(repo, stubs, "--run-tests", "true")
    assert result.returncode == 1
    assert failed_gates(stubs) == "validate"
    assert terraform_test_runs(stubs) == []


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--working-directories", "missing"], "missing is not a directory"),
        (["--working-directories", "nothing/*"], "matched no directory"),
        (["--working-directories", ""], "no directories to check"),
        (["--init-backend", "yes"], 'init-backend must be "true" or "false"'),
        (["--run-tests", "1"], 'run-tests must be "true" or "false"'),
        (["--registry-modules", "s3"], "registry-modules must be"),
        (["--tflint-config", "absent.hcl"], "tflint-config absent.hcl does not exist"),
        (
            ["--today", "tomorrow"],
            'today must be an ISO date such as 2027-01-31, not "tomorrow"',
        ),
    ],
)
def test_usage_errors_exit_2(
    tmp_path: Path, stubs: dict[str, str], arguments: list[str], message: str
) -> None:
    """Bad inputs fail before any gate runs."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    result = run(repo, stubs, *arguments)
    assert result.returncode == 2
    assert message in result.stdout


@pytest.mark.parametrize(
    ("constraint", "expected"),
    [
        ("~> 2.45", "v2.54.0"),
        ("~> 2.45.0", "v2.45.1"),
        ("2.52.0", "v2.52.0"),
        ("= 2.52.0", "v2.52.0"),
        (">= 1.0, < 2.0", "v1.9.0"),
        ("~> 1", "v1.9.0"),
        ("!= 2.54.0, ~> 2.0", "v2.52.0"),
        ("~> 3.0", None),
        ("3.0.0-rc.1", "v3.0.0-rc.1"),
    ],
)
def test_newest_satisfying_tag(constraint: str, expected: str | None) -> None:
    """Constraints resolve like Terraform's; prereleases only when named exactly."""
    tags = ["v1.9.0", "v2.45.0", "v2.45.1", "v2.52.0", "v2.54.0", "v3.0.0-rc.1", "x"]
    assert newest_satisfying(tags, constraint) == expected


MODULE_CALL = """\
module "queue" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/sqs"
  version = "~> 2.45"

  name = "jobs"
}
"""


def tagged_module_repository(base: Path, tags: list[str]) -> None:
    """Create a bare module repository at `<base>/WebbPulse/...` carrying the tags.

    Args:
        base: The directory standing in for https://github.com.
        tags: The tags to create.
    """
    work = base / "work"
    work.mkdir(parents=True)
    git = ["git", "-C", str(work)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        check=True,
    )
    for tag in tags:
        subprocess.run([*git, "tag", tag], check=True)
    bare = base / "WebbPulse" / "terraform-aws-platform-modules.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)


def test_registry_modules_point_at_the_newest_allowed_tag_during_init(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """Init sees a git source at the resolved tag, and the file is restored after."""
    repo = tmp_path / "repo"
    main = write(repo / "terraform" / "main.tf", MODULE_CALL)
    tagged_module_repository(tmp_path / "github", ["v2.44.0", "v2.46.1", "v3.0.0"])
    environment = stubs | {"TERRAFORM_LINT_GIT_BASE": (tmp_path / "github").as_uri()}
    result = run(repo, environment)
    assert result.returncode == 0, result.stdout
    seen = Path(f"{stubs['STUB_LOG']}.init.terraform").read_text(encoding="utf-8")
    repository = (tmp_path / "github").as_uri()
    assert (
        f'source  = "git::{repository}/WebbPulse/terraform-aws-platform-modules.git'
        '//modules/sqs?ref=v2.46.1"'
    ) in seen
    assert "version" not in seen
    assert 'name = "jobs"' in seen
    assert main.read_text(encoding="utf-8") == MODULE_CALL


def test_unresolvable_constraint_fails_validate(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """No tag meeting the constraint fails validate without running init."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", MODULE_CALL)
    tagged_module_repository(tmp_path / "github", ["v3.0.0"])
    environment = stubs | {"TERRAFORM_LINT_GIT_BASE": (tmp_path / "github").as_uri()}
    result = run(repo, environment)
    assert result.returncode == 1
    assert failed_gates(stubs) == "validate"
    assert 'satisfies "~> 2.45"' in result.stdout
    assert " init " not in log(stubs)


def test_checkout_mode_points_at_this_repository(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """The checkout mode repoints a source at the module directory in this checkout."""
    repo = tmp_path / "repo"
    write(repo / "modules" / "sqs" / "main.tf", "")
    write(repo / "examples" / "queue" / "main.tf", MODULE_CALL)
    result = run(
        repo,
        stubs,
        "--working-directories",
        "examples/queue",
        "--registry-modules",
        "checkout",
    )
    assert result.returncode == 0, result.stdout
    seen = Path(f"{stubs['STUB_LOG']}.init.queue").read_text(encoding="utf-8")
    assert 'source  = "../../modules/sqs"' in seen
    assert "version" not in seen


def provider_release(base: Path, version: str, payload: bytes) -> str:
    """Publish a fake provider archive where the release download URL points.

    Args:
        base: The directory standing in for https://github.com.
        version: The provider version.
        payload: The archive's bytes.

    Returns:
        The archive's sha256.
    """
    archive = f"terraform-provider-webbpulse_{version}_linux_amd64.zip"
    path = (
        (base / "webbpulse" / "terraform-provider-webbpulse" / "releases" / "download")
        / f"v{version}"
        / archive
    )
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


def lock_file(digest: str) -> str:
    """Render a lock file naming the private provider with one zh hash.

    Args:
        digest: The archive's sha256.

    Returns:
        The lock file's contents.
    """
    return (
        'provider "terraform.webbpulse.com/webbpulse/webbpulse" {\n'
        '  version     = "0.2.0"\n'
        "  hashes = [\n"
        f'    "zh:{digest}",\n'
        "  ]\n"
        "}\n"
    )


def test_private_provider_is_mirrored_from_its_release(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """A provider in the lock file is downloaded, checked and served from a mirror."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    digest = provider_release(tmp_path / "github", "0.2.0", b"provider")
    write(repo / "terraform" / ".terraform.lock.hcl", lock_file(digest))
    environment = stubs | {
        "TERRAFORM_LINT_RELEASE_BASE": (tmp_path / "github").as_uri()
    }
    result = run(repo, environment)
    assert result.returncode == 0, result.stdout
    mirrored = (
        Path(stubs["RUNNER_TEMP"])
        / "terraform-lint"
        / "provider-mirror"
        / "terraform.webbpulse.com"
        / "webbpulse"
        / "webbpulse"
        / "terraform-provider-webbpulse_0.2.0_linux_amd64.zip"
    )
    assert mirrored.read_bytes() == b"provider"
    config = Path(stubs["RUNNER_TEMP"]) / "terraform-lint" / "terraformrc"
    assert 'include = ["terraform.webbpulse.com/*/*"]' in config.read_text(
        encoding="utf-8"
    )
    init_line = next(line for line in log(stubs).splitlines() if " init " in line)
    assert f"TF_CLI_CONFIG_FILE={config}" in init_line


def test_private_provider_with_an_unlisted_hash_is_refused(
    tmp_path: Path, stubs: dict[str, str]
) -> None:
    """An archive whose sha256 the lock file does not list fails validate."""
    repo = tmp_path / "repo"
    write(repo / "terraform" / "main.tf", "")
    provider_release(tmp_path / "github", "0.2.0", b"tampered")
    write(repo / "terraform" / ".terraform.lock.hcl", lock_file("0" * 64))
    environment = stubs | {
        "TERRAFORM_LINT_RELEASE_BASE": (tmp_path / "github").as_uri()
    }
    result = run(repo, environment)
    assert result.returncode == 1
    assert failed_gates(stubs) == "validate"
    assert "which the lock file does not list" in result.stdout
