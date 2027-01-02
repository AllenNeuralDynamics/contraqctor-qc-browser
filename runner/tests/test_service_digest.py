import datetime
import json

import pytest

from qc_runner.service import digest
from qc_runner.service.notify import NotifyError, adaptive_card
from qc_runner.service.report import DailyReport
from qc_runner.service.store import Store

DAY = datetime.datetime(2027, 1, 1, 8, tzinfo=datetime.UTC)
VR = "AindVrForaging"
FIP = "AindPhysioFip"


def entry(pipeline, at=DAY, failed=()):
    report = DailyReport(
        platform=pipeline,
        platform_name="Friendly label",
        day=at.date(),
        generated=at,
        qc_since_previous=10,
        failed_by_rig={},
        failed_ids=list(failed),
        runner_error_ids=[],
        missing=[],
        backlog=2,
        backlog_change=None,
        new_versions={},
        pins={},
        paused_since=None,
        discovery_as_of=at,
    )
    return digest.PipelineDigest(report, f"https://viewer.example/{pipeline}", ["1.0"])


def test_one_card_contains_each_canonical_pipeline_even_with_shared_session(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.sqlite")
    sent = []
    monkeypatch.setattr(digest.TeamsNotifier, "send", lambda self, message: sent.append(message))
    entries = [entry(VR, failed=["shared"]), entry(FIP, failed=["shared"])]
    digest.send(entries, store, DAY, dry_run=False)
    digest.send(entries, store, DAY, dry_run=False)

    (message,) = sent
    assert set(message.facts) == {VR, FIP}
    assert all("1 with failed checks or errors" in text for text in message.facts.values())
    assert [url for _, url in message.links] == [f"https://viewer.example/{FIP}", f"https://viewer.example/{VR}"]
    assert set(store.report(digest.DIGEST, DAY.date()).report) == {VR, FIP}


def test_failed_send_can_retry_and_novelty_is_tracked_per_pipeline(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.sqlite")
    entries = [entry(VR, failed=["shared"]), entry(FIP)]

    def reject(self, message):
        raise NotifyError("Teams unavailable")

    monkeypatch.setattr(digest.TeamsNotifier, "send", reject)
    with pytest.raises(NotifyError, match="unavailable"):
        digest.send(entries, store, DAY, dry_run=False)
    assert store.report(digest.DIGEST, DAY.date()) is None

    sent = []
    monkeypatch.setattr(digest.TeamsNotifier, "send", lambda self, message: sent.append(message))
    digest.send(entries, store, DAY, dry_run=False)
    quiet_day = DAY + datetime.timedelta(days=1)
    digest.send([entry(VR, quiet_day, ["shared"]), entry(FIP, quiet_day)], store, quiet_day, dry_run=False)
    later = DAY + datetime.timedelta(days=2)
    digest.send([entry(VR, later, ["shared"]), entry(FIP, later, ["shared"])], store, later, dry_run=False)
    assert len(sent) == 2
    assert store.report(digest.DIGEST, quiet_day.date()).skipped == digest.NO_NEW_PROBLEMS


def test_preview_outputs_card_without_sending_or_marking_day(tmp_path, monkeypatch, capsys):
    store = Store(tmp_path / "state.sqlite")
    monkeypatch.setattr(digest.TeamsNotifier, "send", lambda *args: pytest.fail("preview posted to Teams"))
    entries = [entry(VR), entry(FIP)]
    digest.send(entries, store, DAY, dry_run=True)

    assert json.loads(capsys.readouterr().out) == adaptive_card(digest.digest_message(entries, DAY.date()))
    assert store.report(digest.DIGEST, DAY.date()) is None
