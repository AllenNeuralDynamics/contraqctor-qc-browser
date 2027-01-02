"""Run an independently packaged QC worker from a Prefect process work pool."""

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from prefect import flow, get_run_logger
from prefect.artifacts import create_markdown_artifact
from prefect.client.orchestration import get_client
from prefect.client.schemas.actions import ArtifactCreate
from prefect.client.schemas.filters import FlowRunFilter
from prefect.client.schemas.objects import State, StateType
from prefect.runtime import flow_run
from prefect.states import Completed, Scheduled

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
# What a finished run is called, worst first. Prefect's own Failed state is left for jobs that crash.
OUTCOMES = {
    "runner-error": "Runner error",
    "error": "QC error",
    "failed": "QC failed",
    "warning": "QC warning",
    "unsupported": "Unsupported",
    "passed": "QC passed",
}
# A run still "running" after this long is a leftover of a stopped worker (the runner's own lock expires then too).
STALE_RUN = timedelta(hours=6)


def run_mode(parameters: dict[str, Any]) -> str:
    if parameters.get("dry_run", True):
        return "preview"
    return "retry" if parameters.get("retry_session_ids") else "ingest"


def name_prefix(mode: str) -> str:
    """Ordinary ingests need no label, and Prefect already shows the platform as the flow's name."""
    return "" if mode == "ingest" else f"{mode} · "


def name_sessions(sessions: list[str]) -> str:
    return sessions[0] + (f" +{len(sessions) - 1}" if len(sessions) > 1 else "")


def pipeline_run_name() -> str:
    """The name until the sessions are known (see SessionLog)."""
    parameters = flow_run.parameters
    if sessions := parameters.get("session_ids"):
        return name_prefix(run_mode(parameters)) + name_sessions(sessions)
    scheduled = flow_run.scheduled_start_time.astimezone(UTC)
    return f"{name_prefix(run_mode(parameters))}{scheduled:%Y-%m-%d %H:%M:%SZ}"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def session_metadata(folder: Path) -> dict[str, str]:
    """Subject, rig, date and experimenters from the session and rig models that the data contracts load: the
    ``*_output.json`` files of the acquisition's Logs folder, else ``*_input.json``."""
    for logs in (folder / "behavior" / "Logs", *sorted(folder.glob("fib/fip_*/Logs"))):
        session, rig = (
            _read_json(logs / f"{model}_output.json") or _read_json(logs / f"{model}_input.json")
            for model in ("session", "rig")
        )
        if session:
            found = {
                "Subject": session.get("subject"),
                "Rig": rig.get("rig_name"),
                "Date": str(session.get("date") or "")[:16].replace("T", " "),
                "Experimenters": ", ".join(str(person) for person in session.get("experimenter") or []),
            }
            return {key: str(value) for key, value in found.items() if value}
    return {}


def session_tags(metadata: dict[str, str]) -> set[str]:
    return {f"{key.lower()}:{metadata[key]}" for key in ("Subject", "Rig") if key in metadata}


class SessionLog:
    """Follows a pass through the runner's output, and shows its sessions on the flow run: in its name, in its tags
    (subject, rig and QC outcome), and in an artifact with their metadata. It only describes the run, so it never
    fails it."""

    def __init__(self, platform: str, mode: str, raw_data: Path, output: str, requested: list[str]):
        self.requested = requested
        self.prefix = name_prefix(mode)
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
        sessions = list(self.status) or self.requested
        return self.prefix + (name_sessions(sessions) if sessions else "no sessions")

    def outcome(self) -> str | None:
        """The worst QC outcome of the sessions."""
        return next((status for status in OUTCOMES if status in self.status.values()), None)

    def final_state(self) -> State | None:
        if outcome := self.outcome():
            return Completed(name=OUTCOMES[outcome])
        return None if self.status else Completed(name="Nothing to do")

    def rename(self, tags: set[str] | None = None) -> None:
        try:
            with get_client(sync_client=True) as client:
                if tags:
                    # A run retried from the UI still has the tag of its first outcome.
                    kept = {tag for tag in flow_run.tags if not tag.startswith("qc:")}
                    client.update_flow_run(flow_run.id, name=self.name(), tags=sorted({*kept, *tags}))
                else:
                    client.update_flow_run(flow_run.id, name=self.name())
        except Exception:
            get_run_logger().warning("Could not name the run after its sessions.", exc_info=True)

    def table(self, metadata: dict[str, dict[str, str]]) -> str:
        columns = ["Subject", "Rig", "Date", "Experimenters"]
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
            tags = set()
            if len(metadata) <= TAGGED_SESSIONS:
                tags.update(*map(session_tags, metadata.values()))
            if outcome := self.outcome():
                tags.add(f"qc:{outcome}")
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
    session_ids: list[str] | None = None,
) -> State | None:
    """Run a single pipeline pass in its pinned container.

    ``session_ids`` are run if they still need QC (what ``find_sessions`` queues); ``retry_session_ids`` are run anyway.
    """
    if session_ids and retry_session_ids:
        raise ValueError("Set session_ids or retry_session_ids, not both")
    if session_ids and flow_run.run_count > 1:
        # Somebody pressed Retry on the run.
        session_ids, retry_session_ids = None, session_ids
    mounts = [raw_mount(raw_data_mount), *aws_mounts()]
    root = urlsplit(output)
    if root.scheme != "s3" or not root.netloc or not root.path.strip("/"):
        raise ValueError("output must be a dedicated S3 prefix")
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive")
    runner_args = ["run", "--platform", platform, "--output", output, "--back-off"]
    runner_args.extend(registry_args(platforms_file, mounts))
    if dry_run:
        runner_args.append("--dry-run")
    if retry_session_ids:
        runner_args.append("--retry-only")
        runner_args.extend(f"--retry={session_id}" for session_id in retry_session_ids)
    elif session_ids:
        runner_args.extend(f"--only={session_id}" for session_id in session_ids)
    elif limit is not None:
        runner_args.extend(["--limit", str(limit)])

    sessions = SessionLog(
        platform, run_mode(flow_run.parameters), Path(raw_data_mount), output, session_ids or retry_session_ids or []
    )
    try:
        run_image(image, "qc-runner", runner_args, mounts=mounts, on_line=sessions)
    finally:
        sessions.publish()
    return sessions.final_state()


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


def registry_args(platforms_file: str | None, mounts: list[str]) -> list[str]:
    """The option that selects a pipeline's own registry, whose mount is added to ``mounts``."""
    if not platforms_file:
        return []
    registry = Path(platforms_file).resolve()
    if not registry.is_file():
        raise ValueError("platforms_file must be a readable registry on the worker")
    mounts.append(bind(registry, "/qc-platforms.yaml", readonly=True))
    return ["--platforms", "/qc-platforms.yaml"]


def pending_sessions(pipeline: ReportPipeline, raw_data_mount: str, limit: int) -> list[str]:
    """The newest sessions that need QC, without those held back after runner errors."""
    found: list[str] = []
    mounts = [raw_mount(raw_data_mount), *aws_mounts()]
    args = ["run", "--platform", pipeline.platform, "--output", pipeline.output, "--back-off", "--dry-run"]
    args += ["--limit", str(limit), *registry_args(pipeline.platforms_file, mounts)]

    def collect(line: str) -> None:
        if match := LISTED.match(line):
            found.append(match["id"])

    run_image(pipeline.image, "qc-runner", args, mounts=mounts, on_line=collect)
    return found


def queue_sessions(platform: str, sessions: list[str], raw_data: Path) -> int:
    """Create a run of the platform's deployment for each session that has none waiting or running."""
    waiting = [StateType.SCHEDULED, StateType.PENDING, StateType.RUNNING]
    with get_client(sync_client=True) as client:
        deployment = client.read_deployment_by_name(f"{platform}/{platform}")
        active = client.read_flow_runs(
            flow_run_filter=FlowRunFilter(deployment_id={"any_": [deployment.id]}, state={"type": {"any_": waiting}}),
            limit=200,
        )
        now = datetime.now(UTC)
        taken = {
            session
            for run in active
            if run.start_time is None or now - run.start_time < STALE_RUN
            for key in ("session_ids", "retry_session_ids")
            for session in run.parameters.get(key) or []
        }
        new = [session for session in sessions if session not in taken]
        for position, session in enumerate(new):
            client.create_flow_run_from_deployment(
                deployment.id,
                name=session,
                parameters={"session_ids": [session]},
                tags=session_tags(session_metadata(raw_data / session)),
                # The worker takes the earliest first. Prefect would call a waiting run Late if it were "Scheduled".
                state=Scheduled(name="Queued", scheduled_time=now + timedelta(milliseconds=position)),
            )
    return len(new)


@flow(name="find-sessions")
def find_sessions(
    pipelines: list[ReportPipeline], raw_data_mount: str, dry_run: bool = True, limit: int = 10
) -> State | None:
    """Queue a run for each of the newest ``limit`` sessions per pipeline that need QC."""
    logger = get_run_logger()
    queued, failed = 0, []
    for pipeline in pipelines:
        try:
            sessions = pending_sessions(pipeline, raw_data_mount, limit)
            if dry_run:
                logger.info("%s: would queue %s", pipeline.platform, ", ".join(sessions) or "nothing")
            else:
                new = queue_sessions(pipeline.platform, sessions, Path(raw_data_mount))
                logger.info("%s: queued %d of %d pending sessions.", pipeline.platform, new, len(sessions))
                queued += new
        except Exception:
            # The other pipelines still get their sessions.
            logger.exception("Could not queue the sessions of %s.", pipeline.platform)
            failed.append(pipeline.platform)
    if failed:
        raise RuntimeError(f"Could not queue the sessions of {', '.join(failed)}; see the log.")
    return None if dry_run else Completed(name=f"Queued {queued}")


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
            args.extend(registry_args(pipeline.platforms_file, mounts))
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
