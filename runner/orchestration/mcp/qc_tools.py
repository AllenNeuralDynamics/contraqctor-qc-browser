"""Query the viewer's published caches and the QC report snapshots."""

import json
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from fastmcp import FastMCP
from prefect.client.orchestration import get_client
from prefect.client.schemas.filters import ArtifactFilter, DeploymentFilter
from prefect.client.schemas.sorting import ArtifactSort
from pydantic import Field

VIEWER = "https://allenneuraldynamics.github.io/contraqctor-qc-browser/"
TIMEZONE = ZoneInfo("America/Los_Angeles")
Status = Literal["passed", "failed", "error", "warning", "has-problems"]
Limit = Annotated[int, Field(ge=1, le=500)]
PROBLEMS = ("failed", "error")


def fetch(root: str, path: str, *, allow_missing: bool = False) -> bytes | None:
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Invalid path in the QC cache manifest.")
    url = root.rstrip("/") + "/" + "/".join(quote(part, safe="") for part in parts)
    try:
        with urlopen(url, timeout=15) as response:
            return response.read()
    except HTTPError as exc:
        if allow_missing and exc.code == 404:
            return None
        raise RuntimeError(f"Could not read QC data (HTTP {exc.code}).") from None


@dataclass(frozen=True)
class Pipeline:
    id: str
    root: str

    def session_link(self, session_id: str) -> str:
        return f"{VIEWER}?{urlencode({'root': self.root, 'session': session_id})}"


def select_pipeline(platform: str) -> Pipeline:
    catalog_path = Path(os.environ.get("QC_MCP_CATALOG", Path(__file__).with_name("pipelines.json")))
    for item in json.loads(catalog_path.read_bytes()):
        if item["id"] == platform:
            return Pipeline(platform, item["root"])
    raise ValueError(f"Unknown QC pipeline {platform!r}. Use an ID from the viewer's pipeline catalog.")


COLUMNS = {
    "sessions": (
        "run_id",
        "session_id",
        "asset_name",
        "location",
        "created",
        "contract_name",
        "contract_version",
        "contraqctor_version",
        "passed",
        "failed",
        "warning",
        "skipped",
        "error",
        "subject_id",
        "session_date",
        "rig_name",
        "experimenter",
    ),
    "results": (
        "run_id",
        "session_id",
        "key",
        "group",
        "suite",
        "test",
        "stream_path",
        "instance",
        "status",
        "message",
    ),
}


@lru_cache(maxsize=6)
def read_parquet(root: str, table: str, parts: tuple[str, ...]) -> pa.Table:
    tables = []
    for part in parts:
        parquet = pq.ParquetFile(pa.BufferReader(fetch(root, part)))
        tables.append(
            parquet.read(columns=[column for column in COLUMNS[table] if column in parquet.schema_arrow.names])
        )
    return pa.concat_tables(tables, promote_options="permissive") if tables else pa.table({})


class Cache:
    def __init__(self, pipeline: Pipeline):
        self.root = pipeline.root.rstrip("/") + "/cache"
        manifest = fetch(self.root, "manifest.json", allow_missing=True)
        self.parts = json.loads(manifest)["tables"] if manifest else {}
        self.sessions = {}
        for row in self.table("sessions").to_pylist():
            previous = self.sessions.get(row["session_id"])
            if previous is None or timestamp(row.get("created")) >= timestamp(previous.get("created")):
                self.sessions[row["session_id"]] = row

    def table(self, table: str) -> pa.Table:
        return read_parquet(self.root, table, tuple(self.parts.get(table, ())))

    def results(
        self, check: str | None = None, statuses: tuple[str, ...] = (), run_id: str | None = None
    ) -> list[dict]:
        rows = self.table("results")
        if not rows.num_rows:
            return []
        if run_id is not None:
            rows = rows.filter(pc.equal(rows["run_id"], run_id))
        else:
            latest = pa.array([row["run_id"] for row in self.sessions.values()], type=rows["run_id"].type)
            rows = rows.filter(pc.is_in(rows["run_id"], value_set=latest))
        if statuses:
            rows = rows.filter(pc.is_in(rows["status"], value_set=pa.array(statuses)))
        if check is not None:
            rows = rows.filter(
                pc.or_kleene(
                    pc.or_kleene(pc.equal(rows["key"], check), pc.equal(rows["test"], check)),
                    pc.equal(pc.list_element(pc.split_pattern(rows["key"], " @ ", max_splits=1), 0), check),
                )
            )
        return rows.to_pylist()


def timestamp(value: datetime | None) -> float:
    if value is None:
        return float("-inf")
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()


def select_sessions(rows, date_from: date | None, date_to: date | None) -> list[dict]:
    if date_from and date_to and date_from > date_to:
        raise ValueError("date_from must be on or before date_to.")
    selected = []
    for row in rows:
        acquired = row.get("session_date")
        if date_from or date_to:
            if acquired is None:
                continue
            day = datetime.fromtimestamp(timestamp(acquired), TIMEZONE).date()
            if (date_from and day < date_from) or (date_to and day > date_to):
                continue
        selected.append(row)
    return sorted(selected, key=lambda row: (timestamp(row.get("session_date")), row["session_id"]), reverse=True)


def session_summary(pipeline: Pipeline, row: dict) -> dict:
    return {
        **{
            key: row.get(key)
            for key in (
                "session_id",
                "session_date",
                "subject_id",
                "rig_name",
                "experimenter",
                "asset_name",
            )
        },
        **{status: row.get(status) or 0 for status in ("passed", "failed", "warning", "skipped", "error")},
        "viewer_url": pipeline.session_link(row["session_id"]),
    }


def result_summary(row: dict) -> dict:
    fields = ("key", "group", "suite", "test", "instance", "stream_path", "status", "message")
    result = {key: row.get(key) for key in fields}
    if result["message"] and len(result["message"]) > 2000:
        result["message"] = result["message"][:2000] + "…"
    return result


def matches_status(row: dict, status: Status) -> bool:
    if status == "passed":
        return not any(row.get(key) for key in ("failed", "error", "warning"))
    if status == "has-problems":
        return any(row.get(key) for key in PROBLEMS)
    return bool(row.get(status))


def matches_value(value: str | None, wanted: str | None) -> bool:
    return wanted is None or (isinstance(value, str) and value.strip().casefold() == wanted.strip().casefold())


def report_snapshot(day: date | None = None) -> dict | None:
    keys = (
        [{"any_": [f"qc-report-data-{day}"]}]
        if day
        else [
            {"like_": "qc-report-data-%"},
            {"any_": ["qc-preview-data"]},
        ]
    )
    with get_client(sync_client=True) as client:
        for key in keys:
            items = client.read_artifacts(
                artifact_filter=ArtifactFilter(key=key), sort=ArtifactSort.CREATED_DESC, limit=1
            )
            if items:
                return items[0].data
    return None


def register_qc_tools(mcp: FastMCP) -> None:
    @mcp.tool(annotations={"readOnlyHint": True})
    def find_sessions(
        platform: str,
        subject: str | None = None,
        rig: str | None = None,
        experimenter: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        status: Status | None = None,
        check: str | None = None,
        limit: Limit = 50,
    ) -> dict:
        """Find QC'd sessions in a canonical pipeline, using the latest result per session.

        Dates are inclusive acquisition dates in America/Los_Angeles. With a check name, the
        status filter applies to that check. Accepts a test name, suite.test, or full check key.
        """
        pipeline = select_pipeline(platform)
        cache = Cache(pipeline)
        checks = None
        if check is not None:
            statuses = PROBLEMS if status == "has-problems" else (status,) if status else ()
            checks = {item["session_id"] for item in cache.results(check, statuses)}
        records = (
            row
            for session_id, row in cache.sessions.items()
            if (session_id in checks if checks is not None else status is None or matches_status(row, status))
            and matches_value(row.get("subject_id"), subject)
            and matches_value(row.get("rig_name"), rig)
            and (
                experimenter is None or any(matches_value(name, experimenter) for name in row.get("experimenter") or [])
            )
        )
        matches = select_sessions(records, date_from, date_to)
        return {
            "platform": platform,
            "sessions": [session_summary(pipeline, row) for row in matches[:limit]],
            "total": len(matches),
            "truncated": len(matches) > limit,
        }

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_session(platform: str, session_id: str, include_passed: bool = False) -> dict:
        """Read a session's latest QC, failed or warning checks, viewer link, and runner-error state."""
        pipeline = select_pipeline(platform)
        cache = Cache(pipeline)
        row = cache.sessions.get(session_id)
        if row is None:
            errors = fetch(cache.root, "runner-errors.json", allow_missing=True)
            error = json.loads(errors).get(session_id) if errors else None
            snapshot = report_snapshot()
            past = next((entry for entry in (snapshot or {}).get("pipelines", []) if entry["platform"] == platform), {})
            missing = next(
                (item for item in past.get("missing_sessions", []) if item["session_id"] == session_id), None
            )
            return {
                "platform": platform,
                "session_id": session_id,
                "qc": None,
                "runner_error": error,
                "last_report_record": missing,
            }

        rows = cache.results(run_id=row["run_id"], statuses=() if include_passed else (*PROBLEMS, "warning"))
        location = row.get("location") or row.get("asset_name")
        return {
            "platform": platform,
            "session_id": session_id,
            "qc": {
                **session_summary(pipeline, row),
                **{
                    key: row.get(key) for key in ("created", "contraqctor_version", "contract_name", "contract_version")
                },
            },
            "results_url": pipeline.root.rstrip("/") + "/" + quote(location.strip("/"), safe="/") + "/results.json"
            if location
            else None,
            "results": [result_summary(item) for item in rows[:500]],
            "results_truncated": len(rows) > 500,
        }

    @mcp.tool(annotations={"readOnlyHint": True})
    def failing_check(
        platform: str,
        check: str,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: Limit = 50,
    ) -> dict:
        """Find sessions where a check failed or errored, with per-stream messages."""
        pipeline = select_pipeline(platform)
        cache = Cache(pipeline)
        failures: dict[str, list[dict]] = {}
        for result in cache.results(check, PROBLEMS):
            failures.setdefault(result["session_id"], []).append(result_summary(result))
        records = select_sessions(
            (cache.sessions[session_id] for session_id in failures if session_id in cache.sessions), date_from, date_to
        )
        return {
            "platform": platform,
            "check": check,
            "sessions": [
                {
                    **session_summary(pipeline, row),
                    "results": failures[row["session_id"]][:100],
                    "results_truncated": len(failures[row["session_id"]]) > 100,
                }
                for row in records[:limit]
            ],
            "total": len(records),
            "truncated": len(records) > limit,
        }

    @mcp.tool(annotations={"readOnlyHint": True})
    def daily_report(report_date: date | None = None) -> dict:
        """Read the latest completed QC report, or the snapshot for a specified YYYY-MM-DD date."""
        snapshot = report_snapshot(report_date)
        if snapshot is None:
            raise ValueError("No QC report snapshot for this date. Run the Prefect Teams digest to collect one.")
        return snapshot

    @mcp.tool(annotations={"readOnlyHint": True})
    def backlog_status(platform: str | None = None) -> dict:
        """Read backlog, discovery counts, and flags from the latest published QC snapshot."""
        if platform is not None:
            select_pipeline(platform)
        snapshot = report_snapshot()
        if snapshot is None:
            raise ValueError("No QC report snapshot yet. Run the Prefect Teams digest to collect one.")
        reports = [report for report in snapshot["pipelines"] if platform is None or report["platform"] == platform]
        with get_client(sync_client=True) as client:
            deployments = (
                client.read_deployments(
                    deployment_filter=DeploymentFilter(name={"any_": [report["platform"] for report in reports]})
                )
                if reports
                else []
            )
            finders = client.read_deployments(deployment_filter=DeploymentFilter(name={"any_": ["find-sessions"]}))
        # find-sessions queues the runs of every pipeline.
        finding = any(not finder.paused and any(schedule.active for schedule in finder.schedules) for finder in finders)
        schedules = {deployment.name: finding and not deployment.paused for deployment in deployments}
        fields = ("platform", "discovered", "qc_done", "unsupported", "unsupported_versions", "backlog", "missing")
        return {
            "at": snapshot["at"],
            "preview": snapshot["preview"],
            "pipelines": [
                {
                    **{key: report[key] for key in fields},
                    "flagged": len(report["flagged_ids"]),
                    "runner_errors": report["open_runner_errors"],
                    "schedule_active": schedules.get(report["platform"]),
                }
                for report in reports
            ],
        }
