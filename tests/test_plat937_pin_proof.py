"""Tests for the tool that proves a run used one commit of WebbPulse/.github (PLAT-937)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "pin-proof"))

import pin_proof

PIN = "a" * 40
OTHER = "b" * 40
STAMP = "2026-12-27T23:58:58.6271798Z "
CI = ".github/workflows/python-ci.yml"


def log(*lines: str) -> str:
    """Build a job log with the runner's timestamps.

    Args:
        *lines: The lines without timestamps.

    Returns:
        The log.
    """
    return "\ufeff" + "\n".join(STAMP + line for line in lines)


def checkout(repository: str, ref: str | None, sha: str | None) -> list[str]:
    """Build the log lines of one checkout step.

    Args:
        repository: The repository checked out.
        ref: The ref input, or None to leave it out.
        sha: The commit git reported, or None when the step stopped before that.

    Returns:
        The lines.
    """
    lines = [
        "##[group]Run actions/checkout@" + "c" * 40,
        "with:",
        f"  repository: {repository}",
    ]
    if ref is not None:
        lines.append(f"  ref: {ref}")
    lines += ["##[endgroup]", f"Syncing repository: {repository}"]
    if sha is not None:
        lines += ["[command]/usr/bin/git log -1 --format=%H", sha]
    return lines


def run_json(*references: dict[str, str], status: str = "completed") -> str:
    """Build the API body of a run.

    Args:
        *references: The referenced workflows.
        status: The run status.

    Returns:
        The JSON text.
    """
    return json.dumps({"status": status, "referenced_workflows": list(references)})


class FakeReader:
    """A run held in memory."""

    def __init__(self, run: str, logs: dict[str, str]) -> None:
        """Keep the run.

        Args:
            run: The run's API body.
            logs: The log of each job that ran, by job name.
        """
        self._run = run
        self._logs = list(logs.items())

    def workflows(self, repository: str, run_id: int) -> list[pin_proof.Level]:
        """Read the referenced workflows.

        Args:
            repository: Unused.
            run_id: Unused.

        Returns:
            The levels.
        """
        del repository, run_id
        return pin_proof.parse_run(self._run)

    def jobs(self, repository: str, run_id: int) -> list[pin_proof.Job]:
        """List the jobs, with a skipped one and one no runner took.

        Args:
            repository: Unused.
            run_id: Unused.

        Returns:
            The jobs.
        """
        del repository, run_id
        ran = [
            pin_proof.Job(index, name, "success", ran=True)
            for index, (name, _) in enumerate(self._logs)
        ]
        return [
            *ran,
            pin_proof.Job(98, "skipped", "skipped", ran=False),
            pin_proof.Job(99, "e2e (staging)", "success", ran=False),
        ]

    def log(self, repository: str, job_id: int) -> str:
        """Read one log.

        Args:
            repository: Unused.
            job_id: The job.

        Returns:
            The log.

        Raises:
            ProofError: When the job has no log.
        """
        del repository
        if job_id >= len(self._logs):
            message = "no log"
            raise pin_proof.ProofError(message)
        return self._logs[job_id][1]


def prove(reader: pin_proof.RunReader) -> int:
    """Run the tool against a reader.

    Args:
        reader: The run.

    Returns:
        The exit status.
    """
    return pin_proof.main(
        ["--repository", "WebbPulse/Example", "--run-id", "7", "--pin", PIN], reader
    )


PINNED_RUN = run_json(
    {"path": f"WebbPulse/.github/{CI}@{PIN}", "sha": PIN},
    {"path": "WebbPulse/Example/.github/workflows/own.yml@main", "sha": OTHER},
)
PINNED_LOG = log(
    f"Uses: WebbPulse/.github/{CI}@{PIN}",
    f"Download action repository 'WebbPulse/.github@{PIN}' (SHA:{PIN})",
    *checkout("WebbPulse/Example", None, OTHER),
    *checkout("WebbPulse/.github", PIN, PIN),
)


def test_a_run_pinned_at_every_level_passes(capsys: pytest.CaptureFixture[str]) -> None:
    """Every level is listed and the caller's own checkout is ignored."""
    assert prove(FakeReader(PINNED_RUN, {"test": PINNED_LOG})) == 0
    output = capsys.readouterr().out
    assert "4 of 4 levels" in output
    assert OTHER not in output


@pytest.mark.parametrize(
    "line",
    [
        f"Uses: WebbPulse/.github/{CI}@refs/tags/v3 ({PIN})",
        f"Uses: WebbPulse/.github/{CI}@{OTHER}",
        f"Download action repository 'WebbPulse/.github@v3' (SHA:{PIN})",
        f"Download action repository 'WebbPulse/.github@{PIN}' (SHA:{OTHER})",
    ],
)
def test_one_unpinned_log_level_fails(
    line: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tag fails even when it points at the pinned commit."""
    assert prove(FakeReader(PINNED_RUN, {"test": PINNED_LOG, "bad": log(line)})) == 1
    assert "| bad |" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("ref", "sha"),
    [("v3", PIN), (PIN, OTHER), (PIN, None), (None, PIN)],
)
def test_a_checkout_must_name_and_reach_the_pin(
    ref: str | None, sha: str | None
) -> None:
    """A tag, another commit, a missing commit and the default branch all fail."""
    bad = log(*checkout("WebbPulse/.github", ref, sha), "##[group]Run echo done")
    assert prove(FakeReader(PINNED_RUN, {"bad": bad})) == 1


def test_a_log_that_ends_inside_a_checkout_fails() -> None:
    """A checkout cut off by the end of the log is unresolved, not missing."""
    bad = log(*checkout("WebbPulse/.github", PIN, None))
    assert prove(FakeReader(PINNED_RUN, {"bad": bad})) == 1


def test_a_nested_workflow_on_the_tag_fails() -> None:
    """The run lists a nested workflow by commit but names the tag in its ref."""
    run = run_json(
        {"path": f"WebbPulse/.github/{CI}@{PIN}", "sha": PIN, "ref": "refs/tags/v3"}
    )
    assert prove(FakeReader(run, {"test": PINNED_LOG})) == 1


def test_a_run_without_shared_workflows_proves_nothing() -> None:
    """No level is not a pass."""
    assert prove(FakeReader(run_json(), {"test": log("hello")})) == 1


@pytest.mark.parametrize(
    "run", ["{", "[]", run_json(status="in_progress"), '{"status": "completed"}']
)
def test_an_unreadable_run_exits_two(run: str) -> None:
    """A run that is malformed or unfinished is not judged."""
    assert prove(FakeReader(run, {})) == 2


def test_a_short_pin_is_refused() -> None:
    """Only a full commit SHA is a pin."""
    with pytest.raises(SystemExit):
        pin_proof.main(["--repository", "o/r", "--run-id", "1", "--pin", "abc1234"])


@pytest.mark.parametrize("command", ["#!/bin/sh\nexit 1\n", None])
def test_a_failing_or_missing_command_exits_two(
    tmp_path: Path, command: str | None
) -> None:
    """A read that fails never counts as proof."""
    gh = tmp_path / "gh"
    if command is not None:
        gh.write_text(command)
        gh.chmod(0o755)
    arguments = ["--repository", "o/r", "--run-id", "1", "--pin", PIN, "--gh", str(gh)]
    assert pin_proof.main(arguments) == 2


def test_the_command_reads_the_run_its_jobs_and_logs(tmp_path: Path) -> None:
    """The gh reader joins the three endpoints into one verdict."""
    (tmp_path / "run").write_text(PINNED_RUN)
    (tmp_path / "log").write_text(PINNED_LOG)
    row = json.dumps({"id": 5, "name": "test", "conclusion": "success", "ran": True})
    (tmp_path / "jobs").write_text(row + "\n")
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        f'case "$4" in */logs) cat "{tmp_path}/log";; '
        f'*/jobs*) cat "{tmp_path}/jobs";; *) cat "{tmp_path}/run";; esac\n'
    )
    gh.chmod(0o755)
    arguments = ["--repository", "o/r", "--run-id", "1", "--pin", PIN, "--gh", str(gh)]
    assert pin_proof.main(arguments) == 0
