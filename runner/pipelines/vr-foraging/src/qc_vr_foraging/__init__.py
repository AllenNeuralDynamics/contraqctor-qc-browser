"""Adapt the VR Foraging QC suite to the shared runner."""

from aind_behavior_vr_foraging.data_contract import dataset as open_session
from aind_behavior_vr_foraging.data_qc.data_qc import make_qc_runner
from contraqctor.qc.results import write_results
from packaging.specifiers import SpecifierSet

from qc_runner.platforms import Notifications, Platform, VersionRule


def platform() -> Platform:
    code = "aind-behavior-vr-foraging"
    return Platform(
        id="AindVrForaging",
        name="AindVrForaging",
        pipeline="vr_foraging",
        query="qc_runner.discover:query_metadata_db",
        query_filter={
            "data_description.data_level": "raw",
            "acquisition.acquisition_type": "AindVrForaging",
            "acquisition.data_streams.code": {
                "$elemMatch": {"name": code, "version": {"$gte": "1.0.0", "$regex": r"\."}}
            },
        },
        version_code_name=code,
        contract="aind_behavior_vr_foraging.data_contract.v1:VrForagingDataset",
        package="aind-behavior-vr-foraging",
        mounts={"s3://aind-open-data/": "/mnt/aind-open-data"},
        output="/tmp/vr-foraging-qc",
        rules=(
            VersionRule(SpecifierSet(">=1.0"), "Yes", True),
            VersionRule(SpecifierSet("<1.0"), "No (before 1.0)", False),
        ),
        notifications=Notifications(name="#vr-foraging-qc"),
    )


def run_qc(session, output):
    dataset = open_session(session)
    return write_results(make_qc_runner(dataset).run_all(), output, dataset=dataset)
