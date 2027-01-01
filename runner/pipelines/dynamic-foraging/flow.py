"""Run one Dynamic Foraging QC pass under Prefect."""

import subprocess
import sys
from pathlib import Path

from prefect import flow, get_run_logger


@flow(name="dynamic-foraging-qc")
def run_dynamic_foraging(output: str, dry_run: bool = True, limit: int | None = 1) -> None:
    """Discover sessions and publish a batch of QC results to its own results root."""
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive")
    if not output.strip():
        raise ValueError("output must be a Dynamic Foraging results root")

    command = [
        sys.executable,
        "-m",
        "qc_runner.cli",
        "run",
        "--platforms",
        str(Path(__file__).with_name("platforms.yaml")),
        "--platform",
        "dynamic-foraging",
        "--output",
        output,
    ]
    if dry_run:
        command.append("--dry-run")
    if limit is not None:
        command.extend(["--limit", str(limit)])

    logger = get_run_logger()
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace"
    ) as process:
        assert process.stdout is not None
        for line in process.stdout:
            logger.info("%s", line.rstrip())
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, command)
