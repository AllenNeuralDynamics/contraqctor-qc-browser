"""The platform registry: how each platform's sessions are found, which pipeline and contract read them, and which
acquisition versions its pipeline reads.

The registry is a YAML file (the packaged ``platforms.yaml`` by default, or the file named by
``QC_RUNNER_PLATFORMS_FILE``) with a ``platforms`` list. It holds what is tied to code; the deployment values (which
platforms run, their output, workers, the schedule) come from the environment (:mod:`qc_runner.config`).
``qc-runner run`` uses it to leave out the sessions acquired with an unsupported version; the service uses it for its
status pages. Both go through :func:`filter_supported`, so they agree on what is pending.
"""

import importlib
import logging
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from qc_runner.discover import SessionRow

logger = logging.getLogger(__name__)

PLATFORMS_FILE_ENV = "QC_RUNNER_PLATFORMS_FILE"
DEFAULT_CONFIG = Path(__file__).with_name("platforms.yaml")
DEFAULT_QUERY = "qc_runner.discover:read_session_table"
DEFAULT_METADATA_DB = "metadata_index_v2"
UNKNOWN = "Unknown"
"""The label of a version that matches no rule (or cannot be parsed); such sessions are processed."""


class ConfigError(ValueError):
    """The platforms config or the environment configuration cannot be read or is invalid."""


def env_prefix(platform_id: str) -> str:
    """The prefix of a platform's environment variables: ``vr-foraging`` gives ``QC_RUNNER_VR_FORAGING_``."""
    return "QC_RUNNER_" + platform_id.upper().replace("-", "_") + "_"


@dataclass(frozen=True)
class VersionRule:
    """One ``supported_versions`` rule: the versions it matches, the label shown for them, and whether they run."""

    versions: SpecifierSet
    label: str
    supported: bool


@dataclass(frozen=True)
class Notifications:
    """A platform's notification channel. The webhook URL itself is read from the ``webhook_env`` variable."""

    channel: str = "teams"
    name: str = ""
    webhook_env: str | None = None


@dataclass(frozen=True)
class Platform:
    id: str
    name: str
    pipeline: str
    output: str
    session_table: str | None = None
    acquisition_type: str = ""
    """The metadata DB's ``acquisition.acquisition_type`` of the platform's sessions."""
    metadata_db: str = DEFAULT_METADATA_DB
    version_code_name: str = ""
    """The ``acquisition.data_streams[*].code[*].name`` whose ``version`` is the acquisition version."""
    min_version: str | None = None
    """When set, :func:`qc_runner.discover.query_metadata_db` finds only the sessions whose ``version_code_name`` code
    version is at least this, compared as strings in the database (see ``platforms.yaml``)."""
    version_inference: str | None = None
    """``module:function`` called as ``function(session_path) -> version`` when the metadata has no version."""
    workers: int = 1
    viewer_url: str | None = None
    mounts: dict[str, str] = field(default_factory=dict)
    schedule: str | None = None
    """The nightly run (HH:MM), set from the global ``QC_RUNNER_SCHEDULE`` by
    :func:`qc_runner.config.enabled_platforms`."""
    run_args: tuple[str, ...] = ()
    query: str = DEFAULT_QUERY
    contract: str | None = None
    version_column: str | None = None
    rules: tuple[VersionRule, ...] = ()
    notifications: Notifications = Notifications()

    @property
    def cache(self) -> str:
        return self.output.rstrip("/\\") + "/cache"

    def rule_for(self, version: str | None) -> VersionRule | None:
        """The first rule matching the release part of ``version`` (``1.0.0-rc6`` matches as ``1.0.0``)."""
        release = release_of(version)
        if release is None:
            return None
        for rule in self.rules:
            if rule.versions.contains(release, prereleases=True):
                return rule
        return None

    def label(self, version: str | None) -> str:
        rule = self.rule_for(version)
        return rule.label if rule is not None else UNKNOWN

    def is_supported(self, version: str | None) -> bool:
        """Whether the pipeline reads sessions of ``version``.

        None (no version known) is supported only on a platform with a ``version_inference``: the QC child infers the
        version first and runs nothing if that is unsupported. Without one, such sessions are not run (the service
        counts them as "no version in metadata"). A string that is not a PEP 440 version (a commit hash) is never
        supported; discovery turns such strings into None. Otherwise a version is supported unless the first
        matching rule says not, or no rule matches."""
        if version is None:
            return bool(self.version_inference)
        if release_of(version) is None:
            return False
        rule = self.rule_for(version)
        return rule is None or rule.supported

    def query_function(self) -> Callable[["Platform"], list[SessionRow]]:
        return load_object(self.query)

    def read_sessions(self) -> list[SessionRow]:
        """Finds the platform's sessions through its query hook, called as ``query(platform)``."""
        return self.query_function()(self)


def release_of(version: str | None) -> str | None:
    """The release part of a version (``0.6.0-rc1`` gives ``0.6.0``), or None if it cannot be parsed."""
    if version is None:
        return None
    try:
        return Version(str(version)).base_version
    except InvalidVersion:
        return None


def minor_of(version: str | None) -> str | None:
    """``major.minor`` of a version (``0.6.0-rc1`` gives ``0.6``), or None if it cannot be parsed."""
    release = release_of(version)
    if release is None:
        return None
    parts = Version(release).release
    return f"{parts[0]}.{parts[1] if len(parts) > 1 else 0}"


def load_object(path: str) -> Any:
    """Imports ``module:attribute`` (the attribute may be dotted)."""
    module, sep, attribute = path.partition(":")
    if not sep or not module or not attribute:
        raise ConfigError(f"expected 'module:attribute', got {path!r}")
    target: Any = importlib.import_module(module)
    for name in attribute.split("."):
        target = getattr(target, name)
    return target


def _mounts(value: Any, where: str) -> dict[str, str]:
    items = [value] if isinstance(value, str) else list(value or [])
    mounts = {}
    for item in items:
        prefix, sep, folder = str(item).partition("=")
        if not sep or not prefix.startswith("s3://") or not folder:
            raise ConfigError(f"{where}.mount: expected 's3://bucket/=/local/folder', got {item!r}")
        mounts[prefix] = folder
    return mounts


def _rules(value: Any, where: str) -> tuple[VersionRule, ...]:
    rules = []
    for index, item in enumerate(value or []):
        if not isinstance(item, dict) or "versions" not in item or "label" not in item:
            raise ConfigError(f"{where}.supported_versions[{index}]: expected versions, label and supported")
        try:
            versions = SpecifierSet(str(item["versions"]))
        except InvalidSpecifier as error:
            raise ConfigError(f"{where}.supported_versions[{index}]: {error}") from error
        rules.append(VersionRule(versions, str(item["label"]), bool(item.get("supported", True))))
    return tuple(rules)


def _platform(entry: Any, index: int) -> Platform:
    where = f"platforms[{index}]"
    if not isinstance(entry, dict):
        raise ConfigError(f"{where}: expected a mapping")
    missing = [key for key in ("id", "name", "pipeline", "output") if not entry.get(key)]
    if missing:
        raise ConfigError(f"{where}: missing {', '.join(missing)}")
    notifications = entry.get("notifications") or {}
    workers = entry.get("workers", 1)
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ConfigError(f"{where}.workers: expected a positive whole number, got {workers!r}")
    platform_id = str(entry["id"])
    return Platform(
        id=platform_id,
        name=str(entry["name"]),
        pipeline=str(entry["pipeline"]),
        output=str(entry["output"]),
        session_table=str(entry["session_table"]) if entry.get("session_table") else None,
        acquisition_type=str(entry.get("acquisition_type") or ""),
        metadata_db=str(entry.get("metadata_db") or DEFAULT_METADATA_DB),
        version_code_name=str(entry.get("version_code_name") or ""),
        min_version=str(entry["min_version"]) if entry.get("min_version") else None,
        version_inference=entry.get("version_inference"),
        workers=workers,
        viewer_url=entry.get("viewer_url"),
        mounts=_mounts(entry.get("mount"), where),
        run_args=tuple(str(arg) for arg in entry.get("run_args") or ()),
        query=str(entry.get("query") or DEFAULT_QUERY),
        contract=entry.get("contract"),
        version_column=entry.get("version_column"),
        rules=_rules(entry.get("supported_versions"), where),
        notifications=Notifications(
            channel=str(notifications.get("channel", "teams")),
            name=str(notifications.get("name", "")),
            webhook_env=notifications.get("webhook_env") or f"{env_prefix(platform_id)}TEAMS_WEBHOOK",
        ),
    )


def config_path(path: str | os.PathLike | None = None) -> Path:
    """The registry file: ``path``, else ``$QC_RUNNER_PLATFORMS_FILE``, else the packaged ``platforms.yaml``."""
    return Path(path or os.environ.get(PLATFORMS_FILE_ENV) or DEFAULT_CONFIG)


def load_platforms(path: str | os.PathLike | None = None) -> dict[str, Platform]:
    """Reads the platforms config, keyed by platform id in file order.

    Raises:
        ConfigError: If the file cannot be read or an entry is invalid.
    """
    source = config_path(path)
    try:
        data = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as error:
        raise ConfigError(f"Could not read the platforms config {source}: {error}") from error
    entries = data.get("platforms") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f"{source}: expected a non-empty 'platforms' list")
    platforms: dict[str, Platform] = {}
    for index, entry in enumerate(entries):
        platform = _platform(entry, index)
        if platform.id in platforms:
            raise ConfigError(f"{source}: platform id {platform.id!r} is listed twice")
        platforms[platform.id] = platform
    return platforms


def platform_for(platforms: dict[str, Platform], pipeline: str, session_table: str | None = None) -> Platform | None:
    """The platform of a ``qc-runner run``: the one with this pipeline and session table, else the only one with
    this pipeline; None if there is none (or several and none has this session table)."""
    matches = [platform for platform in platforms.values() if platform.pipeline == pipeline]
    exact = [platform for platform in matches if platform.session_table == session_table]
    if exact:
        return exact[0]
    return matches[0] if len(matches) == 1 else None


def filter_supported(platform: Platform, rows: Iterable[SessionRow]) -> tuple[list[SessionRow], list[SessionRow]]:
    """Splits rows into those whose version the platform's pipeline reads and those it does not."""
    kept: list[SessionRow] = []
    left_out: list[SessionRow] = []
    for row in rows:
        (kept if platform.is_supported(row.version) else left_out).append(row)
    return kept, left_out
