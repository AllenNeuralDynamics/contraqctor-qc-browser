"""Discovery of QC pipelines installed through the ``contraqctor.qc_pipelines`` entry point group.

A pipeline is a callable ``run_qc(session, output)``: it reads the raw session folder ``session`` and writes a
``contraqctor_qc/`` folder under ``output``.
"""

import importlib.metadata
import os
from collections.abc import Callable
from typing import Any

ENTRY_POINT_GROUP = "contraqctor.qc_pipelines"

Pipeline = Callable[[str | os.PathLike, str | os.PathLike], Any]


def load_pipelines() -> dict[str, Pipeline]:
    """Returns the installed pipelines by entry point name."""
    return {entry.name: entry.load() for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)}
