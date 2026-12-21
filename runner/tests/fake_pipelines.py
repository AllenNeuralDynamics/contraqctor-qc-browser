"""Fake QC pipelines for the subprocess tests.

``qc_runner.child`` imports these through ``QC_RUNNER_EXTRA_PIPELINES`` (``name=fake_pipelines:function``), with
this folder on ``PYTHONPATH``.
"""

import os
import subprocess
import sys
import time

# contraqctor is imported in the functions that need it, so a child running another fake pipeline stays small (the
# memory watchdog tests measure it).


def _result(status, test: str):
    from contraqctor.qc.base import Result

    return Result(status=status, result=None, test_name=test, suite_name="fake_pipelines.Suite")


def writes_results(session, output):
    """Writes two passed results and one failed result."""
    from contraqctor.qc.base import Status
    from contraqctor.qc.results import write_results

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


def allocates(session, output):
    """Starts a grandchild that idles, writes both pids to ``<session>/pids``, then holds 400 MB (touched, so it is
    resident) and hangs."""
    grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    with open(f"{session}/pids", "w") as file:
        file.write(f"{os.getpid()} {grandchild.pid}\n")
    held = b"x" * (400 * 1024 * 1024)
    time.sleep(600)
    return held


def records_oom_score_adj(session, output):
    """Copies the process's ``oom_score_adj`` to ``<session>/oom_score_adj``, then writes results."""
    with open("/proc/self/oom_score_adj") as source, open(f"{session}/oom_score_adj", "w") as target:
        target.write(source.read())
    return writes_results(session, output)


def allocates_if_marked(session, output):
    """Runs :func:`allocates` for a session folder holding an ``allocate`` file, else :func:`writes_results`."""
    if os.path.exists(f"{session}/allocate"):
        return allocates(session, output)
    return writes_results(session, output)


def hangs_unless_marked(session, output):
    """Writes results for a session folder holding a ``fast`` file, else hangs."""
    if os.path.exists(f"{session}/fast"):
        return writes_results(session, output)
    time.sleep(600)


def sleeps_then_writes(session, output):
    """Sleeps 1 s, then writes results."""
    time.sleep(1.0)
    return writes_results(session, output)


def infers_0_5_0(session):
    """A version inference that finds 0.5.0, which the example VR Foraging registry's rules mark unsupported."""
    return "0.5.0"


def infers_1_3_6(session):
    return "1.3.6"


def infers_nothing(session):
    return None


def prints_and_writes(session, output):
    print("hello from the pipeline")
    return writes_results(session, output)
