"""The runner's deployment configuration, read from the environment (the ``.env`` file of the deployment).

A deployment runs one platform: the single entry of the platform registry (the packaged ``platforms.yaml``, or the
file named by ``QC_RUNNER_PLATFORMS_FILE``). The registry holds what is tied to code: pipeline, contract, version
rules, display name and the default metadata query. The environment holds the deployment values: where the results
go, how many sessions run at once, the metadata query, how often a pass starts, when the daily report is sent (and so
the time zone of the "local day") and the service's URL.

The service and the ``qc-runner run`` subprocesses it starts read the same environment, so they agree. Invalid values
raise :class:`ConfigError` naming the variable. A Teams webhook URL is a secret: only whether it is set is kept, so it
never reaches an error, a repr, a log or a page. The metadata query is never put in an error either: only where and
why it does not parse.
"""

import dataclasses
import datetime
import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from qc_runner.platforms import PLATFORMS_FILE_ENV, ConfigError, Platform

__all__ = [
    "Config",
    "ConfigError",
    "ReportTime",
    "apply_env",
    "deployment_platform",
    "load_config",
    "parse_query",
    "parse_report_time",
]

OUTPUT = "QC_RUNNER_OUTPUT"
WORKERS = "QC_RUNNER_WORKERS"
TEAMS_WEBHOOK = "QC_RUNNER_TEAMS_WEBHOOK"
VIEWER_URL = "QC_RUNNER_VIEWER_URL"
QUERY = "QC_RUNNER_QUERY"
INTERVAL_MINUTES = "QC_RUNNER_INTERVAL_MINUTES"
MAX_RUNTIME_HOURS = "QC_RUNNER_MAX_RUNTIME_HOURS"
REPORT_TIME = "QC_RUNNER_REPORT_TIME"
PUBLIC_URL = "QC_RUNNER_PUBLIC_URL"
BASE_PATH = "QC_RUNNER_BASE_PATH"
WORKER_MEMORY_GB = "QC_RUNNER_WORKER_MEMORY_GB"
MOUNT_MEMORY_MB = "QC_RUNNER_MOUNT_MEMORY_MB"

VARIABLES = (
    PLATFORMS_FILE_ENV,
    OUTPUT,
    WORKERS,
    TEAMS_WEBHOOK,
    VIEWER_URL,
    QUERY,
    INTERVAL_MINUTES,
    MAX_RUNTIME_HOURS,
    REPORT_TIME,
    PUBLIC_URL,
    BASE_PATH,
    WORKER_MEMORY_GB,
    MOUNT_MEMORY_MB,
)
"""The variables read here (``QC_RUNNER_PLATFORMS_FILE`` is read by :func:`qc_runner.platforms.config_path`, and
``QC_RUNNER_TEAMS_WEBHOOK`` only by :mod:`qc_runner.service.notify`, which sends with it)."""

DEFAULT_INTERVAL_MINUTES = 15
MIN_INTERVAL_MINUTES = 5
DEFAULT_MAX_RUNTIME_HOURS = 6.0
DEFAULT_REPORT_TIME = "08:00[America/Los_Angeles]"


@dataclass(frozen=True)
class ReportTime:
    """When the daily report is due each day, and the zone that defines the "local day" everywhere."""

    hour: int
    minute: int
    tz: datetime.tzinfo
    text: str
    """The value as given, normalised (``08:00[America/Los_Angeles]``, ``08:00-08:00``)."""

    @property
    def clock(self) -> str:
        """``HH:MM``."""
        return f"{self.hour:02d}:{self.minute:02d}"

    def __str__(self) -> str:
        return self.text


@dataclass(frozen=True)
class Config:
    output: str | None = None
    """None: the registry's value is kept (and so for the other optional values)."""
    workers: int | None = None
    webhook_set: bool = False
    """Whether ``QC_RUNNER_TEAMS_WEBHOOK`` is set. The URL itself is never kept here."""
    viewer_url: str | None = None
    query: dict[str, Any] | None = dataclasses.field(default=None, repr=False)
    """The metadata-DB filter from ``QC_RUNNER_QUERY``; None keeps the registry's ``query_filter``."""
    interval_minutes: int | None = DEFAULT_INTERVAL_MINUTES
    """Minutes between the starts of two passes; None for no automatic pass."""
    max_runtime_hours: float = DEFAULT_MAX_RUNTIME_HOURS
    report_time: ReportTime = dataclasses.field(default_factory=lambda: parse_report_time(DEFAULT_REPORT_TIME))
    public_url: str | None = None
    base_path: str = ""
    worker_memory_gb: float = 1.25
    mount_memory_mb: int = 512

    @property
    def tz(self) -> datetime.tzinfo:
        """The zone of the local day: the report time's."""
        return self.report_time.tz


def _get(environ: Mapping[str, str], name: str) -> str | None:
    """The stripped value, or None when unset or blank."""
    value = environ.get(name)
    if value is None or not value.strip():
        return None
    return value.strip()


_REPORT_TIME = re.compile(
    r"([0-9]{1,2}):([0-9]{2})(?:\[([A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+)*)\]|(Z)|([+-])([0-9]{2}):([0-9]{2}))",
    re.ASCII,
)
_REPORT_TIME_FORMS = "HH:MM[Area/City] (an IANA zone, e.g. 08:00[America/Los_Angeles]), HH:MMZ or HH:MM+HH:MM"


def parse_report_time(value: str, name: str = REPORT_TIME) -> ReportTime:
    """An ISO 8601 time with an RFC 9557 IANA zone suffix (``08:00[America/Los_Angeles]``, DST-aware), or with a fixed
    offset (``08:00Z``, ``08:00-08:00``).

    Raises:
        ConfigError: For anything else (a bare ``HH:MM`` included: the zone must be said).
    """
    match = _REPORT_TIME.fullmatch(value.strip())
    if match is None or int(match[1]) >= 24 or int(match[2]) >= 60:
        raise ConfigError(f"{name}: expected {_REPORT_TIME_FORMS}, got {value!r}")
    hour, minute = int(match[1]), int(match[2])
    clock = f"{hour:02d}:{minute:02d}"
    tz: datetime.tzinfo
    if match[3]:
        try:
            tz = ZoneInfo(match[3])
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ConfigError(f"{name}: unknown IANA time zone {match[3]!r}") from error
        text = f"{clock}[{match[3]}]"
    elif match[4]:
        tz, text = datetime.UTC, f"{clock}Z"
    else:
        hours, minutes = int(match[6]), int(match[7])
        if hours >= 24 or minutes >= 60:
            raise ConfigError(f"{name}: expected an offset of at most 23:59, got {value!r}")
        offset = datetime.timedelta(hours=hours, minutes=minutes) * (-1 if match[5] == "-" else 1)
        tz, text = datetime.timezone(offset), f"{clock}{match[5]}{match[6]}:{match[7]}"
    return ReportTime(hour, minute, tz, text)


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


def _interval(environ: Mapping[str, str]) -> int | None:
    """``QC_RUNNER_INTERVAL_MINUTES``: unset gives the default; set empty, or 0, turns the automatic passes off."""
    if INTERVAL_MINUTES not in environ:
        return DEFAULT_INTERVAL_MINUTES
    value = _get(environ, INTERVAL_MINUTES)
    if value is None:
        return None
    try:
        number = int(value)
    except ValueError:
        number = -1
    if number == 0:
        return None
    if number < MIN_INTERVAL_MINUTES:
        raise ConfigError(
            f"{INTERVAL_MINUTES}: expected whole minutes, at least {MIN_INTERVAL_MINUTES} (0 or empty for no "
            f"automatic pass), got {value!r}"
        )
    return number


MOUNT_MEMORY_MIN_MB = 512
"""The smallest ``--memory-target`` (MiB) mount-s3 1.26 accepts."""


def _mount_memory(value: str) -> int:
    number = _positive_int(MOUNT_MEMORY_MB, value)
    if number < MOUNT_MEMORY_MIN_MB:
        raise ConfigError(
            f"{MOUNT_MEMORY_MB}: mount-s3's memory target must be at least {MOUNT_MEMORY_MIN_MB} MiB, got {value!r}"
        )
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


def _base_path(value: str | None) -> str:
    if value is None:
        return ""
    if not value.startswith("/") or "//" in value or any(char.isspace() for char in value):
        raise ConfigError(f"{BASE_PATH}: expected a URL path starting with '/' (for example /qc-runner), got {value!r}")
    return value.rstrip("/")


def load_config(environ: Mapping[str, str] = os.environ) -> Config:
    """Reads the configuration from ``environ``; unset or blank variables take their defaults.

    ``QC_RUNNER_INTERVAL_MINUTES`` set empty (or 0) means no automatic pass.

    Raises:
        ConfigError: If a value is invalid; the message names the variable (never a webhook URL, never the query).
    """
    output = _get(environ, OUTPUT)
    workers = _get(environ, WORKERS)
    viewer_url = _get(environ, VIEWER_URL)
    query = _get(environ, QUERY)
    max_runtime = _get(environ, MAX_RUNTIME_HOURS)
    report_time = _get(environ, REPORT_TIME)
    public_url = _get(environ, PUBLIC_URL)
    worker_memory = _get(environ, WORKER_MEMORY_GB)
    mount_memory = _get(environ, MOUNT_MEMORY_MB)
    return Config(
        output=_output(OUTPUT, output) if output is not None else None,
        workers=_positive_int(WORKERS, workers) if workers is not None else None,
        # Only whether it is set: the URL is a secret and is read where it is used (qc_runner.service.notify).
        webhook_set=_get(environ, TEAMS_WEBHOOK) is not None,
        viewer_url=_http_url(VIEWER_URL, viewer_url) if viewer_url is not None else None,
        query=parse_query(query) if query is not None else None,
        interval_minutes=_interval(environ),
        max_runtime_hours=_positive_float(MAX_RUNTIME_HOURS, max_runtime) if max_runtime else DEFAULT_MAX_RUNTIME_HOURS,
        report_time=parse_report_time(report_time or DEFAULT_REPORT_TIME),
        public_url=_http_url(PUBLIC_URL, public_url) if public_url else None,
        base_path=_base_path(_get(environ, BASE_PATH)),
        worker_memory_gb=_positive_float(WORKER_MEMORY_GB, worker_memory) if worker_memory else 1.25,
        mount_memory_mb=_mount_memory(mount_memory) if mount_memory else MOUNT_MEMORY_MIN_MB,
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


def deployment_platform(config: Config, registry: dict[str, Platform]) -> Platform:
    """The registry's single platform, with the environment's values applied.

    Raises:
        ConfigError: If the registry lists more than one platform (a deployment runs one).
    """
    if len(registry) != 1:
        raise ConfigError(
            f"{PLATFORMS_FILE_ENV}: a deployment runs one platform, but the platform registry lists "
            f"{len(registry)} ({', '.join(registry)}); point {PLATFORMS_FILE_ENV} at a registry with only the one "
            "to run"
        )
    return apply_env(next(iter(registry.values())), config)
