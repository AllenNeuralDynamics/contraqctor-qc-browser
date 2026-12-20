"""The runner's deployment configuration, read from the environment (the ``.env`` file of the deployment).

The built-in platform registry (``platforms.yaml``) holds what is tied to code: pipeline, contract, version rules,
display names. The environment holds the deployment values: which platforms to ingest, where their results go, how
many sessions run at once, the schedule and the service's URL. A platform's variables are prefixed with
:func:`env_prefix` of its id (``vr-foraging`` reads ``QC_RUNNER_VR_FORAGING_OUTPUT`` and so on).

The service and the ``qc-runner run`` subprocesses it starts read the same environment, so they agree. Invalid values
raise :class:`ConfigError` naming the variable. A Teams webhook URL is a secret: only whether it is set is kept, so it
never reaches an error, a repr, a log or a page.
"""

import dataclasses
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from qc_runner.platforms import PLATFORMS_FILE_ENV, ConfigError, Platform, env_prefix

__all__ = ["Config", "ConfigError", "PlatformEnv", "enabled_platforms", "env_prefix", "load_config"]

PLATFORMS = "QC_RUNNER_PLATFORMS"
SCHEDULE = "QC_RUNNER_SCHEDULE"
MAX_RUNTIME_HOURS = "QC_RUNNER_MAX_RUNTIME_HOURS"
REPORT_TIME = "QC_RUNNER_REPORT_TIME"
TIMEZONE = "QC_RUNNER_TIMEZONE"
PUBLIC_URL = "QC_RUNNER_PUBLIC_URL"
BASE_PATH = "QC_RUNNER_BASE_PATH"
WORKER_MEMORY_GB = "QC_RUNNER_WORKER_MEMORY_GB"
MOUNT_MEMORY_MB = "QC_RUNNER_MOUNT_MEMORY_MB"

VARIABLES = (
    PLATFORMS,
    PLATFORMS_FILE_ENV,
    SCHEDULE,
    MAX_RUNTIME_HOURS,
    REPORT_TIME,
    TIMEZONE,
    PUBLIC_URL,
    BASE_PATH,
    WORKER_MEMORY_GB,
    MOUNT_MEMORY_MB,
)
"""The global variables read here (``QC_RUNNER_PLATFORMS_FILE`` is read by :func:`qc_runner.platforms.config_path`)."""

PLATFORM_VARIABLES = ("OUTPUT", "ACQUISITION_TYPE", "WORKERS", "TEAMS_WEBHOOK", "VIEWER_URL")
"""The per-platform variables, after the platform's :func:`env_prefix`."""

DEFAULT_PLATFORMS = ("vr-foraging",)


@dataclass(frozen=True)
class PlatformEnv:
    """A platform's deployment values from the environment; None where the registry value is kept."""

    output: str | None = None
    acquisition_type: str | None = None
    workers: int | None = None
    webhook_set: bool = False
    """Whether ``<prefix>TEAMS_WEBHOOK`` is set. The URL itself is never kept here."""
    viewer_url: str | None = None


@dataclass(frozen=True)
class Config:
    platforms: tuple[str, ...] = DEFAULT_PLATFORMS
    schedule: str | None = "02:00"
    max_runtime_hours: float = 20.0
    report_time: str = "08:00"
    timezone: str = "America/Los_Angeles"
    public_url: str | None = None
    base_path: str = ""
    worker_memory_gb: float = 1.25
    mount_memory_mb: int = 512
    per_platform: dict[str, PlatformEnv] = dataclasses.field(default_factory=dict)


def _get(environ: Mapping[str, str], name: str) -> str | None:
    """The stripped value, or None when unset or blank."""
    value = environ.get(name)
    if value is None or not value.strip():
        return None
    return value.strip()


_TIME = re.compile(r"([0-9]{1,2}):([0-9]{2})")


def _time(name: str, value: str) -> str:
    match = _TIME.fullmatch(value)
    if match is None or int(match[1]) >= 24 or int(match[2]) >= 60:
        raise ConfigError(f"{name}: expected a time HH:MM, got {value!r}")
    return f"{int(match[1]):02d}:{int(match[2]):02d}"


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


def _timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ConfigError(f"{TIMEZONE}: unknown time zone {value!r}") from error
    return value


def _platform_ids(value: str | None) -> tuple[str, ...]:
    if value is None:
        return DEFAULT_PLATFORMS
    ids = tuple(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))
    if not ids:
        raise ConfigError(f"{PLATFORMS}: expected comma-separated platform ids, got {value!r}")
    return ids


def platform_env(platform_id: str, environ: Mapping[str, str] = os.environ) -> PlatformEnv:
    """The deployment values of one platform (``<prefix>OUTPUT`` and so on)."""
    prefix = env_prefix(platform_id)

    def get(suffix: str) -> str | None:
        return _get(environ, prefix + suffix)

    output = get("OUTPUT")
    workers = get("WORKERS")
    viewer_url = get("VIEWER_URL")
    return PlatformEnv(
        output=_output(prefix + "OUTPUT", output) if output is not None else None,
        acquisition_type=get("ACQUISITION_TYPE"),
        workers=_positive_int(prefix + "WORKERS", workers) if workers is not None else None,
        # Only whether it is set: the URL is a secret and is read where it is used (qc_runner.service.notify).
        webhook_set=get("TEAMS_WEBHOOK") is not None,
        viewer_url=_http_url(prefix + "VIEWER_URL", viewer_url) if viewer_url is not None else None,
    )


def load_config(environ: Mapping[str, str] = os.environ) -> Config:
    """Reads the configuration from ``environ``; unset or blank variables take their defaults.

    ``QC_RUNNER_SCHEDULE`` set but empty means no nightly run.

    Raises:
        ConfigError: If a value is invalid; the message names the variable (never a webhook URL).
    """
    platforms = _platform_ids(_get(environ, PLATFORMS))
    schedule = _get(environ, SCHEDULE)
    if SCHEDULE in environ and schedule is None:
        schedule_value = None
    else:
        schedule_value = _time(SCHEDULE, schedule or "02:00")
    max_runtime = _get(environ, MAX_RUNTIME_HOURS)
    report_time = _get(environ, REPORT_TIME)
    public_url = _get(environ, PUBLIC_URL)
    worker_memory = _get(environ, WORKER_MEMORY_GB)
    mount_memory = _get(environ, MOUNT_MEMORY_MB)
    return Config(
        platforms=platforms,
        schedule=schedule_value,
        max_runtime_hours=_positive_float(MAX_RUNTIME_HOURS, max_runtime) if max_runtime else 20.0,
        report_time=_time(REPORT_TIME, report_time) if report_time else "08:00",
        timezone=_timezone(_get(environ, TIMEZONE) or "America/Los_Angeles"),
        public_url=_http_url(PUBLIC_URL, public_url) if public_url else None,
        base_path=_base_path(_get(environ, BASE_PATH)),
        worker_memory_gb=_positive_float(WORKER_MEMORY_GB, worker_memory) if worker_memory else 1.25,
        mount_memory_mb=_mount_memory(mount_memory) if mount_memory else MOUNT_MEMORY_MIN_MB,
        per_platform={platform_id: platform_env(platform_id, environ) for platform_id in platforms},
    )


def apply_env(platform: Platform, values: PlatformEnv) -> Platform:
    """The platform with the environment's deployment values in place of the registry's."""
    changes: dict[str, object] = {}
    if values.workers is not None:
        changes["workers"] = values.workers
    if values.output is not None:
        changes["output"] = values.output
    if values.acquisition_type is not None:
        changes["acquisition_type"] = values.acquisition_type
    if values.viewer_url is not None:
        changes["viewer_url"] = values.viewer_url
    return dataclasses.replace(platform, **changes)


def enabled_platforms(config: Config, registry: dict[str, Platform]) -> dict[str, Platform]:
    """The registry entries named by ``config.platforms``, in that order, with the environment's values and the
    global schedule applied.

    Raises:
        ConfigError: If a platform id is not in the registry.
    """
    unknown = [platform_id for platform_id in config.platforms if platform_id not in registry]
    if unknown:
        raise ConfigError(
            f"{PLATFORMS}: unknown platform {', '.join(map(repr, unknown))}; known platforms: {', '.join(registry)}"
        )
    return {
        platform_id: dataclasses.replace(
            apply_env(registry[platform_id], config.per_platform.get(platform_id) or PlatformEnv()),
            schedule=config.schedule,
        )
        for platform_id in config.platforms
    }
