"""Resolve the profile, example count and seed of the shared property test job.

python-ci.yml and typescript-ci.yml run this before their property tests. It picks the
`ci` profile for pushes and pull requests and the `deep` profile for scheduled runs,
unless the caller names one. The `ci` seed comes from the commit under test, so a rerun
of the same commit replays the same examples; the `deep` seed comes from the run id, so
each nightly run explores new ground. An explicit seed overrides both, to reproduce a
failure. The choice is exported as WEBBPULSE_PROPERTY_PROFILE,
WEBBPULSE_PROPERTY_EXAMPLES and WEBBPULSE_PROPERTY_SEED, printed to the log and written
to the job summary.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

Profile = Literal["ci", "deep"]

EXAMPLES: dict[Profile, int] = {"ci": 200, "deep": 5000}
SEED_LIMIT = 2**32


@dataclass(frozen=True)
class PropertySettings:
    """The settings the property test job runs with.

    Attributes:
        profile: The profile name, ci or deep.
        examples: How many examples each property tries.
        seed: The seed both Hypothesis and fast-check start from.
        source: Where the seed came from, for the log.
    """

    profile: Profile
    examples: int
    seed: int
    source: str


def resolve_profile(requested: str, event_name: str) -> Profile:
    """Pick the profile for this run.

    Args:
        requested: The caller's property_tests_profile input, empty for automatic.
        event_name: The GitHub event that started the run.

    Returns:
        The requested profile, or deep for a scheduled run and ci otherwise.

    Raises:
        ValueError: When the caller names a profile that does not exist.
    """
    name = requested.strip()
    if not name:
        return "deep" if event_name == "schedule" else "ci"
    for profile in get_args(Profile):
        if name == profile:
            return profile
    message = f"property_tests_profile must be ci, deep or empty, got {name!r}"
    raise ValueError(message)


def resolve_seed(
    requested: str, profile: Profile, sha: str, run_id: str
) -> tuple[int, str]:
    """Pick the seed for this run and say where it came from.

    Args:
        requested: The caller's property_tests_seed input, empty for automatic.
        profile: The resolved profile.
        sha: The commit under test.
        run_id: The workflow run id.

    Returns:
        The seed, below 2**32, and a description of its source.

    Raises:
        ValueError: When the requested seed is not a non-negative integer below 2**32,
            or the automatic source is missing.
    """
    raw = requested.strip()
    if raw:
        if not re.fullmatch(r"[0-9]+", raw) or int(raw) >= SEED_LIMIT:
            message = f"property_tests_seed must be an integer from 0 to {SEED_LIMIT - 1}, got {raw!r}"
            raise ValueError(message)
        return int(raw), "the property_tests_seed input"
    if profile == "deep":
        if not re.fullmatch(r"[0-9]+", run_id):
            message = f"the run id must be numeric to seed the deep profile, got {run_id!r}"
            raise ValueError(message)
        return int(run_id) % SEED_LIMIT, f"run id {run_id}"
    prefix = sha.strip()[:8]
    if not re.fullmatch(r"[0-9a-fA-F]{8}", prefix):
        message = f"the commit sha must be hexadecimal to seed the ci profile, got {sha!r}"
        raise ValueError(message)
    return int(prefix, 16), f"commit {prefix}"


def resolve(environment: dict[str, str]) -> PropertySettings:
    """Resolve every setting from the step's environment.

    Args:
        environment: The process environment of the workflow step.

    Returns:
        The settings for this run.
    """
    profile = resolve_profile(
        environment.get("PROFILE_INPUT", ""), environment.get("EVENT_NAME", "")
    )
    seed, source = resolve_seed(
        environment.get("SEED_INPUT", ""),
        profile,
        environment.get("COMMIT_SHA", ""),
        environment.get("RUN_ID", ""),
    )
    return PropertySettings(profile, EXAMPLES[profile], seed, source)


def append(path: str, text: str) -> None:
    """Append text to a GitHub Actions file command, skipping an unset path.

    Args:
        path: The file path from the environment, empty when not running in Actions.
        text: The text to append.
    """
    if path:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(text)


def main() -> int:
    """Resolve the settings and export them to the job.

    Returns:
        The process exit code: 0 on success, 1 on invalid input.
    """
    environment = dict(os.environ)
    try:
        settings = resolve(environment)
    except ValueError as error:
        print(f"::error::{error}")
        return 1
    print(
        f"Property tests: profile {settings.profile}, {settings.examples} examples per"
        f" property, seed {settings.seed} from {settings.source}."
    )
    append(
        environment.get("GITHUB_ENV", ""),
        f"WEBBPULSE_PROPERTY_PROFILE={settings.profile}\n"
        f"WEBBPULSE_PROPERTY_EXAMPLES={settings.examples}\n"
        f"WEBBPULSE_PROPERTY_SEED={settings.seed}\n",
    )
    append(
        environment.get("GITHUB_STEP_SUMMARY", ""),
        "## Property tests\n\n"
        "| Setting | Value |\n| --- | --- |\n"
        f"| Profile | {settings.profile} |\n"
        f"| Examples per property | {settings.examples} |\n"
        f"| Seed | {settings.seed} ({settings.source}) |\n\n"
        f"Reproduce locally with seed {settings.seed} and profile {settings.profile}.\n",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
