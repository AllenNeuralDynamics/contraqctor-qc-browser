"""``scripts/measure.py``: the time and peak memory summary of a run log."""

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "scripts" / "measure.py"


def test_measure_script_summary(tmp_path):
    lines = ["2026-01-02 02:00:00,000 INFO qc_runner.cli: 20 sessions pending (20 in the table, 0 already processed)."]
    for index in range(1, 21):
        lines.append(
            f"2026-01-02 02:00:{index:02d},000 INFO qc_runner.cli: s{index} passed passed=3 failed=0 warning=0 "
            f"skipped=0 error=0 seconds={index * 10}.5 peak_rss_mb={index * 100}"
        )
    lines.append(
        "2026-01-02 02:01:00,000 ERROR qc_runner.cli: s21 runner-error: stopped at 1.25 GB; its error results are "
        "not cached. seconds=300.0 peak_rss_mb=1300"
    )
    lines.append("some pipeline output seconds=nope")
    log = tmp_path / "run.log"
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = subprocess.run([sys.executable, str(SCRIPT), str(log)], capture_output=True, text=True, check=True)

    # 21 sessions: seconds 10.5, 20.5, ..., 200.5 and 300.0; peaks 100, ..., 2000 and 1300 (nearest rank).
    assert result.stdout.splitlines() == [
        "sessions: 21",
        "seconds: p50=110.5 p95=200.5 max=300.0",
        "peak_rss_mb: p50=1100 p95=1900 max=2000",
    ]


def test_measure_script_with_no_sessions(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("nothing here\n", encoding="utf-8")

    result = subprocess.run([sys.executable, str(SCRIPT), str(log)], capture_output=True, text=True)

    assert result.returncode == 1
    assert "no session lines" in result.stderr
