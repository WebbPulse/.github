"""Pytest plugin behind the shared property test job of python-ci.yml.

Loaded with `-p webbpulse_hypothesis`, it registers the `property` marker and a
`webbpulse` Hypothesis profile that the job selects with `--hypothesis-profile`. The
profile takes its example count from WEBBPULSE_PROPERTY_EXAMPLES, turns the deadline off
so a slow runner cannot fail a correct property, and prints the reproduction blob with
every falsifying example. It turns `derandomize` off, because the profile Hypothesis
loads under CI turns it on and the seed would then have no effect. It keeps no example
database: the job always passes `--hypothesis-seed`, under which Hypothesis neither
reads nor writes one. The report header names the profile, the example count and
WEBBPULSE_PROPERTY_SEED, the seed the job passes to `--hypothesis-seed`, so every log
records how to replay the run.
"""

from __future__ import annotations

import os

import pytest
from hypothesis import settings

PROFILE = "webbpulse"
DEFAULT_EXAMPLES = 200


def examples_from_environment() -> int:
    """Read the example count for each property.

    Returns:
        WEBBPULSE_PROPERTY_EXAMPLES as a positive integer, or the default when unset.

    Raises:
        ValueError: When the variable is set to anything but a positive integer.
    """
    raw = os.environ.get("WEBBPULSE_PROPERTY_EXAMPLES", "").strip()
    if not raw:
        return DEFAULT_EXAMPLES
    examples = int(raw)
    if examples < 1:
        message = f"WEBBPULSE_PROPERTY_EXAMPLES must be a positive integer, got {raw!r}"
        raise ValueError(message)
    return examples


settings.register_profile(
    PROFILE,
    max_examples=examples_from_environment(),
    deadline=None,
    derandomize=False,
    print_blob=True,
    database=None,
)


def pytest_configure(config: pytest.Config) -> None:
    """Register the `property` marker so strict-markers suites accept it.

    Args:
        config: The pytest configuration.
    """
    config.addinivalue_line(
        "markers", "property: a Hypothesis property test, run by the shared property test job"
    )


def pytest_report_header() -> list[str]:
    """Record the property test settings at the top of the pytest log.

    Returns:
        One header line naming the profile, the example count and the seed.
    """
    seed = os.environ.get("WEBBPULSE_PROPERTY_SEED", "") or "unset"
    return [
        f"webbpulse property tests: profile {PROFILE}, "
        f"{examples_from_environment()} examples per property, seed {seed}"
    ]
