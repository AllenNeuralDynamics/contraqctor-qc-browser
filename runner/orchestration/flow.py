"""Run an independently packaged QC worker from a Prefect process work pool."""

import json
import os
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from prefect import flow, get_run_logger
from prefect.artifacts import create_markdown_artifact
from prefect.client.orchestration import get_client
from prefect.client.schemas.actions import ArtifactCreate
from prefect.runtime import flow_run

TaskLogicName = Literal["AindVrForaging", "AindDynamicForaging", "AindPhysioFip"]
AWS_PROFILE_ENV = ("AWS_PROFILE", "AWS_CONFIG_FILE", "AWS_DEFAULT_REGION")
TEAMS_WEBHOOK = "QC_RUNNER_TEAMS_WEBHOOK"


def pipeline_run_name() -> str:
    parameters = flow_run.parameters
    if parameters.get("dry_run", True):
        mode = "preview"
    else:
        mode = "retry" if parameters.get("retry_session_ids") else "ingest"
    scheduled = flow_run.scheduled_start_time.astimezone(UTC)
    return f"{parameters['platform']} · {mode} · {scheduled:%Y-%m-%d %H:%M:%SZ}"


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

    run_image(image, "qc-runner", runner_args, mounts=mounts)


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
