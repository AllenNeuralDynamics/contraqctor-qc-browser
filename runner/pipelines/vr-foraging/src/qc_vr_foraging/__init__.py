"""Adapt the VR Foraging QC suite to the shared runner."""

from aind_behavior_vr_foraging.data_contract import dataset as open_session
from aind_behavior_vr_foraging.data_qc.data_qc import make_qc_runner
from contraqctor.qc.results import write_results


def run_qc(session, output):
    dataset = open_session(session)
    return write_results(make_qc_runner(dataset).run_all(), output, dataset=dataset)
