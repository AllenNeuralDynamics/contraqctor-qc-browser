"""The ``vr_foraging`` pipeline: runs the VR Foraging QC on a session and writes the results into a folder.

aind-behavior-vr-foraging shipped this entry point itself up to 1.4 (``aind_behavior_vr_foraging.data_qc.entry``).
From 1.5 on, task packages ship no runner glue, so the runner owns it and registers it in the
``contraqctor.qc_pipelines`` group from its own ``pyproject.toml``.
"""

import logging
import os
import traceback

from contraqctor.qc.base import Result, Status
from contraqctor.qc.results import write_results
from upath import UPath

logger = logging.getLogger(__name__)

__all__ = ["run_qc"]


def _pipeline_error(exception: Exception) -> Result:
    """Returns an ``error`` result for a QC run that could not start."""
    return Result(
        status=Status.ERROR,
        result=None,
        test_name="run_qc",
        suite_name=__name__,
        message=f"The QC could not run: {type(exception).__name__}: {exception}",
        exception=exception,
        traceback=traceback.format_exc(),
    )


def run_qc(session: str | os.PathLike, output: str | os.PathLike) -> UPath:
    """Runs the VR Foraging QC on ``session`` and writes ``results.json`` and ``assets/`` into ``output``.

    The session is opened with the contract its version selects (``aind_behavior_vr_foraging.data_contract.dataset``).
    If the session cannot be opened or the QC runner cannot be built, the results file holds one ``error`` result
    (group ``"pipeline"``) with the traceback instead.

    Returns:
        The results folder (``output``).
    """
    from aind_behavior_vr_foraging.data_contract import dataset as open_session
    from aind_behavior_vr_foraging.data_qc.data_qc import make_qc_runner

    folder = UPath(output)
    try:
        dataset = open_session(session)
        runner = make_qc_runner(dataset)
    except Exception as exception:
        logger.exception("The QC of '%s' could not run.", session)
        return write_results({"pipeline": [_pipeline_error(exception)]}, folder)
    return write_results(runner.run_all(), folder, dataset=dataset)
