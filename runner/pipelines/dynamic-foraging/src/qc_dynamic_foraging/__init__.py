"""Adapt the upstream Dynamic Foraging QC CLI to the shared runner."""

from pathlib import Path

from aind_behavior_dynamic_foraging.data_qc import DataQcCli

from qc_runner.platforms import Platform


def platform() -> Platform:
    code = "aind-behavior-dynamic-foraging"
    return Platform(
        id="AindDynamicForaging",
        name="AindDynamicForaging",
        pipeline="dynamic_foraging",
        query="qc_runner.discover:query_metadata_db",
        query_filter={"data_description.data_level": "raw", "acquisition.data_streams.code.name": code},
        version_code_name=code,
        version_inference="aind_behavior_dynamic_foraging.data_contract:versions.infer_version",
        contract="aind_behavior_dynamic_foraging.data_contract:DynamicForagingDataset",
        package="aind-behavior-dynamic-foraging",
        mounts={"s3://aind-open-data/": "/mnt/aind-open-data"},
        output="/tmp/dynamic-foraging-qc",
    )


def run_qc(session, output) -> None:
    DataQcCli(data_path=Path(session), output_path=Path(output)).cli_cmd()
