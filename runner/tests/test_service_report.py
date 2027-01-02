"""The daily Teams report: its figures, the card and viewer link, sending it at most once a day and only with new
problems (restarts included), Pause, and the webhook URL kept out of the logs and the state file. All data is
synthetic."""

import dataclasses
import datetime
import json
import logging
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from service_fakes import PINS, FakeNotifier, FakePopen, cached, platform, row, snapshot
from test_service_app import App

from qc_runner.runner_errors import RunnerError
from qc_runner.service.events import Events
from qc_runner.service.notify import NotifyError, TeamsNotifier
from qc_runner.service.report import (
    NO_NEW_PROBLEMS,
    NOTIFICATIONS_OFF,
    VERSIONS_BASELINE,
    DailyReport,
    Reporter,
    build_report,
    data_root,
    report_message,
    viewer_link,
)
from qc_runner.service.runs import RunManager, Scheduler
from qc_runner.service.stats import Snapshots
from qc_runner.service.store import MANUAL, NIGHTLY, Store

UTC = datetime.UTC
LA = ZoneInfo("America/Los_Angeles")
VIEWER = "https://viewer.example/qc/"
OUTPUT = "s3://bucket-x/vr/qc"
HOOK_ENV = "TEST_REPORT_WEBHOOK"
HOOK_URL = "https://hooks.example/workflows/abc/triggers/manual/paths/invoke?sig=SECRET-SIG-123"


def at(day: int, hour: int, minute: int = 0, tz=LA) -> datetime.datetime:
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=tz)


def _platform(tmp_path):
    return dataclasses.replace(platform(tmp_path), viewer_url=VIEWER, output=OUTPUT)


def _fresh_failure(now: datetime.datetime):
    """A snapshot with a session whose QC failed at 07:00 (LA) each day of December: every 08:00 report has one new
    problem, that day's."""
    failures = [cached(f"s-fail-{day}", created=at(day, 7), failed=1) for day in range(1, 32)]
    return snapshot([row("s-a", "1.3.2", at(10, 9))], failures)


def _clean(now: datetime.datetime):
    """A snapshot with nothing new: one session QC'd long ago, passed."""
    return snapshot([row("s-a", "1.3.2", at(1, 9))], [cached("s-a", created=at(1, 10))])


class Rig:
    """The scheduler and reporter of a service on a state file; building a new one on the same folder is a restart.

    The sessions are read at every report (``snap`` is a fixed snapshot, else ``make(now)``; by default a session
    failed QC an hour before, so every report has a new problem)."""

    def __init__(self, tmp_path, notifier, snap=None, make=_fresh_failure, notifications=True):
        self.platform = _platform(tmp_path)
        self.id = self.platform.id
        self.platforms = {self.id: self.platform}
        self.store = Store(tmp_path / "data" / "state.sqlite")
        if notifications:  # on long before the tests' days (they are off by default: see the notifications tests)
            self.store.set_notifications(self.id, True, at=datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC))
        self.events = Events(self.store, self.platforms, {self.id: notifier})
        self.now = at(1, 0)
        self.snapshots = Snapshots(
            self.platforms, datetime.timedelta(0), loader=lambda p: snap if snap is not None else make(self.now)
        )
        self.popen = FakePopen([])
        self.manager = RunManager(
            self.store,
            self.platforms,
            self.snapshots,
            data_dir=tmp_path / "data",
            python="python",
            popen=self.popen,
            lock_check=lambda p: None,
        )
        self.reporter = Reporter(
            self.store,
            self.platforms,
            self.events,
            self.snapshots,
            report_time="08:00",
            tz=LA,
            pins=lambda p: PINS,
            link=lambda platform_id: f"https://host/qc-runner/p/{platform_id}",
        )
        # No automatic pass here: these tests are about the report (the passes are tested in test_service_runs).
        self.scheduler = Scheduler(
            self.manager, self.platforms, every=None, tz=LA, clock=lambda: self.now, reporter=self.reporter
        )

    def tick(self, when: datetime.datetime):
        self.now = when
        return self.scheduler.tick(when)


# What the report holds.


def _content_snapshot(now: datetime.datetime):
    hours = datetime.timedelta(hours=1)
    rows = [
        row("s-qc-ok", "1.3.2", now - 72 * hours),
        row("s-qc-fail", "1.3.2", now - 72 * hours),
        row("s-qc-err", "1.3.2", now - 72 * hours),
        row("s-qc-fail2", "1.3.2", now - 72 * hours),
        row("s-qc-long-ago", "1.3.2", now - 200 * hours),
        row("s-runner-err", "1.3.2", now - 48 * hours),
        row("s-timeout", "1.3.2", now - 48 * hours),
        row("s-waiting", "1.3.2", now - 48 * hours),
        row("s-new-version", "1.9.0", now - 48 * hours),
        row("s-recent", "1.3.2", now - 2 * hours),
        row("s-ancient", "0.1.0", now - 700 * hours),
    ]
    cache = [
        cached("s-qc-ok", created=now - 2 * hours, rig_name="rig-a"),
        cached("s-qc-fail", created=now - 3 * hours, rig_name="rig-a", failed=2),
        cached("s-qc-err", created=now - 1 * hours, rig_name="rig-b", error=1),
        cached("s-qc-fail2", created=now - 4 * hours, rig_name="rig-a", failed=1),
        cached("s-qc-long-ago", created=now - 72 * hours, rig_name="rig-a", failed=1),
    ]
    return snapshot(rows, cache, loaded=now - 10 * datetime.timedelta(minutes=1))


def _previous(now: datetime.datetime, backlog: int) -> DailyReport:
    return DailyReport(
        platform="AindVrForaging",
        day=(now - datetime.timedelta(days=1)).date(),
        generated=now - datetime.timedelta(days=1),
        qc_since_previous=0,
        failed_by_rig={},
        failed_ids=[],
        runner_error_ids=[],
        missing=[],
        backlog=backlog,
        backlog_change=None,
        new_versions={},
        pins={},
        paused_since=None,
        discovery_as_of=now - datetime.timedelta(days=1),
    )


def test_report_content(tmp_path):
    now = at(20, 8)
    vrf = _platform(tmp_path)
    store = Store(tmp_path / "state.sqlite")
    store.set_setting(vrf.id, VERSIONS_BASELINE, "1")
    store.add_notified_versions(vrf.id, ["1.3.2"])
    store.create_run(
        vrf.id,
        NIGHTLY,
        status="finished",
        ended=now - datetime.timedelta(hours=5),
        failing_ids=["s-timeout", "s-runner-err"],
        failure_reasons={"s-timeout": "timed out", "s-runner-err": "runner error: stopped at 1.25 GB"},
    )
    previous = _previous(now, backlog=3)
    store.save_report(vrf.id, previous.day, json.dumps(previous.as_json()), previous.generated)

    store.queue(vrf.id, ["s-new-version"])  # queued for a re-run: "in the queue"; the others just wait

    report = build_report(vrf, _content_snapshot(now), store, now=now, previous=previous, pins=PINS)

    assert report.day == datetime.date(2026, 12, 20) and report.since == previous.generated
    assert report.qc_since_previous == 4
    assert report.failed_ids == ["s-qc-err", "s-qc-fail", "s-qc-fail2"]  # newest first
    assert report.failed_by_rig == {"rig-a": 2, "rig-b": 1}
    assert report.runner_error_ids == ["s-runner-err"]
    assert {item.session_id: item.reason for item in report.missing} == {
        "s-runner-err": "runner error: stopped at 1.25 GB",
        "s-timeout": "timed out",
        "s-waiting": "waiting",
        "s-new-version": "in the queue",
    }
    # Waiting: the four missing ones and the recent one; the unsupported one is not.
    assert report.backlog == 5 and report.backlog_change == 2
    assert report.new_versions == {"0.1.0": False, "1.9.0": True}
    assert report.pins["contraqctor_version"] == "0.6.1" and report.pins["runner_commit"] == "abc1234"
    assert report.paused_since is None
    assert report.discovery_as_of == now - datetime.timedelta(minutes=10)
    assert DailyReport.from_json(json.loads(json.dumps(report.as_json()))) == report

    message = report_message(report, "https://host/qc-runner/p/AindVrForaging", "https://viewer.example/qc/?x=1")
    assert message.title == "AindVrForaging: daily QC report, Sun 20 Dec 2026"
    assert message.tone == "attention"
    assert message.facts["QC'd"] == "4" and message.facts["Failed on rig-a"] == "2"
    assert message.facts["Backlog"] == "5 (+2 since the last report)"
    assert message.facts["Runner errors"] == "1" and message.facts["Missing after 24 h"] == "4"
    assert message.id_groups["Missing (runner error or timed out)"] == ["s-runner-err", "s-timeout"]
    assert "New acquisition versions: 0.1.0 (not read by this runner), 1.9.0 (read by this runner)." in message.lines
    assert [title for title, _ in message.links] == [
        "Open the status page",
        "Open the failing sessions in the viewer",
    ]


def test_missing_excludes_unsupported_and_recent(tmp_path):
    now = at(20, 8)
    vrf = _platform(tmp_path)
    store = Store(tmp_path / "state.sqlite")
    hours = datetime.timedelta(hours=1)
    snap = snapshot(
        [
            row("s-old", "1.3.2", now - 30 * hours),
            row("s-just-under-a-day", "1.3.2", now - 23 * hours),
            row("s-sidecar", "0.5.0", now - 30 * hours),  # the version the sidecar inferred
            row("s-unsupported", "0.5.2", now - 30 * hours),
            row("s-unknown", None, now - 40 * hours),
            row("s-no-date", "1.3.2", None),
            row("s-done", "1.3.2", now - 30 * hours),
        ],
        [cached("s-done", created=now - 20 * hours)],
    )
    snap.unsupported = {"s-sidecar": "0.5.0"}
    report = build_report(vrf, snap, store, now=now, previous=None)
    assert [item.session_id for item in report.missing] == ["s-old", "s-unknown"]
    assert report.since == now - 24 * hours and report.backlog_change is None
    assert report.new_versions == {}  # no baseline yet: nothing is new


def test_viewer_link_uses_session_filters_or_the_dates(tmp_path):
    vrf = _platform(tmp_path)
    now = at(20, 8)
    base = _previous(now, 0)
    report = dataclasses.replace(base, day=now.date(), generated=now, since=at(19, 8), failed_ids=["a b", "c"])
    link = viewer_link(vrf, report, VIEWER)
    assert link == (
        "https://viewer.example/qc/?root=https%3A%2F%2Fbucket-x.s3.amazonaws.com%2Fvr%2Fqc%2F&session=a%20b&session=c"
    )
    many = dataclasses.replace(report, failed_ids=[f"s{index}" for index in range(21)])
    query = parse_qsl(urlsplit(viewer_link(vrf, many, VIEWER)).query)
    assert query == [
        ("root", "https://bucket-x.s3.amazonaws.com/vr/qc/"),
        ("from", "2026-12-19"),
        ("to", "2026-12-20"),
        ("failing", "1"),
    ]
    none = dataclasses.replace(report, failed_ids=[])
    assert "failing" not in viewer_link(vrf, none, VIEWER) and "session=" not in viewer_link(vrf, none, VIEWER)
    assert viewer_link(vrf, report, None) is None
    assert viewer_link(vrf, report, "https://viewer.example/?a=1").startswith("https://viewer.example/?a=1&root=")
    assert data_root("s3://bucket-x/vr/qc/") == "https://bucket-x.s3.amazonaws.com/vr/qc/"
    assert data_root("https://data.example/qc") == "https://data.example/qc/"
    assert data_root(str(tmp_path)) is None


# Sending it once a day.


def test_report_sent_once_after_restart(tmp_path):
    notifier = FakeNotifier()
    first = Rig(tmp_path, notifier)
    assert first.tick(at(20, 7, 59)) == [] and notifier.sent == []
    first.tick(at(20, 8))
    [message] = notifier.sent
    assert message.title.startswith("AindVrForaging: daily QC report")
    first.tick(at(20, 8, 1))
    restarted = Rig(tmp_path, notifier)
    restarted.tick(at(20, 9))
    restarted.tick(at(20, 12))
    again = Rig(tmp_path, notifier)
    again.tick(at(20, 23, 59))
    assert len(notifier.sent) == 1
    stored = again.store.report("AindVrForaging", datetime.date(2026, 12, 20))
    assert stored.sent_at == at(20, 8) and stored.attempts == 1 and stored.report["day"] == "2026-12-20"
    assert first.popen.calls == []


def test_missed_report_sent_on_start_same_day(tmp_path):
    notifier = FakeNotifier()
    Rig(tmp_path, notifier).tick(at(20, 8, 30))  # started after the report time, nothing sent today
    assert len(notifier.sent) == 1
    next_day = Rig(tmp_path, notifier)
    next_day.tick(at(21, 7))
    next_day.tick(at(21, 7, 59))
    assert len(notifier.sent) == 1  # the 21st is not due yet, and the 20th is not sent again
    next_day.tick(at(21, 8))
    assert len(notifier.sent) == 2
    # Down all of the 22nd: started on the 23rd at 07:00, the 22nd is not sent late.
    later = Rig(tmp_path, notifier)
    later.tick(at(23, 7))
    assert len(notifier.sent) == 2
    assert later.store.report("AindVrForaging", datetime.date(2026, 12, 22)) is None
    later.tick(at(23, 8))
    assert len(notifier.sent) == 3
    # backlog_change compares with the last stored report, the 21st's.
    stored = later.store.report("AindVrForaging", datetime.date(2026, 12, 23)).report
    assert stored["backlog_change"] == 0 and stored["since"] == at(21, 8).isoformat()


def test_report_not_sent_without_new_problems(tmp_path):
    notifier = FakeNotifier()
    rig = Rig(tmp_path, notifier, make=_clean)
    rig.store.set_paused("AindVrForaging", True)  # a pause, the backlog and missing sessions never cause a send
    assert rig.tick(at(20, 8)) == [] and notifier.sent == []
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 20))
    assert stored.skipped == NO_NEW_PROBLEMS and stored.sent_at is None and stored.attempts == 0
    assert stored.report["failed_ids"] == [] and stored.report["runner_error_ids"] == []
    # Evaluated once: a restart the same day, even with a new failure by then, sends nothing today.
    restarted = Rig(tmp_path, notifier)
    restarted.tick(at(20, 9))
    restarted.tick(at(20, 23))
    assert notifier.sent == []
    assert restarted.store.report("AindVrForaging", datetime.date(2026, 12, 20)).skipped == NO_NEW_PROBLEMS


def test_report_sent_with_new_failure(tmp_path):
    notifier = FakeNotifier()
    rig = Rig(tmp_path, notifier)
    assert rig.tick(at(20, 8)) == []  # the scheduler returns the runs it started; the report is sent all the same
    [message] = notifier.sent
    assert message.id_groups["Failed checks or errors"] == ["s-fail-20"]
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 20))
    assert stored.sent_at == at(20, 8) and stored.skipped is None


def _with_runner_errors(errors):
    """``_clean`` with the runner errors of ``errors(now)`` (session_id to RunnerError) recorded."""
    return lambda now: dataclasses.replace(_clean(now), runner_errors=errors(now))


def _flagged(at_time, reason="could not process the session"):
    return RunnerError(attempts=4, last=at_time, reason=reason, flagged=True)


def test_report_sent_when_a_session_is_first_flagged(tmp_path):
    notifier = FakeNotifier()
    rig = Rig(tmp_path, notifier, make=_with_runner_errors(lambda now: {"s-b": _flagged(at(20, 3))}))
    rig.store.create_run(
        "AindVrForaging", MANUAL, status="finished", ended=at(20, 3), failing_ids=["s-b"],
        failure_reasons={"s-b": "runner error: stopped at 1.25 GB"},
    )  # fmt: skip
    rig.tick(at(20, 8))
    [message] = notifier.sent
    assert message.id_groups["Flagged (repeated runner errors)"] == ["s-b"]
    assert not message.id_groups.get("Failed checks or errors") and not message.id_groups.get("Runner errors")
    assert message.facts["Flagged"] == "1"
    assert rig.store.report("AindVrForaging", datetime.date(2026, 12, 20)).report["flagged_ids"] == ["s-b"]


def test_a_session_in_back_off_is_not_reported(tmp_path):
    notifier = FakeNotifier()
    in_back_off = RunnerError(attempts=2, last=at(20, 3), reason="could not process the session")
    rig = Rig(tmp_path, notifier, make=_with_runner_errors(lambda now: {"s-b": in_back_off}))
    rig.store.create_run(
        "AindVrForaging", MANUAL, status="finished", ended=at(20, 3), failing_ids=["s-b"],
        failure_reasons={"s-b": "runner error: could not process the session"},
    )  # fmt: skip
    rig.tick(at(20, 8))
    assert notifier.sent == []
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 20))
    assert stored.skipped == NO_NEW_PROBLEMS
    assert stored.report["runner_error_ids"] == [] and stored.report["flagged_ids"] == []


def test_report_window_since_last_sent(tmp_path):
    notifier = FakeNotifier()
    days = {}

    def make(now):
        # A failure QC'd on the 19th (in the 19th's period), then nothing new until one on the 21st at 07:00.
        cache = [cached("s-19", created=at(19, 7), failed=1)]
        if now >= at(21, 7):
            cache.append(cached("s-21", created=at(21, 7), failed=1))
        days[now.date()] = True
        return snapshot([row("s-a", "1.3.2", at(10, 9))], cache)

    rig = Rig(tmp_path, notifier, make=make)
    rig.tick(at(19, 8))
    assert len(notifier.sent) == 1
    rig.tick(at(20, 8))  # nothing new since the 19th's report: evaluated, not sent
    assert len(notifier.sent) == 1
    assert rig.store.report("AindVrForaging", datetime.date(2026, 12, 20)).skipped == NO_NEW_PROBLEMS
    rig.tick(at(21, 8))
    assert len(notifier.sent) == 2
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 21)).report
    # The period starts at the last report sent (the 19th's), not at the 20th's evaluation.
    assert stored["since"] == at(19, 8).isoformat()
    assert stored["failed_ids"] == ["s-21"]


def test_report_time_iana_and_offset(tmp_path):
    from qc_runner.config import parse_report_time

    pdt = datetime.timezone(datetime.timedelta(hours=-7))
    pst = datetime.timezone(datetime.timedelta(hours=-8))
    cases = [
        # 08:00[America/Los_Angeles] is 08:00 local whether daylight saving time is on (July) or not (January).
        ("08:00[America/Los_Angeles]", datetime.datetime(2026, 1, 15, 7, 59, tzinfo=pst), False),
        ("08:00[America/Los_Angeles]", datetime.datetime(2026, 1, 15, 8, 0, tzinfo=pst), True),
        ("08:00[America/Los_Angeles]", datetime.datetime(2026, 7, 15, 7, 59, tzinfo=pdt), False),
        ("08:00[America/Los_Angeles]", datetime.datetime(2026, 7, 15, 8, 0, tzinfo=pdt), True),
        # A fixed offset ignores daylight saving time: 08:00-08:00 is 09:00 PDT.
        ("08:00-08:00", datetime.datetime(2026, 7, 15, 8, 59, tzinfo=pdt), False),
        ("08:00-08:00", datetime.datetime(2026, 7, 15, 9, 0, tzinfo=pdt), True),
        ("16:00Z", datetime.datetime(2026, 7, 15, 9, 0, tzinfo=pdt), True),
    ]
    for index, (value, when, due) in enumerate(cases):
        report_time = parse_report_time(value)
        notifier = FakeNotifier()
        failure = snapshot(
            [row("s-a", "1.3.2", when)], [cached("s-f", created=when - datetime.timedelta(hours=1), failed=1)]
        )
        rig = Rig(tmp_path / str(index), notifier, snap=failure)
        rig.reporter.report_time, rig.reporter.tz = report_time.clock, report_time.tz
        rig.reporter.tick(when.astimezone(UTC))
        assert bool(notifier.sent) is due, (value, when)


def test_no_webhook_stores_the_figures_and_sends_nothing(tmp_path):
    notifier = FakeNotifier(configured=False)
    rig = Rig(tmp_path, notifier)
    rig.tick(at(20, 8))
    rig.tick(at(20, 9))
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 20))
    assert notifier.sent == [] and stored.report is not None and stored.sent_at is None and stored.attempts == 0


def test_no_other_notifications(tmp_path):
    app = App(tmp_path, scheduler=False)
    app.service.store.set_notifications("AindVrForaging", True, at=at(1, 0, tz=UTC))
    _, run = app.run_and_wait()  # ends with a runner error
    assert run.runner_errors == 1
    # ... its 4th: the session is flagged.
    app.data["runner_errors"] = {"s2": _flagged(datetime.datetime.now(UTC) - datetime.timedelta(minutes=1))}
    app.service.manager.lock_check = lambda p: {"token": "someone-else"}
    assert app.post("/p/AindVrForaging/run").headers["location"] == "/p/AindVrForaging?note=not-started"
    app.data["rows"] = [*app.data["rows"], row("s-ancient", "0.1.0", at(1, 9))]
    app.service.snapshots.load("AindVrForaging", fresh=True)
    assert app.notifier.sent == []
    # Those facts are in the next daily report instead.
    report_at = datetime.datetime.now(UTC).replace(hour=8, minute=0, second=0, microsecond=0)
    assert app.service.reporter.tick(report_at) == ["AindVrForaging"]
    [message] = app.notifier.sent
    assert message.id_groups["Flagged (repeated runner errors)"] == ["s2"]
    assert any("0.1.0 (not read by this runner)" in line for line in message.lines)


def test_send_test_does_not_mark_sent(tmp_path):
    notifier = FakeNotifier()
    rig = Rig(tmp_path, notifier)
    assert rig.reporter.send_test("AindVrForaging", at(20, 8, 30)).sent is True
    [test] = notifier.sent
    assert test.title.startswith("Test: AindVrForaging: daily QC report")
    assert "A test of the daily report" in test.lines[0]
    assert rig.store.report("AindVrForaging", datetime.date(2026, 12, 20)) is None
    rig.tick(at(20, 8, 31))
    assert len(notifier.sent) == 2 and not notifier.sent[1].title.startswith("Test")
    assert rig.store.report("AindVrForaging", datetime.date(2026, 12, 20)).sent_at == at(20, 8, 31)


def test_pause_blocks_runs_not_report(tmp_path):
    app = App(tmp_path, scheduler=False)
    service = app.service
    service.store.set_notifications("AindVrForaging", True, at=at(1, 0, tz=UTC))
    # A session failed QC just before the report: it is sent.
    app.data["cache"] = [*app.data["cache"], cached("s-fresh-fail", created=at(20, 7, tz=UTC), failed=1)]
    service.snapshots.load("AindVrForaging", fresh=True)
    now = [at(20, 1, 59, tz=UTC)]
    service.scheduler.clock = lambda: now[0]
    assert app.post("/p/AindVrForaging/pause").status_code == 303
    paused_since = service.store.paused("AindVrForaging")
    assert paused_since is not None
    assert service.scheduler.tick(now[0]) == []
    now[0] = at(20, 2, 0, tz=UTC)
    assert service.scheduler.tick(now[0]) == []
    assert app.popen.calls == [] and service.store.runs("AindVrForaging") == []
    response = app.post("/p/AindVrForaging/run")
    assert response.status_code == 409 and response.json() == {"detail": "Paused"}
    assert app.popen.calls == []
    now[0] = at(20, 8, 0, tz=UTC)
    service.scheduler.tick(now[0])
    [message] = app.notifier.sent
    assert message.lines[0].startswith("Paused since")
    stored = service.store.report("AindVrForaging", datetime.date(2026, 12, 20))
    assert stored.sent_at is not None and stored.report["paused_since"] == paused_since.isoformat()
    assert {item["reason"] for item in stored.report["missing"]} == {"paused"}
    # Resumed: the next pass starts again.
    assert app.post("/p/AindVrForaging/resume").status_code == 303
    now[0] = at(21, 2, 0, tz=UTC)
    [run] = service.scheduler.tick(now[0])
    service.manager.wait(run.id, 10)
    assert len(app.popen.calls) == 1


# Failures, and the webhook URL.


class LeakyTeams(TeamsNotifier):
    """A Teams channel whose failure quotes its URL."""

    def send(self, message):
        raise NotifyError(f"POST {self._url} failed: connection reset")


def _state_text(tmp_path) -> str:
    return (tmp_path / "data" / "state.sqlite").read_bytes().decode("utf-8", errors="replace")


def test_webhook_never_in_report_or_logs(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv(HOOK_ENV, HOOK_URL)
    rig = Rig(tmp_path, LeakyTeams(HOOK_ENV))
    with caplog.at_level(logging.DEBUG):
        assert rig.reporter.tick(at(20, 8)) == []
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 20))
    assert stored.sent_at is None and stored.attempts == 1
    assert stored.error == "POST <webhook URL> failed: connection reset"
    assert rig.events.last("AindVrForaging")["error"] == stored.error
    for text in (caplog.text, _state_text(tmp_path), json.dumps(stored.report)):
        assert "SECRET-SIG-123" not in text and "hooks.example" not in text
    assert "<webhook URL>" in caplog.text


def test_any_channel_error_is_kept_as_its_type_only(tmp_path, caplog):
    class Broken(FakeNotifier):
        def send(self, message):
            raise RuntimeError(HOOK_URL)

    rig = Rig(tmp_path, Broken())
    with caplog.at_level(logging.DEBUG):
        rig.reporter.tick(at(20, 8))
    assert rig.store.report("AindVrForaging", datetime.date(2026, 12, 20)).error == "Could not send (RuntimeError)."
    assert "SECRET-SIG-123" not in caplog.text and "SECRET-SIG-123" not in _state_text(tmp_path)


def test_a_failed_send_is_retried_once_an_hour_later(tmp_path):
    attempts = []

    class Flaky(FakeNotifier):
        def send(self, message):
            attempts.append(message)
            raise NotifyError("Teams answered HTTP 502 Bad Gateway")

    rig = Rig(tmp_path, Flaky())
    for when in (at(20, 8), at(20, 8, 30), at(20, 8, 59)):
        rig.tick(when)
    assert len(attempts) == 1
    rig.tick(at(20, 9))
    rig.tick(at(20, 12))
    rig.tick(at(20, 23))
    assert len(attempts) == 2
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 20))
    assert stored.attempts == 2 and stored.sent_at is None and stored.error == "Teams answered HTTP 502 Bad Gateway"
    rig.tick(at(21, 8))  # a new day: one more try
    assert len(attempts) == 3


def test_reports_are_pruned_after_90_days(tmp_path):
    store = Store(tmp_path / "state.sqlite")
    store.save_report("p", datetime.date(2026, 1, 1), "{}")
    store.save_report("p", datetime.date(2026, 3, 31), "{}")
    assert store.report("p", datetime.date(2026, 1, 1)) is not None
    store.save_report("p", datetime.date(2026, 4, 2), "{}")
    assert store.report("p", datetime.date(2026, 1, 1)) is None
    assert store.report("p", datetime.date(2026, 3, 31)) is not None
    assert store.previous_report("p", datetime.date(2026, 4, 2)).day == datetime.date(2026, 3, 31)


def test_an_older_state_file_gets_the_new_column(tmp_path):
    import sqlite3

    path = tmp_path / "state.sqlite"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL, trigger TEXT NOT NULL, "
            "status TEXT NOT NULL, started TEXT NOT NULL, ended TEXT, dry_run INTEGER NOT NULL DEFAULT 0, "
            "pending INTEGER, planned INTEGER, done INTEGER NOT NULL DEFAULT 0, "
            "sessions_processed INTEGER NOT NULL DEFAULT 0, problems INTEGER NOT NULL DEFAULT 0, "
            "runner_errors INTEGER NOT NULL DEFAULT 0, exit_code INTEGER, failing_ids TEXT NOT NULL DEFAULT '[]', "
            "retry_ids TEXT NOT NULL DEFAULT '[]', note TEXT, log_tail TEXT NOT NULL DEFAULT '', pid INTEGER)"
        )
        db.execute(
            "INSERT INTO runs (platform, trigger, status, started, failing_ids) VALUES ('p', 'nightly', 'finished', "
            "'2026-12-19T02:00:00+00:00', '[\"s1\"]')"
        )
    db.close()
    store = Store(path)
    [old] = store.runs("p")
    assert old.failure_reasons == {} and old.failing_ids == ["s1"]
    run = store.create_run("p", NIGHTLY, failure_reasons={"s2": "timed out"})
    assert store.run(run.id).failure_reasons == {"s2": "timed out"}


def test_a_broken_session_sends_once_not_every_day(tmp_path):
    notifier = FakeNotifier()

    def errors(now):
        found = {"s-broken": _flagged(at(20, 3))}  # flagged on the 20th, and stays flagged
        if now >= at(22, 3):
            found["s-new"] = _flagged(at(22, 3), "stopped at 1.25 GB")
        return found

    rig = Rig(tmp_path, notifier, make=_with_runner_errors(errors))
    rig.tick(at(20, 8))
    assert len(notifier.sent) == 1
    rig.tick(at(21, 8))  # still flagged a day later: nothing new
    assert len(notifier.sent) == 1
    assert rig.store.report("AindVrForaging", datetime.date(2026, 12, 21)).skipped == NO_NEW_PROBLEMS
    # A session newly flagged on the 22nd sends, and the broken one is still in the card.
    rig.tick(at(22, 8))
    assert len(notifier.sent) == 2
    assert notifier.sent[1].id_groups["Flagged (repeated runner errors)"] == ["s-broken", "s-new"]


def test_no_sent_report_within_the_kept_days_falls_back_to_the_last_day(tmp_path):
    notifier = FakeNotifier()
    rig = Rig(tmp_path, notifier)
    old = _previous(at(20, 8), backlog=1)
    long_ago = datetime.date(2026, 9, 1)  # over REPORTS_KEPT (90 days) before the 20th: pruned at the next save
    rig.store.save_report("AindVrForaging", long_ago, json.dumps(old.as_json()), at(1, 8))
    rig.tick(at(20, 8))
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 20)).report
    assert rig.store.report("AindVrForaging", long_ago) is None
    assert stored["since"] == at(19, 8).isoformat() and stored["backlog_change"] is None


def test_notifications_are_off_by_default_and_the_day_is_still_evaluated(tmp_path):
    notifier = FakeNotifier()
    rig = Rig(tmp_path, notifier, notifications=False)
    rig.tick(at(20, 8))
    assert notifier.sent == []
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 20))
    assert stored.skipped == NOTIFICATIONS_OFF and stored.report["failed_ids"] == ["s-fail-20"]
    assert stored.sent_at is None and stored.attempts == 0
    # A restart evaluates nothing again.
    again = Rig(tmp_path, notifier, notifications=False)
    again.tick(at(20, 9))
    assert notifier.sent == [] and again.store.report("AindVrForaging", datetime.date(2026, 12, 20)) == stored
    # A test is still sent.
    assert rig.reporter.send_test("AindVrForaging", at(20, 9)).sent is True


def test_turned_on_the_next_report_has_only_the_problems_since(tmp_path):
    notifier = FakeNotifier()

    def make(now):
        cache = [cached("s-before", created=at(19, 20), failed=1), cached("s-after", created=at(20, 2), failed=1)]
        return snapshot([row("s-a", "1.3.2", at(10, 9))], cache)

    rig = Rig(tmp_path, notifier, make=make, notifications=False)
    rig.tick(at(19, 8))  # off: evaluated, not sent
    assert notifier.sent == []
    rig.store.set_notifications("AindVrForaging", True, at=at(19, 23))
    rig.tick(at(20, 8))
    [message] = notifier.sent
    assert message.id_groups["Failed checks or errors"] == ["s-after"]
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 20)).report
    assert stored["since"] == at(19, 23).isoformat()


def test_turned_off_nothing_is_sent_and_the_day_is_evaluated(tmp_path):
    notifier = FakeNotifier()
    rig = Rig(tmp_path, notifier)
    rig.tick(at(20, 8))
    assert len(notifier.sent) == 1
    rig.store.set_notifications("AindVrForaging", False)
    rig.tick(at(21, 8))
    assert len(notifier.sent) == 1
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 21))
    assert stored.skipped == NOTIFICATIONS_OFF and stored.report["failed_ids"] == ["s-fail-21"]
