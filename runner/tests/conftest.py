"""Shared fixtures."""

import os

import pytest


@pytest.fixture(autouse=True)
def _no_runner_environment(monkeypatch):
    """Clears the developer's QC_RUNNER_* variables: the CLI and the service read their configuration from them."""
    for name in [name for name in os.environ if name.startswith("QC_RUNNER_")]:
        monkeypatch.delenv(name)
