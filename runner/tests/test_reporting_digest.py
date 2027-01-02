import datetime
import json
from argparse import Namespace

import pytest
from conftest import EXAMPLE_REGISTRY
from contraqctor.qc.results import ResultsFile, append_to_cache

from qc_runner.discover import SessionRow
from qc_runner.platforms import Platform
from qc_runner.reporting import digest
from qc_runner.reporting.notify import NotifyError, adaptive_card
from qc_runner.reporting.report import DailyReport
from qc_runner.reporting.store import Store
from qc_runner.runner_errors import MAX_AUTO_RETRIES, record_runner_errors

DAY = datetime.datetime(2027, 1, 1, 8, tzinfo=datetime.UTC)
VR = "AindVrForaging"
FIP = "AindPhysioFip"


def entry(pipeline, at=DAY, failed=()):
    report = DailyReport(
        platform=pipeline,
        day=at.date(),
        generated=at,
        qc_since_previous=10,
        failed_ids=list(failed),
        runner_error_ids=[],
        since=at - datetime.timedelta(days=1),
        flagged_ids=[],
        newly_flagged_ids=[],
        missing=0,
        backlog=2,
        new_versions={},
        discovered=12,
        qc_done=10,
        unsupported=0,
        unsupported_versions={},
        failed_by_rig={},
        missing_sessions=[],
        open_runner_errors=0,
    )
    return digest.PipelineDigest(report, f"https://viewer.example/{pipeline}", ["1.0"])


def test_one_card_contains_each_canonical_pipeline_even_with_shared_session(tmp_path, monkeypatch):
    store = Store(tmp_path / "teams-digest.sqlite")
    sent = []
    monkeypatch.setattr(digest.TeamsNotifier, "send", lambda self, message: sent.append(message))
    entries = [entry(VR, failed=["shared"]), entry(FIP, failed=["shared"])]
    digest.send(entries, store, DAY, dry_run=False)
    digest.send(entries, store, DAY, dry_run=False)

    (message,) = sent
    assert set(message.facts) == {VR, FIP}
    assert all("1 with failed checks or errors" in text for text in message.facts.values())
    assert [url for _, url in message.links] == [f"https://viewer.example/{FIP}", f"https://viewer.example/{VR}"]
    assert set(store.previous_reports(DAY.date() + datetime.timedelta(days=1))) == {VR, FIP}


def test_failed_send_can_retry_and_novelty_is_tracked_per_pipeline(tmp_path, monkeypatch):
    store = Store(tmp_path / "teams-digest.sqlite")
    entries = [entry(VR, failed=["shared"]), entry(FIP)]

    def reject(self, message):
        raise NotifyError("Teams unavailable")

    monkeypatch.setattr(digest.TeamsNotifier, "send", reject)
    with pytest.raises(NotifyError, match="unavailable"):
        digest.send(entries, store, DAY, dry_run=False)
    assert not store.evaluated(DAY.date())

    sent = []
    monkeypatch.setattr(digest.TeamsNotifier, "send", lambda self, message: sent.append(message))
    digest.send(entries, store, DAY, dry_run=False)
    quiet_day = DAY + datetime.timedelta(days=1)
    digest.send([entry(VR, quiet_day, ["shared"]), entry(FIP, quiet_day)], store, quiet_day, dry_run=False)
    later = DAY + datetime.timedelta(days=2)
    digest.send([entry(VR, later, ["shared"]), entry(FIP, later, ["shared"])], store, later, dry_run=False)
    assert len(sent) == 2
    assert store.evaluated(quiet_day.date())
    assert store.previous_reports(later.date())[VR].day == DAY.date()


def test_preview_outputs_card_without_sending_or_marking_day(tmp_path, monkeypatch, capsys):
    store = Store(tmp_path / "teams-digest.sqlite")
    monkeypatch.setattr(digest.TeamsNotifier, "send", lambda *args: pytest.fail("preview posted to Teams"))
    entries = [entry(VR), entry(FIP)]
    digest.send(entries, store, DAY, dry_run=True)

    assert json.loads(capsys.readouterr().out) == adaptive_card(digest.digest_message(entries, DAY.date()))
    assert not store.evaluated(DAY.date())


def test_collect_reads_cache_and_pipeline_runner_errors(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    results = ResultsFile.model_validate(
        {
            "created": DAY - datetime.timedelta(hours=1),
            "contraqctor_version": "0.7.2",
            "contract": None,
            "session": None,
            "rig": None,
            "summary": {"failed": 1},
            "results": [],
        }
    )
    append_to_cache(cache, [(results, "failed-check", "failed-check", "failed-check")])
    for _ in range(MAX_AUTO_RETRIES + 1):
        record_runner_errors(str(cache), {"flagged": "QC process failed"}, DAY)
    record_runner_errors(str(cache), {"waiting": "QC process failed"}, DAY)

    older = DAY - datetime.timedelta(days=2)
    rows = [
        SessionRow(sid, f"s3://aind-open-data/{sid}", sid, None, older, "1.1.0")
        for sid in ("failed-check", "flagged", "waiting", "pending")
    ]
    monkeypatch.setattr(Platform, "read_sessions", lambda self: rows)
    report_file = tmp_path / "report.json"
    store = Store(tmp_path / "teams-digest.sqlite")
    digest.collect(
        Namespace(platform=VR, platforms=EXAMPLE_REGISTRY, output=str(tmp_path), at=DAY, report_file=report_file),
        store,
    )
    report = digest.PipelineDigest.read(report_file).report
    assert report.qc_since_previous == 1
    assert report.failed_ids == ["failed-check"]
    assert report.runner_error_ids == ["waiting"]
    assert report.flagged_ids == report.newly_flagged_ids == ["flagged"]
    assert report.missing == 3
    assert report.backlog == 2
    assert (report.discovered, report.qc_done, report.open_runner_errors) == (4, 1, 2)
    assert {item["session_id"] for item in report.missing_sessions} == {"flagged", "waiting", "pending"}
