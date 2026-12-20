"""Summarizes the time and peak memory of the sessions of a ``qc-runner run`` log.

Usage: ``python scripts/measure.py <run log file>``

Every session's log line ends with ``seconds=<wall time> peak_rss_mb=<peak resident memory>`` (the peak of the QC
process and the processes it started, sampled every second), including the sessions stopped over the memory cap.
This prints how many sessions were measured and the p50, p95 (nearest rank) and maximum of both, to set
``QC_RUNNER_WORKER_MEMORY_GB``, the number of workers and the container's memory limit from real numbers. For
example, before a deployment, run about 20 real sessions over S3 with the built image::

    docker run --rm --device /dev/fuse --cap-add SYS_ADMIN -e AWS_... <image> \\
        run --output s3://<scratch prefix> --limit 20 --workers 1 > run.log 2>&1
    python scripts/measure.py run.log
"""

import math
import re
import sys
from pathlib import Path

_MEASURES = re.compile(r" seconds=(\d+(?:\.\d+)?) peak_rss_mb=(\d+)\s*$")


def percentile(values: list[float], percent: float) -> float:
    """The nearest-rank percentile of ``values`` (not empty)."""
    ordered = sorted(values)
    rank = max(math.ceil(percent / 100 * len(ordered)), 1)
    return ordered[rank - 1]


def measures(lines) -> tuple[list[float], list[int]]:
    """The ``seconds`` and ``peak_rss_mb`` of every session line."""
    seconds: list[float] = []
    peaks: list[int] = []
    for line in lines:
        found = _MEASURES.search(line)
        if found:
            seconds.append(float(found.group(1)))
            peaks.append(int(found.group(2)))
    return seconds, peaks


def summary(seconds: list[float], peaks: list[int]) -> list[str]:
    return [
        f"sessions: {len(seconds)}",
        "seconds: "
        + " ".join(f"{name}={percentile(seconds, p):.1f}" for name, p in (("p50", 50), ("p95", 95), ("max", 100))),
        "peak_rss_mb: "
        + " ".join(f"{name}={percentile(peaks, p):.0f}" for name, p in (("p50", 50), ("p95", 95), ("max", 100))),
    ]


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python scripts/measure.py <run log file>", file=sys.stderr)
        return 2
    with Path(argv[0]).open(encoding="utf-8", errors="replace") as log:
        seconds, peaks = measures(log)
    if not seconds:
        print(f"{argv[0]}: no session lines with seconds= and peak_rss_mb=.", file=sys.stderr)
        return 1
    print("\n".join(summary(seconds, peaks)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
