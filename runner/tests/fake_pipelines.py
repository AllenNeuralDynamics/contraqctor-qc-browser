"""Fake QC pipelines for the subprocess tests.

``qc_runner.child`` imports these through ``QC_RUNNER_EXTRA_PIPELINES`` (``name=fake_pipelines:function``), with
this folder on ``PYTHONPATH``.
"""

import subprocess
import sys
import time

from contraqctor.qc.base import Result, Status
from contraqctor.qc.results import write_results


def _result(status: Status, test: str) -> Result:
    return Result(status=status, result=None, test_name=test, suite_name="fake_pipelines.Suite")


def writes_results(session, output):
    """Writes two passed results and one failed result."""
    results = [
        _result(Status.PASSED, "a"),
        _result(Status.PASSED, "b"),
        _result(Status.FAILED, "c"),
    ]
    return write_results({"fake": results}, output)


def raises(session, output):
    raise ValueError("the fake pipeline broke")


def exits(session, output):
    sys.exit(3)


def writes_nothing(session, output):
    return None


def hangs(session, output):
    time.sleep(600)


def hangs_with_grandchild(session, output):
    """Starts a grandchild that appends a line to ``<session>/ticks`` every 0.1 s, then hangs."""
    ticks = f"{session}/ticks"
    script = f"import time\nwhile True:\n    open({ticks!r}, 'a').write('tick\\n')\n    time.sleep(0.1)\n"
    subprocess.Popen([sys.executable, "-c", script])
    time.sleep(600)


def infers_0_5_0(session):
    """A version inference that finds 0.5.0, which the packaged VR Foraging rules mark unsupported."""
    return "0.5.0"


def infers_1_3_6(session):
    return "1.3.6"


def infers_nothing(session):
    return None


def prints_and_writes(session, output):
    print("hello from the pipeline")
    return writes_results(session, output)
