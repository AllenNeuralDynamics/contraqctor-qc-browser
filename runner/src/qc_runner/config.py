"""Environment overrides for pipeline execution and reporting."""

import dataclasses
import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from qc_runner.platforms import ConfigError, Platform

OUTPUT = "QC_RUNNER_OUTPUT"
WORKERS = "QC_RUNNER_WORKERS"
TEAMS_WEBHOOK = "QC_RUNNER_TEAMS_WEBHOOK"
VIEWER_URL = "QC_RUNNER_VIEWER_URL"
QUERY = "QC_RUNNER_QUERY"
WORKER_MEMORY_GB = "QC_RUNNER_WORKER_MEMORY_GB"


@dataclass(frozen=True)
class Config:
    output: str | None = None
    """None: the registry's value is kept (and so for the other optional values)."""
    workers: int | None = None
    viewer_url: str | None = None
    query: dict[str, Any] | None = dataclasses.field(default=None, repr=False)
    """The metadata-DB filter from ``QC_RUNNER_QUERY``; None keeps the registry's ``query_filter``."""
    worker_memory_gb: float = 1.25


def _get(environ: Mapping[str, str], name: str) -> str | None:
    return environ.get(name, "").strip() or None


def parse_query(value: str, name: str = QUERY) -> dict[str, Any]:
    """A metadata-DB filter given as a JSON object, passed to the database verbatim.

    Raises:
        ConfigError: If it is not JSON or not an object. The message gives the parse error and where it is, never the
            value.
    """
    try:
        query = json.loads(value)
    except json.JSONDecodeError as error:
        raise ConfigError(
            f"{name}: not valid JSON: {error.msg} at line {error.lineno} column {error.colno} (char {error.pos})"
        ) from None
    if not isinstance(query, dict):
        raise ConfigError(f"{name}: expected a JSON object, got a JSON {type(query).__name__}")
    return query


def _positive_float(name: str, value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = math.nan
    if not (number > 0 and math.isfinite(number)):
        raise ConfigError(f"{name}: expected a positive number, got {value!r}")
    return number


def _positive_int(name: str, value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise ConfigError(f"{name}: expected a positive whole number, got {value!r}")
    return number


def _http_url(name: str, value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"{name}: expected an http:// or https:// URL, got {value!r}")
    return value.rstrip("/")


def _output(name: str, value: str) -> str:
    """An s3:// URL or a local path."""
    if "://" in value and not (value.startswith("s3://") and urlsplit(value).netloc):
        raise ConfigError(f"{name}: expected an s3://bucket/prefix URL or a local path, got {value!r}")
    return value


def load_config(environ: Mapping[str, str] = os.environ) -> Config:
    """Reads the configuration from ``environ``; unset or blank variables take their defaults.

    Raises:
        ConfigError: If a value is invalid; the message names the variable and omits the query.
    """
    output = _get(environ, OUTPUT)
    workers = _get(environ, WORKERS)
    viewer_url = _get(environ, VIEWER_URL)
    query = _get(environ, QUERY)
    worker_memory = _get(environ, WORKER_MEMORY_GB)
    return Config(
        output=_output(OUTPUT, output) if output is not None else None,
        workers=_positive_int(WORKERS, workers) if workers is not None else None,
        viewer_url=_http_url(VIEWER_URL, viewer_url) if viewer_url is not None else None,
        query=parse_query(query) if query is not None else None,
        worker_memory_gb=_positive_float(WORKER_MEMORY_GB, worker_memory) if worker_memory else 1.25,
    )


def apply_env(platform: Platform, config: Config) -> Platform:
    """The platform with the environment's deployment values in place of the registry's."""
    changes: dict[str, object] = {}
    if config.workers is not None:
        changes["workers"] = config.workers
    if config.output is not None:
        changes["output"] = config.output
    if config.query is not None:
        changes["query_filter"] = config.query
    if config.viewer_url is not None:
        changes["viewer_url"] = config.viewer_url
    return dataclasses.replace(platform, **changes)
