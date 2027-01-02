"""Run an independently packaged QC worker from a Prefect process work pool."""

import subprocess
from datetime import UTC
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import urlsplit

from prefect import flow, get_run_logger
from prefect.runtime import flow_run

TaskLogicName = Literal["AindVrForaging", "AindDynamicForaging", "AindPhysioFip"]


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
    mount = Path(raw_data_mount)
    if not mount.is_absolute() or not mount.is_dir():
        raise ValueError("raw_data_mount must be the absolute path of a mounted raw bucket on the worker")
    root = urlsplit(output)
    if root.scheme != "s3" or not root.netloc or not root.path.strip("/"):
        raise ValueError("output must be a dedicated S3 prefix")
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive")
    mounts = ["--mount", f"type=bind,source={mount},target=/mnt/aind-open-data,readonly"]
    runner_args = ["run", "--platform", platform, "--output", output, "--back-off"]
    if platforms_file:
        registry = Path(platforms_file).resolve()
        if not registry.is_file():
            raise ValueError("platforms_file must be a readable registry on the worker")
        mounts.extend(["--mount", f"type=bind,source={registry},target=/qc-platforms.yaml,readonly"])
        runner_args.extend(["--platforms", "/qc-platforms.yaml"])
    if dry_run:
        runner_args.append("--dry-run")
    if retry_session_ids:
        runner_args.append("--retry-only")
        runner_args.extend(f"--retry={session_id}" for session_id in retry_session_ids)
    elif limit is not None:
        runner_args.extend(["--limit", str(limit)])

    logger = get_run_logger()
    with TemporaryDirectory(prefix="prefect-qc-") as temporary:
        container_id = Path(temporary) / "cid"
        command = [
            "docker",
            "run",
            "--rm",
            "--init",
            "--user",
            "10001",
            "--cidfile",
            str(container_id),
            *mounts,
            "--env",
            "AWS_ACCESS_KEY_ID",
            "--env",
            "AWS_SECRET_ACCESS_KEY",
            "--env",
            "AWS_SESSION_TOKEN",
            "--env",
            "AWS_DEFAULT_REGION",
            "--entrypoint",
            "qc-runner",
            "--",
            image,
            *runner_args,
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
