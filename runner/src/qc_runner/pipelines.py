"""Discovery of QC pipelines installed through the ``contraqctor.qc_pipelines`` entry point group.

A pipeline is a callable ``run_qc(session, output)``: it reads the raw session folder ``session`` and writes a
``contraqctor_qc/`` folder under ``output``.

An entry point that fails to load (for example a missing dependency) never stops discovery: it is logged, left
out of the pipelines, and reported by :func:`broken_pipelines`.
"""

import importlib.metadata
import logging
import os
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "contraqctor.qc_pipelines"

Pipeline = Callable[[str | os.PathLike, str | os.PathLike], Any]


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


def broken_pipelines() -> dict[str, str]:
    """Returns the installed entry points that fail to load, mapped to the error."""
    return find_pipelines()[1]
