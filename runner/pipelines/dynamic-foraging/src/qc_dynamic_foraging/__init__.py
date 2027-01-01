"""Adapt the upstream Dynamic Foraging QC CLI to the shared runner."""

from pathlib import Path

from aind_behavior_dynamic_foraging.data_qc import DataQcCli


def run_qc(session, output) -> None:
    DataQcCli(data_path=Path(session), output_path=Path(output)).cli_cmd()
