"""Collect from isolated QC images and send one pipeline-grouped daily Teams card."""

import argparse
import json
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime
from fcntl import LOCK_EX, flock
from pathlib import Path

from qc_runner.config import TEAMS_WEBHOOK, apply_env, load_config
from qc_runner.platforms import load_platforms
from qc_runner.service.notify import Message, TeamsNotifier, adaptive_card
from qc_runner.service.report import (
    NO_NEW_PROBLEMS,
    VERSIONS_BASELINE,
    DailyReport,
    build_report,
    has_new_problems,
    known_versions,
    viewer_link,
)
from qc_runner.service.stats import load_snapshot
from qc_runner.service.store import Store

DIGEST = "teams-digest"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PipelineDigest:
    report: DailyReport
    viewer: str | None
    versions: list[str]

    def serialize(self) -> dict:
        return {"report": self.report.as_json(), "viewer": self.viewer, "versions": self.versions}

    @classmethod
    def read(cls, path: Path) -> "PipelineDigest":
        data = json.loads(path.read_bytes())
        return cls(DailyReport.from_json(data["report"]), data["viewer"], data["versions"])


def previous_reports(store: Store, day: date) -> dict[str, DailyReport]:
    previous = store.previous_report(DIGEST, day, sent=True)
    if previous is None or previous.report is None:
        return {}
    return {platform: DailyReport.from_json(report) for platform, report in previous.report.items()}


def previous_for(store: Store, platform: str, day: date, grouped: dict[str, DailyReport]) -> DailyReport | None:
    if platform in grouped:
        return grouped[platform]
    # A copy of the legacy state database can seed the first combined report.
    legacy = store.previous_report(platform, day, sent=True)
    return DailyReport.from_json(legacy.report) if legacy is not None and legacy.report else None


def collect(args: argparse.Namespace, store: Store) -> None:
    platform = load_platforms(args.platforms, platform_id=args.platform)[args.platform]
    platform = replace(apply_env(platform, load_config()), output=args.output)
    snapshot = load_snapshot(platform)
    if snapshot.error:
        raise RuntimeError(f"{platform.id}: {snapshot.error}")
    day = args.at.date()
    previous = previous_for(store, platform.id, day, previous_reports(store, day))
    report = build_report(platform, snapshot, store, now=args.at, previous=previous)
    viewer = viewer_link(platform, report, platform.viewer_url)
    digest = PipelineDigest(report, viewer, sorted(known_versions(snapshot)))
    args.report_file.write_text(json.dumps(digest.serialize()), encoding="utf-8")


def digest_message(entries: list[PipelineDigest], day: date) -> Message:
    facts = {}
    lines = []
    links = []
    id_groups = {}
    for entry in sorted(entries, key=lambda item: item.report.platform):
        report = entry.report
        pipeline = report.platform
        facts[pipeline] = (
            f"{report.qc_since_previous:,} QC’d · {len(report.failed_ids):,} with failed checks or errors · "
            f"{len(report.runner_error_ids):,} runner errors · {len(report.flagged_ids):,} flagged · "
            f"{len(report.missing):,} missing after 24 h · {report.backlog:,} in backlog"
        )
        if report.new_versions:
            versions = ", ".join(
                f"{version} ({'supported' if supported else 'unsupported'})"
                for version, supported in list(report.new_versions.items())[:10]
            )
            extra = len(report.new_versions) - 10
            if extra > 0:
                versions += f" and {extra} more"
            lines.append(f"{pipeline} new acquisition versions: {versions}.")
        if entry.viewer:
            links.append((f"Open {pipeline} QC", entry.viewer))
        if report.flagged_ids:
            shown = report.flagged_ids[:10]
            label = f"{pipeline} flagged sessions"
            if len(shown) < len(report.flagged_ids):
                label += f" (showing {len(shown)} of {len(report.flagged_ids)})"
            id_groups[label] = shown
    trouble = any(entry.report.failed_ids or entry.report.flagged_ids for entry in entries)
    return Message(
        f"Daily QC report, {day:%a %d %b %Y}",
        lines,
        facts=facts,
        id_groups=id_groups,
        links=links,
        tone="warning" if trouble else "good",
    )


def send(entries: list[PipelineDigest], store: Store, at: datetime, *, dry_run: bool) -> None:
    day = at.date()
    if any(entry.report.day != day for entry in entries):
        raise ValueError("Every pipeline report must cover the digest date.")
    reports = {entry.report.platform: entry.report for entry in entries}
    if len(reports) != len(entries):
        raise ValueError("Each pipeline must occur once in the digest.")
    message = digest_message(entries, day)
    if dry_run:
        print(json.dumps(adaptive_card(message)))
        return

    with (store.path.parent / "teams-digest.lock").open("a") as lock:
        flock(lock, LOCK_EX)
        latest = store.report(DIGEST, day)
        if latest is not None and (latest.sent_at is not None or latest.skipped is not None):
            logger.info("The Teams digest for %s has already been evaluated.", day)
            return

        grouped = previous_reports(store, day)
        should_send = any(
            has_new_problems(report, previous_for(store, pipeline, day, grouped))
            for pipeline, report in reports.items()
        )
        if should_send:
            TeamsNotifier(TEAMS_WEBHOOK).send(message)
        payload = json.dumps({pipeline: report.as_json() for pipeline, report in reports.items()})
        store.save_report(
            DIGEST, day, payload, sent_at=at if should_send else None, skipped=None if should_send else NO_NEW_PROBLEMS
        )
        for entry in entries:
            report = entry.report
            if store.setting(report.platform, VERSIONS_BASELINE) != "1":
                store.add_notified_versions(report.platform, entry.versions)
                store.set_setting(report.platform, VERSIONS_BASELINE, "1")
            elif should_send:
                store.add_notified_versions(report.platform, report.new_versions)
        logger.info("%s Teams digest for %s.", "Sent" if should_send else "No new problems for", day)


def _aware_timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise argparse.ArgumentTypeError("A timestamp with a UTC offset is required.")
    return timestamp


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--at", type=_aware_timestamp, required=True)
    common.add_argument("--state-dir", type=Path, required=True)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collector = commands.add_parser("collect", parents=[common])
    collector.add_argument("--platform", required=True)
    collector.add_argument("--platforms")
    collector.add_argument("--output", required=True)
    collector.add_argument("--report-file", type=Path, required=True)
    sender = commands.add_parser("send", parents=[common])
    sender.add_argument("--dry-run", action="store_true")
    sender.add_argument("reports", type=Path, nargs="+")
    args = parser.parse_args()
    store = Store(args.state_dir / "state.sqlite")
    if args.command == "collect":
        collect(args, store)
    else:
        send([PipelineDigest.read(path) for path in args.reports], store, args.at, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
