"""Run an independently packaged QC worker from a Prefect process work pool."""

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from prefect import flow, get_run_logger
from prefect.artifacts import create_markdown_artifact
from prefect.client.orchestration import get_client
from prefect.client.schemas.actions import ArtifactCreate
from prefect.runtime import flow_run

TaskLogicName = Literal["AindVrForaging", "AindDynamicForaging", "AindPhysioFip"]
AWS_PROFILE_ENV = ("AWS_PROFILE", "AWS_CONFIG_FILE", "AWS_DEFAULT_REGION")
TEAMS_WEBHOOK = "QC_RUNNER_TEAMS_WEBHOOK"
# What qc-runner prints about a session: `started ID`, `ID passed ...`, `unsupported: ID ...`, and in a dry run a
# tab-separated listing.
STARTED = re.compile(r"qc_runner\.cli: started (?P<id>\S+)$")
FINISHED = re.compile(r"qc_runner\.cli: (?P<id>\S+) (?P<status>passed|failed|warning|error|runner-error)\b")
UNSUPPORTED = re.compile(r"qc_runner\.cli: (?P<status>unsupported): (?P<id>\S+) ")
LISTED = re.compile(r"^(?P<id>\S+)\t[^\t]*\t[^\t]*\t[^\t]+$")
TAGGED_SESSIONS = 5


def run_mode(parameters: dict[str, Any]) -> str:
    if parameters.get("dry_run", True):
        return "preview"
    return "retry" if parameters.get("retry_session_ids") else "ingest"


def pipeline_run_name() -> str:
    """The name until the sessions are known (see SessionLog)."""
    parameters = flow_run.parameters
    scheduled = flow_run.scheduled_start_time.astimezone(UTC)
    return f"{parameters['platform']} · {run_mode(parameters)} · {scheduled:%Y-%m-%d %H:%M:%SZ}"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def session_metadata(folder: Path) -> dict[str, str]:
    """Labels from a session's aind-data-schema files: acquisition.json (2.x) or session.json (1.x)."""
    data = _read_json(folder / "acquisition.json") or _read_json(folder / "session.json")
    people = data.get("experimenters") or data.get("experimenter_full_name") or []
    people = [person.get("name") if isinstance(person, dict) else person for person in people]
    start = data.get("acquisition_start_time") or data.get("session_start_time")
    end = data.get("acquisition_end_time") or data.get("session_end_time")
    found = {
        "Subject": data.get("subject_id"),
        "Rig": data.get("instrument_id") or data.get("rig_id"),
        "Type": data.get("acquisition_type") or data.get("session_type"),
        "Start": start,
        "Experimenters": ", ".join(str(person) for person in people if person),
        "Project": _read_json(folder / "data_description.json").get("project_name"),
    }
    try:
        began = datetime.fromisoformat(start)
        found["Start"] = f"{began:%Y-%m-%d %H:%M}"
        found["Minutes"] = str(round((datetime.fromisoformat(end) - began).total_seconds() / 60))
    except (TypeError, ValueError):
        pass
    return {key: str(value) for key, value in found.items() if value}


class SessionLog:
    """Follows a pass through the runner's output, and shows its sessions on the flow run: in its name, in its tags
    (subject and rig), and in an artifact with their metadata. It only describes the run, so it never fails it."""

    def __init__(self, platform: str, mode: str, raw_data: Path, output: str):
        self.title = f"{platform} · {mode}"
        self.key = f"qc-sessions-{platform.lower()}" + ("-preview" if mode == "preview" else "")
        self.raw_data = raw_data
        self.output = output
        self.status: dict[str, str] = {}

    def __call__(self, line: str) -> None:
        if match := STARTED.search(line):
            self.status[match["id"]] = "running"
            self.rename()
        elif match := FINISHED.search(line) or UNSUPPORTED.search(line):
            if match["id"] in self.status:
                self.status[match["id"]] = match["status"]
        elif match := LISTED.match(line):
            self.status[match["id"]] = "pending"

    def name(self) -> str:
        sessions = list(self.status)
        if not sessions:
            return f"{self.title} · no sessions"
        return f"{self.title} · {sessions[0]}" + (f" +{len(sessions) - 1}" if len(sessions) > 1 else "")

    def rename(self, tags: set[str] | None = None) -> None:
        try:
            with get_client(sync_client=True) as client:
                if tags:
                    client.update_flow_run(flow_run.id, name=self.name(), tags=sorted({*flow_run.tags, *tags}))
                else:
                    client.update_flow_run(flow_run.id, name=self.name())
        except Exception:
            get_run_logger().warning("Could not name the run after its sessions.", exc_info=True)

    def table(self, metadata: dict[str, dict[str, str]]) -> str:
        columns = ["Subject", "Rig", "Type", "Start", "Minutes", "Experimenters", "Project"]
        columns = [column for column in columns if any(column in found for found in metadata.values())]
        rows = [["Session", "QC", *columns], ["---"] * (len(columns) + 2)]
        for session, status in self.status.items():
            cells = [metadata[session].get(column, "").replace("|", "/") for column in columns]
            rows.append([self.link(session), status, *cells])
        return "\n".join("| " + " | ".join(row) + " |" for row in rows)

    def link(self, session: str) -> str:
        viewer, root = os.environ.get("QC_RUNNER_VIEWER_URL"), urlsplit(self.output)
        if not viewer or self.status[session] not in ("passed", "failed", "warning", "error"):
            return session
        data = f"https://{root.netloc}.s3.amazonaws.com/{root.path.strip('/')}/"
        return f"[{session}]({viewer}?root={quote(data, safe='')}&session={quote(session, safe='')})"

    def publish(self) -> None:
        try:
            if not self.status:
                return self.rename()
            metadata = {session: session_metadata(self.raw_data / session) for session in self.status}
            tags = {
                f"{key.lower()}:{found[key]}"
                for found in metadata.values()
                for key in ("Subject", "Rig")
                if key in found and len(metadata) <= TAGGED_SESSIONS
            }
            self.rename(tags)
            create_markdown_artifact(markdown=self.table(metadata), key=self.key, description=self.name())
        except Exception:
            get_run_logger().warning("Could not publish the run's sessions.", exc_info=True)


@flow(name="platform-qc", flow_run_name=pipeline_run_name)
def run_platform(
    platform: TaskLogicName,
    image: str,
    raw_data_mount: str,
    output: str,
    dry_run: bool = True,
    limit: int | None = 1,
    platforms_file: str | None = None,
    retry_session_ids: list[str] | None = None,
) -> None:
    """Run a single pipeline pass in its pinned container."""
    mounts = [raw_mount(raw_data_mount), *aws_mounts()]
    root = urlsplit(output)
    if root.scheme != "s3" or not root.netloc or not root.path.strip("/"):
        raise ValueError("output must be a dedicated S3 prefix")
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive")
    runner_args = ["run", "--platform", platform, "--output", output, "--back-off"]
    if platforms_file:
        registry = Path(platforms_file).resolve()
        if not registry.is_file():
            raise ValueError("platforms_file must be a readable registry on the worker")
        mounts.append(bind(registry, "/qc-platforms.yaml", readonly=True))
        runner_args.extend(["--platforms", "/qc-platforms.yaml"])
    if dry_run:
        runner_args.append("--dry-run")
    if retry_session_ids:
        runner_args.append("--retry-only")
        runner_args.extend(f"--retry={session_id}" for session_id in retry_session_ids)
    elif limit is not None:
        runner_args.extend(["--limit", str(limit)])

    sessions = SessionLog(platform, run_mode(flow_run.parameters), Path(raw_data_mount), output)
    try:
        run_image(image, "qc-runner", runner_args, mounts=mounts, on_line=sessions)
    finally:
        sessions.publish()


vr_foraging = run_platform.with_options(name="AindVrForaging")
dynamic_foraging = run_platform.with_options(name="AindDynamicForaging")
physio_fip = run_platform.with_options(name="AindPhysioFip")


def bind(source: str | Path, destination: str, *, readonly: bool = False) -> str:
    path = Path(source)
    if not path.is_absolute() or not path.exists():
        raise ValueError(f"The bind source for {destination} must be an existing absolute path on the worker.")
    return f"type=bind,source={path},target={destination}" + (",readonly" if readonly else "")


def raw_mount(source: str) -> str:
    if not Path(source).is_dir():
        raise ValueError("raw_data_mount must be the absolute path of a mounted raw bucket on the worker")
    return bind(source, "/mnt/aind-open-data", readonly=True)


def aws_mounts() -> list[str]:
    """Make the worker's profile and credential helper available to sibling containers."""
    config = os.environ.get("AWS_CONFIG_FILE")
    if not config:
        return []
    path = Path(config)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("AWS_CONFIG_FILE must be an existing absolute path on the worker.")
    return [bind(path.parent, str(path.parent), readonly=True)]


def run_image(
    image: str,
    entrypoint: str,
    args: list[str],
    *,
    mounts: list[str],
    user: str = "10001",
    environment: tuple[str, ...] = AWS_PROFILE_ENV,
    on_line: Callable[[str], None] | None = None,
) -> None:
    logger = get_run_logger()
    resources = []
    for name, option in (("QC_CONTAINER_MEMORY", "--memory"), ("QC_CONTAINER_CPUS", "--cpus")):
        if value := os.environ.get(name):
            resources.extend((option, value))
    with TemporaryDirectory(prefix="prefect-qc-") as temporary:
        container_id = Path(temporary) / "cid"
        command = [
            "docker",
            "run",
            "--rm",
            "--init",
            "--user",
            user,
            "--cidfile",
            str(container_id),
            *resources,
            *(item for mount in mounts for item in ("--mount", mount)),
            *(item for variable in environment for item in ("--env", variable)),
            "--entrypoint",
            entrypoint,
            "--",
            image,
            *args,
        ]

        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace"
        ) as process:
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    logger.info("%s", line.rstrip())
                    if on_line is not None:
                        on_line(line.rstrip())
                if process.wait():
                    raise subprocess.CalledProcessError(process.returncode, command)
            finally:
                if process.poll() is None:
                    if container_id.is_file():
                        subprocess.run(["docker", "stop", container_id.read_text().strip()], check=False)
                    else:
                        process.terminate()


@dataclass
class ReportPipeline:
    platform: TaskLogicName
    image: str
    output: str
    platforms_file: str | None = None


def publish_qc_status(reports: list[Path], at: str, *, dry_run: bool) -> None:
    title = "QC status preview" if dry_run else "QC status by pipeline"
    rows = [
        f"# {title}",
        f"Snapshot for {at}. QC and error counts cover the reporting period.",
        "",
        "| Pipeline | QC'd | Failed QC | Runner errors | Flagged | Missing after 24h | Backlog |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    entries = [json.loads(path.read_bytes()) for path in reports]
    for entry in entries:
        report = entry["report"]
        platform = report["platform"]
        pipeline = f"[{platform}](<{entry['viewer']}>)" if entry["viewer"] else platform
        rows.append(
            f"| {pipeline} | {report['qc_since_previous']:,} | {len(report['failed_ids']):,} | "
            f"{len(report['runner_error_ids']):,} | {len(report['flagged_ids']):,} | "
            f"{report['missing']:,} | {report['backlog']:,} |"
        )

    if endpoint := os.environ.get("QC_PREFECT_MCP_ENDPOINT"):
        rows.extend(["", "## Prefect MCP", f"Connect a Streamable HTTP client to `{endpoint}` over the SSH tunnel."])

    create_markdown_artifact(
        markdown="\n".join(rows),
        key="qc-status-preview" if dry_run else "qc-status",
        description=title,
    )

    day = datetime.fromisoformat(at).date()
    with get_client(sync_client=True) as client:
        client.create_artifact(
            ArtifactCreate(
                key="qc-preview-data" if dry_run else f"qc-report-data-{day}",
                type="result",
                description="Structured QC snapshot for MCP",
                flow_run_id=flow_run.id,
                data={
                    "at": at,
                    "preview": dry_run,
                    "pipelines": [dict(entry["report"], viewer_url=entry["viewer"]) for entry in entries],
                },
            )
        )


@flow(name="qc-teams-report", retries=1, retry_delay_seconds=3600)
def run_teams_report(
    pipelines: list[ReportPipeline],
    raw_data_mount: str,
    dry_run: bool = True,
    timezone: str = "America/Los_Angeles",
) -> None:
    """Collect each pipeline's report in its own environment and post one combined digest."""
    if not pipelines or len({pipeline.platform for pipeline in pipelines}) != len(pipelines):
        raise ValueError("Configure each pipeline once in the Teams report.")
    if not dry_run and not os.environ.get(TEAMS_WEBHOOK):
        raise ValueError(f"Set {TEAMS_WEBHOOK} in the worker environment before enabling Teams delivery.")
    state_dir = os.environ.get("QC_REPORT_STATE_DIR")
    if not state_dir or not Path(state_dir).is_dir():
        raise ValueError("Set QC_REPORT_STATE_DIR to a persistent, writable directory on the worker.")
    raw = raw_mount(raw_data_mount)
    at = flow_run.scheduled_start_time.astimezone(ZoneInfo(timezone)).isoformat()
    common = ["--state-dir", "/report-state", "--at", at]
    module = ["-m", "qc_runner.reporting.digest"]
    user = f"{os.getuid()}:{os.getgid()}"
    with TemporaryDirectory(prefix="qc-teams-report-", dir=state_dir) as work:
        state = bind(state_dir, "/report-state")
        scratch = bind(work, "/report-work")
        reports = []
        for pipeline in pipelines:
            report = f"/report-work/{pipeline.platform}.json"
            args = [
                *module,
                "collect",
                *common,
                "--platform",
                pipeline.platform,
                "--output",
                pipeline.output,
                "--report-file",
                report,
            ]
            mounts = [state, scratch, raw, *aws_mounts()]
            if pipeline.platforms_file:
                registry = Path(pipeline.platforms_file).resolve()
                if not registry.is_file():
                    raise ValueError("platforms_file must be a readable registry on the worker")
                mounts.append(bind(registry, "/qc-platforms.yaml", readonly=True))
                args.extend(["--platforms", "/qc-platforms.yaml"])
            run_image(
                pipeline.image,
                "python",
                args,
                mounts=mounts,
                user=user,
                environment=(*AWS_PROFILE_ENV, "HOME=/tmp", "QC_RUNNER_VIEWER_URL"),
            )
            reports.append(report)

        try:
            publish_qc_status([Path(work) / Path(report).name for report in reports], at, dry_run=dry_run)
        except Exception:
            get_run_logger().warning("Could not publish the QC status artifact.", exc_info=True)

        preview = ["--dry-run"] if dry_run else []
        run_image(
            pipelines[0].image,
            "python",
            [*module, "send", *common, *preview, *reports],
            mounts=[state, bind(work, "/report-work", readonly=True)],
            user=user,
            environment=("HOME=/tmp",) if dry_run else ("HOME=/tmp", TEAMS_WEBHOOK),
        )
