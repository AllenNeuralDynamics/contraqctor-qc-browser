"""Discovery of QC pipelines installed through the ``contraqctor.qc_pipelines`` entry point group.

A pipeline is a callable ``run_qc(session, output)``: it reads the raw session folder ``session`` and writes
``results.json`` and ``assets/`` directly into the folder ``output``.

An entry point that fails to load (for example a missing dependency) never stops discovery: it is logged, left
out of the pipelines, and returned by :func:`find_pipelines` next to the ones that loaded.
"""

import importlib.metadata
import logging
import os
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "contraqctor.qc_pipelines"

Pipeline = Callable[[str | os.PathLike, str | os.PathLike], Any]
IMPORTED_RESULTS = object()
"""A pipeline returns this after staging an existing, validated result bundle."""


class InputNotReady(RuntimeError):
    """The input needs to be retried without publishing a QC result."""


def find_pipelines() -> tuple[dict[str, Pipeline], dict[str, str]]:
    """Loads the installed entry points.

    Returns:
        The pipelines that loaded, by entry point name, and the ones that did not, mapped to ``Type: message``.
    """
    loaded: dict[str, Pipeline] = {}
    broken: dict[str, str] = {}
    for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP):
        try:
            loaded[entry.name] = entry.load()
        except Exception as error:
            broken[entry.name] = f"{type(error).__name__}: {error}"
            logger.warning("Could not load the QC pipeline '%s': %s", entry.name, broken[entry.name])
    return loaded, broken


def load_pipelines() -> dict[str, Pipeline]:
    """Returns the installed pipelines that load, by entry point name."""
    return find_pipelines()[0]
