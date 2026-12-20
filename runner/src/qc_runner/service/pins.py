"""The versions this runner runs with: the pipeline's package, contraqctor, the data contract and the runner commit.

Package versions come from ``importlib.metadata``, and commits from the packages' ``direct_url.json`` (the git
dependencies of ``uv.lock`` record the commit they were installed from).
"""

import importlib.metadata
import json
import logging
import os
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from qc_runner.pipelines import ENTRY_POINT_GROUP
from qc_runner.platforms import Platform, load_object, minor_of

logger = logging.getLogger(__name__)

COMMIT_ENV = "QC_RUNNER_COMMIT"
"""Set by the image build to the commit it was built from."""


@dataclass(frozen=True)
class Pins:
    pipeline_package: str | None = None
    pipeline_version: str | None = None
    pipeline_commit: str | None = None
    contraqctor_version: str | None = None
    contraqctor_commit: str | None = None
    contract_name: str | None = None
    contract_version: str | None = None
    runner_commit: str | None = None

    @property
    def own_minor(self) -> str | None:
        """``major.minor`` of the pipeline package: the acquisition version it writes itself."""
        return minor_of(self.pipeline_version)

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


def _commit(distribution: importlib.metadata.Distribution) -> str | None:
    try:
        text = distribution.read_text("direct_url.json")
        commit = json.loads(text)["vcs_info"]["commit_id"] if text else None
    except (KeyError, TypeError, ValueError):
        return None
    return commit[:7] if commit else None


def _distribution(name: str) -> importlib.metadata.Distribution | None:
    try:
        return importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _pipeline_distribution(pipeline: str) -> importlib.metadata.Distribution | None:
    for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP, name=pipeline):
        if entry.dist is not None:
            return entry.dist
    return None


def runner_commit() -> str | None:
    """The commit the runner was built from: ``$QC_RUNNER_COMMIT``, else the git checkout it runs from."""
    if os.environ.get(COMMIT_ENV):
        return os.environ[COMMIT_ENV][:7]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


_PINS: dict[str, Pins] = {}


def runner_pins(platform: Platform) -> Pins:
    """The platform's pins, worked out once per process (importing the contract can take a few seconds)."""
    if platform.id not in _PINS:
        _PINS[platform.id] = _pins(platform)
    return _PINS[platform.id]


def _pins(platform: Platform) -> Pins:
    pipeline = _pipeline_distribution(platform.pipeline)
    contraqctor = _distribution("contraqctor")
    contract_name = contract_version = None
    if platform.contract:
        try:
            contract = load_object(platform.contract)
            contract_name, contract_version = contract.__name__, str(contract.version)
        except Exception as error:
            logger.warning("Could not load the contract %s: %s", platform.contract, error)
    return Pins(
        pipeline_package=pipeline.metadata["Name"] if pipeline else None,
        pipeline_version=pipeline.version if pipeline else None,
        pipeline_commit=_commit(pipeline) if pipeline else None,
        contraqctor_version=contraqctor.version if contraqctor else None,
        contraqctor_commit=_commit(contraqctor) if contraqctor else None,
        contract_name=contract_name,
        contract_version=contract_version,
        runner_commit=runner_commit(),
    )
