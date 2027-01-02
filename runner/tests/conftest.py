"""Shared fixtures."""

import os
from pathlib import Path

import pytest

EXAMPLE_REGISTRY = Path(__file__).resolve().parents[1] / "examples/platforms.vr-foraging.yaml"


@pytest.fixture(autouse=True)
def _no_runner_environment(monkeypatch):
    """Clears the developer's QC_RUNNER_* variables: the runner reads configuration from these variables."""
    for name in [name for name in os.environ if name.startswith("QC_RUNNER_")]:
        monkeypatch.delenv(name)
    # No registry is packaged: the tests that need one use the example (tests of the unset case delete this).
    monkeypatch.setenv("QC_RUNNER_PLATFORMS_FILE", str(EXAMPLE_REGISTRY))
