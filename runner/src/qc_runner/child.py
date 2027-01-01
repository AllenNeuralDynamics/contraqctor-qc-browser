"""Runs one pipeline on one session; started by :func:`qc_runner.process.process_session` in its own process.

Usage: ``python -m qc_runner.child [--infer-version MODULE:FUNCTION --platform ID [--platforms YAML]] <pipeline>
<session folder> <output folder>``. The pipeline's entry point writes ``results.json`` and ``assets/`` directly into
``<output folder>``. An output folder given as a URL (``s3://...``) is opened as a ``UPath``.

With ``--infer-version``, the session's acquisition version is read first, by calling ``FUNCTION(session folder)``
(``FUNCTION`` may be dotted, ``module:object.method``). If the platform ``ID`` of the registry (``--platforms``, else
``$QC_RUNNER_PLATFORMS_FILE``, no default) does not support it, the child prints
``QC-RUNNER-UNSUPPORTED <version>`` on stdout and exits with code 3 without running the pipeline or writing anything.
A version that cannot be inferred (None, not a PEP 440 version, or the inference raising) is unknown, and the
pipeline runs. If the registry, the platform or the inference function cannot be loaded, the child reports it on
stderr and exits with code 4, which the parent treats as a runner error.

On Linux the child first sets its own ``oom_score_adj`` to 1000, so that if the container's memory limit is hit anyway
the kernel kills a session child, never the service or the runner that writes the cache. Only the named pipeline's
entry point is loaded (not every installed one), to keep the child small.

Any exception from the entry point is left to propagate: Python prints its traceback to stderr and exits with code 1,
and the parent turns that into an ``error`` result.

Extra pipelines can be registered without installing a package, through the ``QC_RUNNER_EXTRA_PIPELINES``
environment variable: ``name=module:function`` pairs separated by commas, merged over the installed entry points
(an entry with the same name replaces the installed one). It is for tests, which register fake pipelines this way,
and for debugging, for example to run a patched copy of a pipeline from a local module.
"""

import importlib
import importlib.metadata
import os
import sys
from pathlib import Path
from typing import Any

from qc_runner.pipelines import ENTRY_POINT_GROUP, IMPORTED_RESULTS, InputNotReady, Pipeline, load_pipelines

EXTRA_PIPELINES_ENV = "QC_RUNNER_EXTRA_PIPELINES"
UNKNOWN_PIPELINE = 2
UNSUPPORTED_VERSION = 3
RUNNER_SETUP_FAILED = 4
"""The child could not set up or its input was not ready. No QC result is published."""
IMPORTED_RESULTS_EXIT = 5
UNSUPPORTED_MARKER = "QC-RUNNER-UNSUPPORTED"
"""The stdout line ``QC-RUNNER-UNSUPPORTED <version>`` of a child that exits with ``UNSUPPORTED_VERSION``."""
OOM_SCORE_ADJ = Path("/proc/self/oom_score_adj")
"""Where a Linux process sets how readily the kernel's out-of-memory killer picks it (-1000 to 1000)."""
_OPTIONS = ("--infer-version", "--platform", "--platforms")
_USAGE = (
    "usage: python -m qc_runner.child [--infer-version MODULE:FUNCTION --platform ID [--platforms YAML]] "
    "<pipeline> <session folder> <output folder>"
)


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


def prefer_oom_kill() -> None:
    """Asks the kernel to kill this process first on out of memory (``oom_score_adj`` 1000); a no-op off Linux."""
    try:
        OOM_SCORE_ADJ.write_text("1000")
    except OSError:
        pass


def _pipeline(name: str) -> Pipeline | None:
    """The named pipeline: from ``QC_RUNNER_EXTRA_PIPELINES``, else the installed entry point of that name (loading
    only that one); None if there is none."""
    extra = extra_pipelines()
    if name in extra:
        return extra[name]
    for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP, name=name):
        return entry.load()
    return None


def _output(location: str) -> Any:
    """Returns the output folder: a ``UPath`` for a URL, a ``Path`` otherwise."""
    if "://" in location:
        from upath import UPath

        return UPath(location)
    return Path(location)


def _split(args: list[str]) -> tuple[dict[str, str], list[str]] | None:
    """Splits the options (each with a value) from the positional arguments; None if an option has no value."""
    options: dict[str, str] = {}
    positional: list[str] = []
    index = 0
    while index < len(args):
        if args[index] in _OPTIONS:
            if index + 1 >= len(args):
                return None
            options[args[index]] = args[index + 1]
            index += 2
        else:
            positional.append(args[index])
            index += 1
    return options, positional


class SetupError(Exception):
    """The child cannot check the session's version: the registry, the platform or the inference cannot be loaded."""


def _unsupported_version(session: Path, inference: str, platform_id: str, platforms_file: str | None) -> str | None:
    """The inferred version of the session if the platform does not support it, else None.

    Raises:
        SetupError: If the registry, the platform or the inference function cannot be loaded.
    """
    from qc_runner.platforms import load_object, load_platforms, release_of

    try:
        platforms = load_platforms(platforms_file, platform_id=platform_id)
        if platform_id not in platforms:
            raise KeyError(f"no platform {platform_id!r} in the registry ({', '.join(platforms)})")
        platform = platforms[platform_id]
        infer = load_object(inference)
    except Exception as error:
        raise SetupError(f"{type(error).__name__}: {error}") from error
    try:
        version = infer(session)
    except Exception as error:
        print(f"Could not infer the version of {session} ({type(error).__name__}: {error}).", file=sys.stderr)
        return None
    if version is None or not str(version).strip():
        return None
    version = str(version).strip()
    if release_of(version) is None:
        print(f"The inferred version {version!r} of {session} is not a version; running it.", file=sys.stderr)
        return None
    return None if platform.is_supported(version) else version


def main(argv: list[str] | None = None) -> int:
    prefer_oom_kill()
    split = _split(sys.argv[1:] if argv is None else argv)
    if split is None or len(split[1]) != 3:
        print(_USAGE, file=sys.stderr)
        return UNKNOWN_PIPELINE
    options, (name, session, output) = split
    inference = options.get("--infer-version")
    if inference and not options.get("--platform"):
        print("--infer-version needs --platform (whose supported versions apply).", file=sys.stderr)
        return UNKNOWN_PIPELINE
    pipeline = _pipeline(name)
    if pipeline is None:
        available = {entry.name for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)}
        available |= set(extra_pipelines())
        print(f"Unknown pipeline '{name}'. Available: {', '.join(sorted(available)) or 'none'}.", file=sys.stderr)
        return UNKNOWN_PIPELINE
    if inference:
        try:
            version = _unsupported_version(Path(session), inference, options["--platform"], options.get("--platforms"))
        except SetupError as error:
            print(f"Could not check the version of {session}: {error}", file=sys.stderr)
            return RUNNER_SETUP_FAILED
        if version is not None:
            print(f"{UNSUPPORTED_MARKER} {version}", flush=True)
            return UNSUPPORTED_VERSION
    try:
        result = pipeline(Path(session), _output(output))
    except InputNotReady as error:
        print(str(error), file=sys.stderr)
        return RUNNER_SETUP_FAILED
    return IMPORTED_RESULTS_EXIT if result is IMPORTED_RESULTS else 0


if __name__ == "__main__":
    sys.exit(main())
