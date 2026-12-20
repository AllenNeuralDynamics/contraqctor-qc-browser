"""``qc-runner-service``: serves the runner's status page, runs a pass every ``QC_RUNNER_INTERVAL_MINUTES`` and sends
the daily report on the days with new problems.

It binds to 127.0.0.1 unless ``--host`` says otherwise. It has no login, so it must only be reachable from the
internal network.
"""

import argparse
import datetime
import logging
import os
import sys
from pathlib import Path

DATA_ENV = "QC_RUNNER_SERVICE_DATA"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qc-runner-service", description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--platforms", type=Path, help="platform registry (default: $QC_RUNNER_PLATFORMS_FILE or the packaged one)"
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get(DATA_ENV, "qc-runner-service")),
        help=f"folder of the state file and run logs (default: ${DATA_ENV} or ./qc-runner-service)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="address to bind (default 127.0.0.1; 0.0.0.0 for all)")
    parser.add_argument("--port", type=int, default=8080, help="port (default 8080)")
    parser.add_argument("--dry-run", action="store_true", help="add --dry-run to every run (nothing is processed)")
    parser.add_argument("--no-scheduler", action="store_true", help="start no automatic pass and send no daily report")
    parser.add_argument(
        "--stats-ttl", type=float, default=5.0, metavar="MINUTES", help="how long backlog and version stats are kept"
    )
    parser.add_argument(
        "--public-url",
        help="URL of this service with its base path, for the daily report links (default: $QC_RUNNER_PUBLIC_URL)",
    )
    parser.add_argument("--browser-url", help="URL of the QC browser, linked from the header")
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="NAME",
        help="a host name the service answers to (repeatable); 127.0.0.1, localhost and the --public-url host always",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Some HTTP clients log request URLs at DEBUG; keep them quiet so a webhook URL can never reach the log.
    for name in ("urllib3", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # Reading the session table logs every row it drops at INFO; the service reads it every few minutes.
    logging.getLogger("qc_runner.discover").setLevel(logging.WARNING)

    import uvicorn

    from qc_runner.config import load_config
    from qc_runner.platforms import ConfigError
    from qc_runner.service.app import DEFAULT_BROWSER_URL, Settings, create_app

    # The environment (.env) gives the defaults; the options override them. The `qc-runner run` subprocesses read the
    # same environment.
    try:
        config = load_config()
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    settings = Settings(
        platforms_path=args.platforms,
        config=config,
        data_dir=args.data_dir,
        dry_run=args.dry_run,
        scheduler=not args.no_scheduler,
        # The report time's zone is the "local day" of the report, the pages and the MCP date filters.
        timezone=config.report_time.tz,
        interval_minutes=config.interval_minutes,
        stats_ttl=datetime.timedelta(minutes=args.stats_ttl),
        public_url=args.public_url or config.public_url,
        base_path=config.base_path,
        browser_url=args.browser_url or DEFAULT_BROWSER_URL,
        allowed_hosts=tuple(args.allowed_host),
        report_time=config.report_time.clock,
    )
    try:
        app = create_app(settings)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        logging.getLogger(__name__).warning(
            "Listening on %s: the service has no login, so keep it on the internal network.", args.host
        )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
