"""Runs one pipeline on one session; started by :func:`qc_runner.process.process_session` in its own process.

Usage: ``python -m qc_runner.child <pipeline> <session folder> <output folder>``. The pipeline's entry point writes
``results.json`` and ``assets/`` directly into ``<output folder>``. An output folder given as a URL (``s3://...``) is
opened as a ``UPath``.

Any exception from the entry point is left to propagate: Python prints its traceback to stderr and exits with code 1,
and the parent turns that into an ``error`` result.

Extra pipelines can be registered without installing a package, through the ``QC_RUNNER_EXTRA_PIPELINES``
environment variable: ``name=module:function`` pairs separated by commas, merged over the installed entry points
(an entry with the same name replaces the installed one). It is for tests, which register fake pipelines this way,
and for debugging, for example to run a patched copy of a pipeline from a local module.
"""

import importlib
import os
import sys
from pathlib import Path
from typing import Any

from qc_runner.pipelines import Pipeline, load_pipelines

EXTRA_PIPELINES_ENV = "QC_RUNNER_EXTRA_PIPELINES"
UNKNOWN_PIPELINE = 2


def _extra_pipelines(spec: str) -> dict[str, Pipeline]:
    """Returns the pipelines named in ``QC_RUNNER_EXTRA_PIPELINES`` (``name=module:function,...``)."""
    found = {}
    for item in filter(None, (part.strip() for part in spec.split(","))):
        name, _, target = item.partition("=")
        module, _, function = target.partition(":")
        if not (name.strip() and module.strip() and function.strip()):
            raise ValueError(f"{EXTRA_PIPELINES_ENV}: expected 'name=module:function', got {item!r}.")
        found[name.strip()] = getattr(importlib.import_module(module.strip()), function.strip())
    return found


def extra_pipelines() -> dict[str, Pipeline]:
    """Returns the pipelines registered through ``QC_RUNNER_EXTRA_PIPELINES``."""
    return _extra_pipelines(os.environ.get(EXTRA_PIPELINES_ENV, ""))


def pipelines() -> dict[str, Pipeline]:
    """Returns the installed pipelines with those of ``QC_RUNNER_EXTRA_PIPELINES`` merged over them."""
    return {**load_pipelines(), **extra_pipelines()}


def _output(location: str) -> Any:
    """Returns the output folder: a ``UPath`` for a URL, a ``Path`` otherwise."""
    if "://" in location:
        from upath import UPath

        return UPath(location)
    return Path(location)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3:
        print("usage: python -m qc_runner.child <pipeline> <session folder> <output folder>", file=sys.stderr)
        return UNKNOWN_PIPELINE
    name, session, output = args
    available = pipelines()
    if name not in available:
        print(f"Unknown pipeline '{name}'. Available: {', '.join(sorted(available)) or 'none'}.", file=sys.stderr)
        return UNKNOWN_PIPELINE
    available[name](Path(session), _output(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
