"""The platform registry: how each platform's sessions are found, which pipeline and contract read them, and which
acquisition versions its pipeline reads.

An installed pipeline can supply its own defaults for ``qc-runner run --platform``. A YAML registry named by
``--platforms`` or ``QC_RUNNER_PLATFORMS_FILE`` overrides those defaults.
Environment overrides are defined in :mod:`qc_runner.config`.
The runner and Teams report share :func:`filter_supported` to identify eligible sessions.
"""

import importlib
import importlib.metadata
import json
import logging
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from qc_runner.discover import SessionRow

logger = logging.getLogger(__name__)

PLATFORMS_FILE_ENV = "QC_RUNNER_PLATFORMS_FILE"
PLATFORM_DEFAULTS_GROUP = "contraqctor.qc_platforms"
DEFAULT_QUERY = "qc_runner.discover:read_session_table"
DEFAULT_METADATA_DB = "metadata_index_v2"


class ConfigError(ValueError):
    """The platforms config or the environment configuration cannot be read or is invalid."""


@dataclass(frozen=True)
class VersionRule:
    """One ``supported_versions`` rule: the versions it matches and whether they run."""

    versions: SpecifierSet
    supported: bool


@dataclass(frozen=True)
class Platform:
    id: str
    pipeline: str
    output: str
    session_table: str | None = None
    query_filter: dict[str, Any] | None = field(default=None, repr=False)
    """The metadata-DB filter :func:`qc_runner.discover.query_metadata_db` passes verbatim (``QC_RUNNER_QUERY``
    replaces the registry's); the runner adds the projection, the sort and the paging."""
    metadata_db: str = DEFAULT_METADATA_DB
    version_code_name: str = ""
    """The ``acquisition.data_streams[*].code[*].name`` whose ``version`` is the acquisition version."""
    version_inference: str | None = None
    """``module:function`` called as ``function(session_path) -> version`` when the metadata has no version."""
    workers: int = 1
    viewer_url: str | None = None
    mounts: dict[str, str] = field(default_factory=dict)
    query: str = DEFAULT_QUERY
    contract: str | None = None
    version_column: str | None = None
    rules: tuple[VersionRule, ...] = ()
    package: str | None = None
    """Installed distribution providing the platform's QC implementation."""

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

    def is_supported(self, version: str | None) -> bool:
        """Whether the pipeline reads sessions of ``version``.

        Unknown versions require a ``version_inference`` hook. Discovery treats a non-PEP 440 value such
        as a commit hash as unknown. A known version is supported unless its first matching rule excludes it.
        """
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
        if not isinstance(item, dict) or "versions" not in item or item.keys() - {"versions", "supported"}:
            raise ConfigError(f"{where}.supported_versions[{index}]: expected a rule with versions")
        try:
            versions = SpecifierSet(str(item["versions"]))
        except InvalidSpecifier as error:
            raise ConfigError(f"{where}.supported_versions[{index}]: {error}") from error
        rules.append(VersionRule(versions, bool(item.get("supported", True))))
    return tuple(rules)


def _query_filter(value: Any, where: str) -> dict[str, Any] | None:
    """A mapping, or a JSON object as a string (so the filter can be written as the database takes it)."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise ConfigError(
                f"{where}.query_filter: not valid JSON: {error.msg} at line {error.lineno} column {error.colno}"
            ) from None
    if not isinstance(value, dict):
        raise ConfigError(f"{where}.query_filter: expected a JSON object (a mapping)")
    return value


def _platform(entry: Any, index: int) -> Platform:
    where = f"platforms[{index}]"
    if not isinstance(entry, dict):
        raise ConfigError(f"{where}: expected a mapping")
    keys = {item.name for item in fields(Platform)} - {"mounts", "rules"} | {"mount", "supported_versions"}
    unknown = entry.keys() - keys
    if unknown:
        raise ConfigError(f"{where}: unknown settings: {', '.join(sorted(map(str, unknown)))}")
    missing = [key for key in ("id", "pipeline", "output") if not entry.get(key)]
    if missing:
        raise ConfigError(f"{where}: missing {', '.join(missing)}")
    workers = entry.get("workers", 1)
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ConfigError(f"{where}.workers: expected a positive whole number, got {workers!r}")
    platform_id = str(entry["id"])
    return Platform(
        id=platform_id,
        pipeline=str(entry["pipeline"]),
        output=str(entry["output"]),
        session_table=str(entry["session_table"]) if entry.get("session_table") else None,
        query_filter=_query_filter(entry.get("query_filter"), where),
        metadata_db=str(entry.get("metadata_db") or DEFAULT_METADATA_DB),
        version_code_name=str(entry.get("version_code_name") or ""),
        version_inference=entry.get("version_inference"),
        workers=workers,
        viewer_url=entry.get("viewer_url"),
        mounts=_mounts(entry.get("mount"), where),
        query=str(entry.get("query") or DEFAULT_QUERY),
        contract=entry.get("contract"),
        package=entry.get("package"),
        version_column=entry.get("version_column"),
        rules=_rules(entry.get("supported_versions"), where),
    )


def config_path(path: str | os.PathLike | None = None) -> Path:
    """The registry file: ``path``, else ``$QC_RUNNER_PLATFORMS_FILE``.

    Raises:
        ConfigError: If neither is set (no registry is packaged).
    """
    chosen = path or os.environ.get(PLATFORMS_FILE_ENV)
    if not chosen:
        raise ConfigError(
            f"No platform registry: set {PLATFORMS_FILE_ENV} or pass --platforms "
            "(example: runner/examples/platforms.vr-foraging.yaml)."
        )
    return Path(chosen)


def load_platforms(path: str | os.PathLike | None = None, *, platform_id: str | None = None) -> dict[str, Platform]:
    """Read a YAML registry or the installed defaults for an explicitly selected platform.

    Raises:
        ConfigError: If the file cannot be read or an entry is invalid.
    """
    if platform_id and not (path or os.environ.get(PLATFORMS_FILE_ENV)):
        entries = importlib.metadata.entry_points(group=PLATFORM_DEFAULTS_GROUP, name=platform_id)
        if not entries:
            raise ConfigError(
                f"No installed defaults for platform {platform_id!r}: install its pipeline or pass --platforms"
            )
        if len(entries) > 1:
            raise ConfigError(f"Multiple packages provide defaults for platform {platform_id!r}")
        entry = next(iter(entries))
        try:
            platform = entry.load()()
            if not isinstance(platform, Platform) or platform.id != platform_id:
                raise ValueError("expected a Platform with the same id as the entry point")
        except Exception as error:
            raise ConfigError(f"Could not load defaults for platform {platform_id!r}: {error}") from error
        return {platform.id: platform}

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
