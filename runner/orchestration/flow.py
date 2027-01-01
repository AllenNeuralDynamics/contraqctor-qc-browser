"""Run an independently packaged QC worker from a Prefect process work pool."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import urlsplit

from prefect import flow, get_run_logger

PlatformId = Literal["vr-foraging", "dynamic-foraging", "fip"]


@flow(name="platform-qc")
def run_platform(
    platform: PlatformId,
    image: str,
    raw_data_mount: str,
    output: str,
    dry_run: bool = True,
    limit: int | None = 1,
    platforms_file: str | None = None,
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
    default_registry = (
        Path(__file__).resolve().parent.parent / "examples" / "platforms.vr-foraging.yaml"
        if platform == "vr-foraging"
        else Path(__file__).resolve().parent.parent / "pipelines" / platform / "platforms.yaml"
    )
    registry = Path(platforms_file).resolve() if platforms_file else default_registry
    if not registry.is_file():
        raise ValueError("platforms_file must be a readable registry on the worker")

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
            "--mount",
            f"type=bind,source={mount},target=/mnt/aind-open-data,readonly",
            "--mount",
            f"type=bind,source={registry},target=/qc-platforms.yaml,readonly",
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
            "run",
            "--platforms",
            "/qc-platforms.yaml",
            "--platform",
            platform,
            "--output",
            output,
        ]
        if dry_run:
            command.append("--dry-run")
        if limit is not None:
            command.extend(["--limit", str(limit)])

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
