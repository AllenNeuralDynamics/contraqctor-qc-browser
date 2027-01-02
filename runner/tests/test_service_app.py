"""The pages, the actions with their CSRF checks, and the JSON API, through FastAPI's TestClient."""

import datetime
import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from markupsafe import escape
from service_fakes import PINS, FakeNotifier, FakePopen, cached, cli_output, day, platform, row, snapshot

from qc_runner.config import Config
from qc_runner.runner_errors import read_runner_errors
from qc_runner.service.app import Settings, create_app
from qc_runner.service.runs import LogParser, session_results

ORIGIN = {"Origin": "http://testserver"}
RUN_OUTPUT = cli_output(
    "2 sessions pending (5 in the table, 3 already processed); processing 2.",
    "s1 failed passed=1 failed=1 warning=0 skipped=0 error=0",
) + ["2026-01-02 02:00:05,000 ERROR qc_runner.cli: s2 runner-error: could not process the session.\n"]


def _rows():
    return [
        row("s-new", "1.4.0", day(9)),
        row("s-rc", "1.0.0-rc6", day(8)),
        row("s-done", "1.3.2", day(7)),
        row("s-old-runner", "1.3.2", day(6)),
        row("s-too-old", "0.5.2", day(5)),
        row("s-also-new", "1.2.0", day(4)),
    ]


def _cache():
    return [cached("s-done", "0.6.1"), cached("s-old-runner", "0.5.0", created=day(6))]


class App:
    """The app with synthetic data, a fake subprocess and a fake channel."""

    def __init__(self, tmp_path, *, rows=None, cache=None, popen=None, loader=None, scheduler=True):
        self.platform = platform(tmp_path)
        self.data = {"rows": _rows() if rows is None else rows, "cache": _cache() if cache is None else cache}
        self.notifier = FakeNotifier()
        self.popen = popen or FakePopen(RUN_OUTPUT)
        self.app = create_app(
            Settings(data_dir=tmp_path / "data", scheduler=scheduler, timezone="UTC", allowed_hosts=("testserver",)),
            platforms={self.platform.id: self.platform},
            loader=loader or self._load,
            popen=self.popen,
            lock_check=lambda p: None,
            notifiers={self.platform.id: self.notifier},
            pins=lambda p: PINS,
        )
        self.service = self.app.state.service
        self.client = TestClient(self.app, follow_redirects=False)
        if loader is None:
            self.service.snapshots.load(self.platform.id)

    def _load(self, platform):
        return snapshot(self.data["rows"], self.data["cache"], runner_errors=self.data.get("runner_errors"))

    def post(self, path, data=None, headers=ORIGIN):
        return self.client.post(path, data={"csrf": self.service.csrf_token, **(data or {})}, headers=headers)

    def run_and_wait(self, path="/p/AindVrForaging/run"):
        response = self.post(path)
        assert response.status_code == 303
        run = self.service.store.last_run("AindVrForaging")
        self.service.manager.wait(run.id, 10)
        return response, self.service.store.run(run.id)


@pytest.fixture
def app(tmp_path):
    return App(tmp_path)


def test_home_redirects_to_the_first_platform(app):
    response = app.client.get("/")
    assert response.status_code == 307 and response.headers["location"] == "/p/AindVrForaging"


def test_the_overview_renders(app):
    page = app.client.get("/p/AindVrForaging")
    assert page.status_code == 200
    html = page.text
    # The header: the wordmark, the platform, the four pages (Overview active) and the viewer.
    assert 'qc<span class="slash">/</span>runner<small>AindVrForaging</small>' in html
    for href, label in (("", "Overview"), ("/backlog", "Queue"), ("/runs", "Runs"), ("/settings", "Settings")):
        assert f'<a href="/p/AindVrForaging{href}"' in html and f">{label}</a>" in html
    assert '<a href="/p/AindVrForaging" class="active" aria-current="page">Overview</a>' in html
    assert ">Open the QC viewer ↗</a>" in html and "<select" not in html
    # The state line, its buttons and the Teams report switch (off by default).
    assert '<span class="dot idle" aria-hidden="true"></span>Idle</span>' in html and "next pass" in html
    assert '<button class="btn primary" type="submit">Run now</button>' in html and ">Pause</button>" in html
    assert (
        'action="/p/AindVrForaging/notifications/on"' in html and 'action="/p/AindVrForaging/notifications/off"' in html
    )
    assert '<button type="submit" class="on" aria-pressed="true">Off</button>' in html
    # The progress: QC'd of readable, to go, flagged, and the sessions missing after a day.
    numbers = html[html.index('class="numbers"') : html.index('id="attn-h"')]
    assert '<b id="n-done">2</b> of 5 QC\'d' in numbers and '<b id="n-left">3</b> to go' in numbers
    assert "<b>0</b> flagged" in numbers and "<b>3</b> missing after 24 h" in numbers
    assert "1 not readable by this runner" in numbers
    # The empty states: nothing needs attention, nobody works, no run yet.
    assert '<p class="empty">Nothing needs you.</p>' in html and "Retry all flagged" not in html
    assert '<p class="empty">Idle: no pass is going.</p>' in html
    assert '<p class="empty">No run yet.</p>' in html and '<a href="/p/AindVrForaging/runs">All runs</a>' in html
    # Gone: the Versions section, and what moved to the other pages.
    assert ">Versions</h2>" not in html and "older runner" not in html and "No (before 1.0)" not in html
    assert "Settings in effect" not in html and "s-also-new" not in html
    assert 'data-watch="idle"' in html


def test_the_page_says_it_is_reading_the_sessions_while_they_load(tmp_path):
    gate = threading.Event()

    def slow(p):
        gate.wait(10)
        return snapshot(_rows())

    app = App(tmp_path, loader=slow)
    html = app.client.get("/p/AindVrForaging").text
    assert "Reading the sessions; this takes about half a minute." in html
    assert '<p class="empty">Known once the sessions are read.</p>' in html and "Nothing needs you." not in html
    assert 'data-watch="stats"' in html
    queue = app.client.get("/p/AindVrForaging/backlog").text
    assert "Reading the sessions" in queue and 'data-watch="stats"' in queue
    assert app.client.get("/api/p/AindVrForaging/backlog").status_code == 503
    status = app.client.get("/api/p/AindVrForaging/status").json()
    assert status["stats"]["ready"] is False and status["backlog"] is None
    gate.set()


def test_a_snapshot_error_is_shown(tmp_path):
    app = App(tmp_path, loader=lambda p: _error())
    app.service.snapshots.load("AindVrForaging")
    html = app.client.get("/p/AindVrForaging").text
    assert '<p class="s-failed">Could not read the session table: offline</p>' in html
    assert '<a href="/p/AindVrForaging?refresh=1">Try again</a>' in html
    assert "Could not read the session table: offline" in app.client.get("/p/AindVrForaging/backlog").text


def _error():
    result = snapshot([])
    result.error = "Could not read the session table: offline"
    return result


def test_run_now_starts_the_subprocess_and_shows_on_the_pages(app):
    response, run = app.run_and_wait()
    assert response.headers["location"] == "/p/AindVrForaging?note=started"
    command = app.popen.calls[0][0]
    assert command[1:4] == ["-m", "qc_runner.cli", "run"]
    assert command[command.index("--platform") + 1] == "AindVrForaging"
    assert run.status == "finished" and run.failing_ids == ["s2"]

    html = app.client.get("/p/AindVrForaging?note=started").text
    assert '<p class="note" role="status">Run started.</p>' in html
    recent = html[html.index('id="runs-h"') :]
    assert f'<span class="mono">#{run.id}</span>' in recent and '<span class="muted">manual</span>' in recent
    assert '<span class="pill">ok</span>' in recent
    assert '1 done · <span class="s-failed">1 failed QC</span> · <span class="s-error">1 runner error</span>' in recent
    assert f'<a href="/p/AindVrForaging/runs/{run.id}" aria-label="Run {run.id}: sessions and log">log</a>' in recent

    detail = app.client.get(f"/p/AindVrForaging/runs/{run.id}")
    assert detail.status_code == 200
    text = detail.text
    assert f'<h1 class="title">Run #{run.id}</h1>' in text and "manual · " in text
    assert '<a href="/p/AindVrForaging/runs" class="active" aria-current="page">Runs</a>' in text
    # The sessions, problems first, with marks that have a text alternative; a runner error links to the log.
    sessions = text[text.index('id="sessions-h"') : text.index('id="log-h"')]
    assert sessions.index(">s2</span>") < sessions.index(">s1</span>")
    assert '<span class="mark s-error" role="img" aria-label="Runner error">‼</span>' in sessions
    assert "runner error · could not process the session." in sessions and '<a href="#log">log</a>' in sessions
    assert '<span class="mark s-failed" role="img" aria-label="Failed QC">✕</span>' in sessions
    assert "failed QC · 1 check" in sessions and '?session=s1">viewer ↗</a>' in sessions
    assert '<pre class="log" id="log" tabindex="0">' in text and "s2 runner-error" in text
    assert app.client.get("/p/AindVrForaging/runs/999").status_code == 404

    retry, retried = app.run_and_wait("/p/AindVrForaging/retry")
    assert retry.headers["location"] == "/p/AindVrForaging?note=retry-started"
    assert retried.trigger == "retry" and retried.retry_ids == ["s2"]


def test_buttons_are_disabled_while_a_run_goes(tmp_path):
    gate = threading.Event()
    app = App(tmp_path, popen=FakePopen(RUN_OUTPUT, gate=gate))
    assert app.post("/p/AindVrForaging/run").status_code == 303
    html = app.client.get("/p/AindVrForaging").text
    assert 'data-watch="run"' in html
    assert '<span class="dot" aria-hidden="true"></span>Running pass #1</span>' in html and "started " in html
    assert '<button class="btn primary" type="submit" disabled title="A pass is going">Run now</button>' in html
    assert '<span class="pill run">running</span>' in html
    status = app.client.get("/api/p/AindVrForaging/status").json()
    assert status["running"]["run_id"] == 1
    assert 'data-watch="run"' in app.client.get("/p/AindVrForaging/runs/1").text
    assert app.post("/p/AindVrForaging/run").headers["location"] == "/p/AindVrForaging?note=busy"
    gate.set()
    app.service.manager.wait(1, 10)


@pytest.mark.parametrize(
    ("headers", "token"),
    [
        ({}, "good"),  # no Origin or Referer
        ({"Origin": "http://evil.example"}, "good"),
        ({"Referer": "http://evil.example/page"}, "good"),
        ({"Origin": "null"}, "good"),
        (ORIGIN, ""),
        (ORIGIN, "stale-token"),
    ],
)
@pytest.mark.parametrize(
    "path",
    [
        "/p/AindVrForaging/run",
        "/p/AindVrForaging/retry",
        "/p/AindVrForaging/requeue",
        "/p/AindVrForaging/pause",
        "/p/AindVrForaging/resume",
        "/p/AindVrForaging/report/test",
    ],
)
def test_posts_without_same_origin_and_token_are_refused(app, headers, token, path):
    token = app.service.csrf_token if token == "good" else token
    response = app.client.post(path, data={"csrf": token}, headers=headers)
    assert response.status_code == 403
    assert app.popen.calls == [] and app.notifier.sent == []
    assert app.service.store.paused("AindVrForaging") is None


def test_a_same_origin_referer_is_accepted(app):
    response = app.post("/p/AindVrForaging/pause", headers={"Referer": "http://testserver/p/x"})
    assert response.status_code == 303


def test_the_old_notification_routes_are_gone_and_a_test_report_is_sent_while_off(app):
    assert app.post("/p/AindVrForaging/notifications", {"events": ["daily_summary"]}).status_code == 404
    assert app.post("/p/AindVrForaging/notifications/test").status_code == 404
    assert app.service.store.notifications_since("AindVrForaging") is None  # off by default
    assert app.post("/p/AindVrForaging/report/test").headers["location"] == "/p/AindVrForaging?note=test-sent"
    [message] = app.notifier.sent
    assert message.title.startswith("Test: AindVrForaging: daily QC report")
    assert "Test message sent." in app.client.get("/p/AindVrForaging?note=test-sent").text
    settings = app.client.get("/p/AindVrForaging/settings").text
    assert '<span class="">connected</span>' in settings
    assert "off now: turn it on in the Overview" in settings
    assert "No report is sent while the Teams report is off." in settings


def test_the_notifications_toggle(app):
    assert (
        app.post("/p/AindVrForaging/notifications/on").headers["location"] == "/p/AindVrForaging?note=notifications-on"
    )
    since = app.service.store.notifications_since("AindVrForaging")
    assert since is not None
    html = app.client.get("/p/AindVrForaging").text
    assert '<button type="submit" class="on" aria-pressed="true">On</button>' in html
    assert '<button type="submit" aria-pressed="false">Off</button>' in html
    settings = app.client.get("/p/AindVrForaging/settings").text
    assert "Today's report is not sent yet." in settings and "off now" not in settings
    app.post("/p/AindVrForaging/notifications/on")  # already on: keeps the time it was turned on
    assert app.service.store.notifications_since("AindVrForaging") == since
    assert (
        app.post("/p/AindVrForaging/notifications/off").headers["location"]
        == "/p/AindVrForaging?note=notifications-off"
    )
    assert app.service.store.notifications_since("AindVrForaging") is None
    assert app.post("/p/AindVrForaging/notifications/maybe").status_code == 404


def test_the_notifications_toggle_needs_the_form_token_and_same_origin(app):
    for state in ("on", "off"):
        path = f"/p/AindVrForaging/notifications/{state}"
        assert app.client.post(path, data={}, headers=ORIGIN).status_code == 403
        assert app.client.post(path, data={"csrf": "stale"}, headers=ORIGIN).status_code == 403
        assert app.post(path, headers={"origin": "https://evil.example"}).status_code == 403
    assert app.service.store.notifications_since("AindVrForaging") is None


def test_on_without_a_webhook_is_shown(tmp_path):
    app = App(tmp_path)
    app.notifier._configured = False
    app.post("/p/AindVrForaging/notifications/on")
    html = app.client.get("/p/AindVrForaging").text
    assert "The Teams report is on, but no webhook is set: nothing can be sent." in html
    settings = app.client.get("/p/AindVrForaging/settings").text
    assert (
        '<button class="btn" type="submit" disabled title="No webhook is set">Send a test message</button>' in settings
    )


def test_pause_and_resume(app):
    assert app.post("/p/AindVrForaging/pause").headers["location"] == "/p/AindVrForaging?note=paused"
    html = app.client.get("/p/AindVrForaging").text
    assert '<span class="dot paused" aria-hidden="true"></span>Paused</span>' in html
    assert "since " in html and "no pass starts until you resume" in html and ">Resume</button>" in html
    assert '<button class="btn primary" type="submit" disabled title="Paused">Run now</button>' in html
    assert app.client.get("/api/p/AindVrForaging/status").json()["paused_since"] is not None
    assert app.post("/p/AindVrForaging/retry").status_code == 409
    assert app.post("/p/AindVrForaging/resume").headers["location"] == "/p/AindVrForaging?note=resumed"
    assert app.service.store.paused("AindVrForaging") is None
    assert ">Pause</button>" in app.client.get("/p/AindVrForaging").text
    _, run = app.run_and_wait()
    assert run.status == "finished"


def test_queue_a_session_to_run_again(app):
    queue = app.client.get("/p/AindVrForaging/backlog").text
    assert '<form class="requeue" method="post" action="/p/AindVrForaging/requeue">' in queue
    assert 'name="session_id"' in queue and ">Queue it</button>" in queue
    # A QC'd session found by the query is queued; an unknown one or none is not.
    assert app.post("/p/AindVrForaging/requeue", {"session_id": " s-done "}).headers["location"] == (
        "/p/AindVrForaging?note=queued"
    )
    assert app.post("/p/AindVrForaging/requeue", {"session_id": "s-nowhere"}).headers["location"] == (
        "/p/AindVrForaging?note=unknown-session"
    )
    assert app.post("/p/AindVrForaging/requeue").headers["location"] == "/p/AindVrForaging?note=no-session"
    assert set(app.service.store.queued("AindVrForaging")) == {"s-done"}
    assert "Queued: the next pass runs it again." in app.client.get("/p/AindVrForaging?note=queued").text
    queue = app.client.get("/p/AindVrForaging/backlog").text
    assert "4 sessions to go" in queue and "<span>queued by hand</span>" in queue
    _, run = app.run_and_wait()
    assert run.retry_ids == ["s-done"]
    # Once the cache has a newer QC of the session, the queue entry goes.
    app.data["cache"] = [cached("s-done", created=datetime.datetime.now(datetime.UTC)), cached("s-old-runner")]
    app.service.snapshots.load("AindVrForaging", fresh=True)
    assert app.service.store.queued("AindVrForaging") == {}


def _write_back_off(app, session_id, attempts=1):
    """Records a runner error of ``session_id`` a minute ago: it is in its back-off (15 minutes and more)."""
    cache = Path(app.platform.cache)
    cache.mkdir(parents=True, exist_ok=True)
    recent = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=1)).isoformat()
    entry = {"attempts": attempts, "last": recent, "reason": "stopped at 1.25 GB", "flagged": False}
    (cache / "runner-errors.json").write_text(json.dumps({session_id: entry}), encoding="utf-8")
    app.data["runner_errors"] = read_runner_errors(app.platform.cache)
    app.service.snapshots.load(app.platform.id, fresh=True)


def _named_retries(command):
    """The ids a ``qc-runner run`` command names with ``--retry`` (a manual retry: run even if held, record reset)."""
    if "--retry" not in command:
        return []
    start = command.index("--retry") + 1
    return [arg for arg in command[start:] if not arg.startswith("--")][: len(command) - start]


def test_requeue_a_flagged_session_retries_it(tmp_path):
    app = App(tmp_path)
    _write_runner_errors(app, {"s-new": (4, True)})
    response = app.post("/p/AindVrForaging/requeue", {"session_id": "s-new"})
    assert response.headers["location"] == "/p/AindVrForaging?note=requeue-retried"
    run = app.service.store.last_run("AindVrForaging")
    app.service.manager.wait(run.id, 10)
    # Exactly as its Retry: a retry run of that session, without --back-off (the CLI clears its flag).
    assert app.service.store.run(run.id).trigger == "retry" and _retried_ids(app) == ["s-new"]
    assert (
        "Retried: the session was flagged; it runs now and its flag is cleared."
        in app.client.get("/p/AindVrForaging?note=requeue-retried").text
    )
    assert app.service.store.queued("AindVrForaging") == {}


def test_requeue_a_flagged_session_while_a_pass_goes_runs_it_next_pass(tmp_path):
    gate = threading.Event()
    app = App(tmp_path, popen=FakePopen(RUN_OUTPUT, gate=gate))
    _write_runner_errors(app, {"s-new": (4, True)})
    assert app.post("/p/AindVrForaging/run").status_code == 303
    response = app.post("/p/AindVrForaging/requeue", {"session_id": "s-new"})
    assert response.headers["location"] == "/p/AindVrForaging?note=queued-flagged"
    assert set(app.service.store.queued("AindVrForaging")) == {"s-new"}
    # The Queue lists it although it is flagged.
    assert ">s-new</span>" in app.client.get("/p/AindVrForaging/backlog?show=queued").text
    gate.set()
    app.service.manager.wait(1, 10)
    _, run = app.run_and_wait()
    command, _ = app.popen.calls[-1]
    # The next pass runs with --back-off, which holds flagged sessions back, so it names this one with --retry: run
    # and reset (flag cleared) like a manual retry.
    assert "--back-off" in command and _named_retries(command) == ["s-new"]
    assert run.retry_ids == ["s-new"]


def test_requeue_a_session_in_back_off_runs_it_next_pass(tmp_path):
    app = App(tmp_path)
    _write_back_off(app, "s-rc", attempts=2)
    response = app.post("/p/AindVrForaging/requeue", {"session_id": "s-rc"})
    assert response.headers["location"] == "/p/AindVrForaging?note=queued-back-off"
    assert "without waiting for its automatic retry" in app.client.get("/p/AindVrForaging?note=queued-back-off").text
    _, run = app.run_and_wait()
    command, _ = app.popen.calls[-1]
    assert "--back-off" in command and _named_retries(command) == ["s-rc"] and run.retry_ids == ["s-rc"]
    # A session queued by hand that nothing holds back is only in the retry file (the CLI reset s-rc's record).
    _write_runner_errors(app, {})
    app.post("/p/AindVrForaging/requeue", {"session_id": "s-done"})
    app.run_and_wait()
    command, _ = app.popen.calls[-1]
    assert "--retry" not in command and "--retry-file" in command


def test_the_queue_pages(tmp_path):
    rows = [row(f"s{index:03d}", "1.3.2", day(1) + datetime.timedelta(minutes=index)) for index in range(120)]
    app = App(tmp_path, rows=rows, cache=[])
    first = app.client.get("/p/AindVrForaging/backlog").text
    assert '<h1 class="headline">120 sessions to go</h1>' in first
    assert '<a href="/p/AindVrForaging/backlog" class="active" aria-current="page">Queue</a>' in first
    assert first.count('<div class="row">') == 100 and "1 to 100 of 120" in first
    assert first.index("s119") < first.index("s020")
    second = app.client.get("/p/AindVrForaging/backlog?page=2").text
    assert "101 to 120 of 120" in second and second.count('<div class="row">') == 20
    assert 'href="/p/AindVrForaging/backlog?page=1">Newer</a>' in second
    # The Overview only counts them.
    overview = app.client.get("/p/AindVrForaging").text
    assert '<b id="n-left">120</b> to go' in overview and "s119" not in overview


def test_the_queue_filters(tmp_path):
    app = App(tmp_path)
    _write_runner_errors(app, {"s-rc": (2, False)})
    app.post("/p/AindVrForaging/requeue", {"session_id": "s-done"})
    html = app.client.get("/p/AindVrForaging/backlog").text
    assert '<a class="chip on" href="/p/AindVrForaging/backlog" aria-current="true">All 4</a>' in html
    assert '<a class="chip" href="/p/AindVrForaging/backlog?show=new">New 2</a>' in html
    assert '<a class="chip" href="/p/AindVrForaging/backlog?show=retrying">Retrying 1</a>' in html
    assert '<a class="chip" href="/p/AindVrForaging/backlog?show=queued">Queued by hand 1</a>' in html
    # A retrying session says which try it is at, its last error and when it is tried next.
    assert "retrying</span> · try 2 of 3 · last error: could not process the session" in html
    retrying = app.client.get("/p/AindVrForaging/backlog?show=retrying").text
    assert '<a class="chip on" href="/p/AindVrForaging/backlog?show=retrying" aria-current="true">' in retrying
    assert ">s-rc</span>" in retrying and ">s-new</span>" not in retrying and ">s-done</span>" not in retrying
    queued = app.client.get("/p/AindVrForaging/backlog?show=queued").text
    assert ">s-done</span>" in queued and ">s-new</span>" not in queued
    new = app.client.get("/p/AindVrForaging/backlog?show=new").text
    assert ">s-new</span>" in new and ">s-also-new</span>" in new and ">s-rc</span>" not in new
    assert app.client.get("/p/AindVrForaging/backlog?show=nonsense").text.count('<div class="row">') == 4
    # Within the back-off the next try has a time.
    _write_runner_errors(app, {})
    cache = Path(app.platform.cache)
    recent = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=1)).isoformat()
    (cache / "runner-errors.json").write_text(
        json.dumps({"s-rc": {"attempts": 1, "last": recent, "reason": "stopped at 1.25 GB", "flagged": False}}),
        encoding="utf-8",
    )
    app.data["runner_errors"] = read_runner_errors(app.platform.cache)
    app.service.snapshots.load(app.platform.id, fresh=True)
    html = app.client.get("/p/AindVrForaging/backlog?show=retrying").text
    assert "try 1 of 3 · last error: stopped at 1.25 GB" in html and "next try " in html


def test_refresh_reloads_the_stats(app):
    response = app.client.get("/p/AindVrForaging?refresh=1")
    assert response.status_code == 303 and response.headers["location"] == "/p/AindVrForaging"


def test_unknown_platform_is_404(app):
    assert app.client.get("/p/nope").status_code == 404
    assert "Not found" in app.client.get("/p/nope").text
    assert app.client.get("/api/p/nope/status").json() == {"detail": "No platform 'nope'."}


def test_api_shapes(app):
    _, run = app.run_and_wait()
    assert app.client.get("/api/platforms").json() == {
        "platforms": [{"id": "AindVrForaging", "name": "AindVrForaging", "url": "/p/AindVrForaging"}]
    }

    status = app.client.get("/api/p/AindVrForaging/status").json()
    assert set(status) == {
        "platform", "state", "state_tone", "pace", "verdict", "coverage", "missing_after_24h", "running", "last_run",
        "next_run", "last_checked", "backlog", "retry_ids", "stats", "pins", "paused_since",
    }  # fmt: skip
    assert status["platform"] == {"id": "AindVrForaging", "name": "AindVrForaging"}
    assert status["state"] == "Catching up" and status["missing_after_24h"] == 3
    assert status["coverage"] == {"sessions": 6, "readable": 5, "done": 2, "unreadable": 1}
    assert status["verdict"] == "3 sessions waiting. The last run finished with 1 runner error."
    assert status["running"] is None and status["retry_ids"] == ["s2"]
    assert status["backlog"] == {"sessions": 3}
    assert set(status["stats"]) == {"ready", "loading", "updated", "error"}
    assert status["pins"]["contraqctor_commit"] == "bef36c5"
    assert status["paused_since"] is None
    # The next pass is due an interval (15 minutes) after the last one started; the run checked the sessions.
    started = datetime.datetime.fromisoformat(status["last_run"]["started"])
    gap = datetime.datetime.fromisoformat(status["next_run"]) - started
    assert abs(gap - datetime.timedelta(minutes=15)) < datetime.timedelta(seconds=5)
    assert datetime.datetime.fromisoformat(status["last_checked"]) >= started

    backlog = app.client.get("/api/p/AindVrForaging/backlog?per_page=2").json()
    assert backlog["total"] == 3 and backlog["page"] == 1 and backlog["per_page"] == 2
    assert backlog["items"] == [
        {"session_id": "s-new", "acquired": "2026-01-10T10:00:00+00:00", "version": "1.4.0", "why_waiting": "New"},
        {"session_id": "s-rc", "acquired": "2026-01-09T10:00:00+00:00", "version": "1.0.0-rc6", "why_waiting": "New"},
    ]

    runs = app.client.get("/api/p/AindVrForaging/runs").json()["runs"]
    assert [item["id"] for item in runs] == [run.id]
    assert set(runs[0]) == {
        "id", "platform", "trigger", "status", "started", "ended", "dry_run", "pending", "planned", "done",
        "sessions_processed", "problems", "runner_errors", "exit_code", "failing_ids", "retry_ids", "note", "attempts",
    }  # fmt: skip
    detail = app.client.get(f"/api/p/AindVrForaging/runs/{run.id}").json()
    assert detail["failing_ids"] == ["s2"] and "runner-error" in detail["log_tail"]
    assert app.client.get("/api/p/AindVrForaging/runs/42").status_code == 404

    assert app.client.get("/api/p/AindVrForaging/versions").status_code == 404


def test_restart_marks_left_running_runs_as_stopped(tmp_path):
    first = App(tmp_path)
    first.service.store.create_run("AindVrForaging", "nightly")
    second = App(tmp_path)
    [run] = second.service.store.runs("AindVrForaging")
    assert run.status == "stopped" and "service stopped" in run.note
    html = second.client.get("/p/AindVrForaging").text
    assert '<span class="pill fail">stopped</span>' in html and "service stopped" in html


def _urls(html):
    import re

    return re.findall(r'(?:href|action|src)="([^"]*)"', html)


@pytest.mark.parametrize("base", ["/qc-runner", ""])
def test_base_path_links(tmp_path, base):
    platform_ = platform(tmp_path)
    app = create_app(
        Settings(
            data_dir=tmp_path / "data", scheduler=False, timezone="UTC", allowed_hosts=("testserver",), base_path=base
        ),
        platforms={platform_.id: platform_},
        loader=lambda p: snapshot(_rows(), _cache()),
        popen=FakePopen(RUN_OUTPUT),
        lock_check=lambda p: None,
        notifiers={platform_.id: FakeNotifier()},
        pins=lambda p: PINS,
    )
    service = app.state.service
    service.snapshots.load(platform_.id)
    client = TestClient(app, follow_redirects=False)
    pid = platform_.id
    pages = [
        f"{base}/",
        f"{base}/p/{pid}",
        f"{base}/p/{pid}/backlog",
        f"{base}/p/{pid}/runs",
        f"{base}/p/{pid}/settings",
    ]
    for page in pages:
        response = client.get(page, follow_redirects=True)
        assert response.status_code == 200, page
        for url in _urls(response.text):
            assert url.startswith(("https://", "data:", "?")) or url.startswith(f"{base}/"), (page, url)
    post = client.post(f"{base}/p/{pid}/run", data={"csrf": service.csrf_token}, headers=ORIGIN)
    assert post.status_code == 303 and post.headers["location"].startswith(f"{base}/p/{pid}?")
    run = service.store.runs(pid, 1)[0]
    service.manager.wait(run.id)
    detail = client.get(f"{base}/p/{pid}/runs/{run.id}")
    assert detail.status_code == 200
    for url in _urls(detail.text):
        assert url.startswith(("https://", "data:", "#")) or url.startswith(f"{base}/"), url
    for asset in ("style.css", "app.js"):
        assert client.get(f"{base}/static/{asset}").status_code == 200
    assert client.get(f"{base}/api/platforms").json()["platforms"][0]["url"] == f"{base}/p/{pid}"
    assert client.get(f"{base}/api/p/{pid}/status").status_code == 200
    assert client.get(f"{base}/nope").status_code == 404
    if base:
        for path in ("/", base):
            moved = client.get(path)
            assert moved.status_code in (307, 308) and moved.headers["location"] == f"{base}/p/{pid}"
        assert client.get(f"{base}/").headers["location"] == f"{base}/p/{pid}"
        assert client.get("/", headers={"Host": "evil.example"}).status_code == 400
        assert client.get(f"{base}/p/{pid}").headers["X-Frame-Options"] == "DENY"


@pytest.mark.parametrize(
    ("public_url", "base", "ok"),
    [
        ("https://host/qc-runner", "/qc-runner", True),
        ("https://host/qc-runner/", "/qc-runner", True),
        ("https://host", "", True),
        ("https://host/", "", True),
        (None, "/qc-runner", True),
        ("https://host", "/qc-runner", False),
        ("https://host/other", "/qc-runner", False),
        ("https://host/qc-runner", "", False),
    ],
)
def test_the_public_url_must_end_with_the_base_path(tmp_path, public_url, base, ok):
    from qc_runner.platforms import ConfigError

    platform_ = platform(tmp_path)
    settings = Settings(data_dir=tmp_path / "data", scheduler=False, public_url=public_url, base_path=base)

    def build():
        return create_app(
            settings,
            platforms={platform_.id: platform_},
            loader=lambda p: snapshot([]),
            popen=FakePopen(),
            lock_check=lambda p: None,
            notifiers={platform_.id: FakeNotifier()},
            pins=lambda p: PINS,
        )

    if ok:
        service = build().state.service
        if public_url:
            assert service.link(platform_.id) == f"https://host{base}/p/{platform_.id}"
    else:
        with pytest.raises(ConfigError, match="QC_RUNNER_PUBLIC_URL .* must end with the base path"):
            build()


def _write_runner_errors(app, entries):
    """Writes the platform's runner-errors.json (session_id to (attempts, flagged))."""
    cache = Path(app.platform.cache)
    cache.mkdir(parents=True, exist_ok=True)
    last = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2)).isoformat()
    data = {
        session_id: {"attempts": attempts, "last": last, "reason": "could not process the session", "flagged": flag}
        for session_id, (attempts, flag) in entries.items()
    }
    (cache / "runner-errors.json").write_text(json.dumps(data), encoding="utf-8")
    app.data["runner_errors"] = read_runner_errors(app.platform.cache)  # what the real loader reads
    app.service.snapshots.load(app.platform.id, fresh=True)


def _retried_ids(app):
    command, _ = app.popen.calls[-1]
    assert "--back-off" not in command  # a manual retry: the CLI resets the sessions' flag and attempts
    return Path(command[command.index("--retry-file") + 1]).read_text().split()


def test_the_flagged_sessions_are_listed_and_retried(tmp_path):
    app = App(tmp_path)
    _write_runner_errors(app, {"s-new": (4, True), "s-rc": (4, True), "s-also-new": (2, False)})
    html = app.client.get("/p/AindVrForaging").text
    attention = html[html.index('id="attn-h"') : html.index('id="work-h"')]
    assert ">Retry all flagged</button>" in attention and "Nothing needs you." not in attention
    assert attention.count('<span class="mark s-error" role="img" aria-label="Flagged">‼</span>') == 2
    assert "Flagged after 4 tries · could not process the session" in attention
    assert "/p/AindVrForaging/flagged/s-new/retry" in html and "/p/AindVrForaging/flagged/s-also-new/retry" not in html
    assert "<b>2</b> flagged" in html
    # The flagged sessions are not in the backlog: no automatic pass takes them on.
    assert [item.session_id for item in app.service.status(app.platform)["items"]] == ["s-also-new"]

    response, run = app.run_and_wait("/p/AindVrForaging/flagged/s-rc/retry")
    assert response.headers["location"] == "/p/AindVrForaging?note=flagged-retry-started"
    assert run.trigger == "retry" and _retried_ids(app) == ["s-rc"]

    response, _ = app.run_and_wait("/p/AindVrForaging/flagged/retry")
    assert response.headers["location"] == "/p/AindVrForaging?note=flagged-retry-started"
    assert _retried_ids(app) == ["s-new", "s-rc"]


def test_retrying_a_session_that_is_not_flagged_starts_nothing(tmp_path):
    app = App(tmp_path)
    _write_runner_errors(app, {"s-also-new": (2, False)})
    assert app.post("/p/AindVrForaging/flagged/s-also-new/retry").headers["location"] == (
        "/p/AindVrForaging?note=not-flagged"
    )
    assert app.post("/p/AindVrForaging/flagged/retry").headers["location"] == "/p/AindVrForaging?note=not-flagged"
    assert app.popen.calls == []


def test_the_flagged_retries_need_the_form_token_and_same_origin(tmp_path):
    app = App(tmp_path)
    _write_runner_errors(app, {"s-new": (4, True)})
    for path in ("/p/AindVrForaging/flagged/retry", "/p/AindVrForaging/flagged/s-new/retry"):
        assert app.client.post(path, data={}, headers=ORIGIN).status_code == 403
        assert app.post(path, headers={"origin": "https://evil.example"}).status_code == 403
    assert app.popen.calls == []


def test_overview_sections_and_the_new_failures_row(tmp_path):
    app = App(tmp_path)
    _write_runner_errors(app, {"s-new": (4, True)})
    html = app.client.get("/p/AindVrForaging").text
    headings = ["Needs attention", "Working now", "Recent runs"]
    assert [heading for heading in headings if f">{heading}</h2>" in html] == headings
    assert sorted(headings, key=lambda heading: html.index(f">{heading}</h2>")) == headings
    assert '<form class="inline" method="post" action="/p/AindVrForaging/pause">' in html
    assert '<form class="inline" method="post" action="/p/AindVrForaging/flagged/retry">' in html
    # Sessions QC'd with failed checks since the last report: one row, with the viewer showing them.
    app.data["cache"] = _cache() + [cached("s-rc", created=datetime.datetime.now(datetime.UTC), failed=2)]
    app.service.snapshots.load("AindVrForaging", fresh=True)
    html = app.client.get("/p/AindVrForaging").text
    attention = html[html.index('id="attn-h"') : html.index('id="work-h"')]
    assert '<span class="mark s-failed" role="img" aria-label="Failed QC">✕</span>' in attention
    assert '<span class="mono">1 session</span>' in attention and "failed QC (not a runner problem)" in attention
    assert "session=s-rc" in attention and ">Open in viewer ↗</a>" in attention
    # No flagged session: only that row.
    _write_runner_errors(app, {})
    html = app.client.get("/p/AindVrForaging").text
    assert "Retry all flagged" not in html and 'aria-label="Flagged"' not in html and "1 session</span>" in html


def test_the_runs_page(app):
    assert '<p class="empty">No run yet.</p>' in app.client.get("/p/AindVrForaging/runs").text
    _, first = app.run_and_wait()
    _, second = app.run_and_wait("/p/AindVrForaging/retry")
    html = app.client.get("/p/AindVrForaging/runs").text
    assert '<a href="/p/AindVrForaging/runs" class="active" aria-current="page">Runs</a>' in html
    assert html.index(f">#{second.id}</span>") < html.index(f">#{first.id}</span>")
    assert '<span class="muted">retry</span>' in html and '<span class="muted">manual</span>' in html
    assert f'href="/p/AindVrForaging/runs/{first.id}"' in html and "Page 1 of" not in html
    assert app.client.get("/p/AindVrForaging/runs?page=9").status_code == 200
    assert app.client.get("/p/nope/runs").status_code == 404


def test_settings_hide_secrets(tmp_path, monkeypatch):
    secret = "https://example.invalid/workflows/hook?sig=SYNTHETIC-SECRET-0123"
    monkeypatch.setenv("QC_RUNNER_TEAMS_WEBHOOK", secret)
    monkeypatch.setenv("AWS_PROFILE", "SyntheticProfile")
    for name in (
        "QC_RUNNER_MAX_RUNTIME_HOURS",
        "QC_RUNNER_WORKER_MEMORY_GB",
        "QC_RUNNER_MOUNT_MEMORY_MB",
        "QC_RUNNER_INTERVAL_MINUTES",
        "QC_RUNNER_WORKERS",
    ):
        monkeypatch.delenv(name, raising=False)
    test_platform = platform(tmp_path)
    app = create_app(
        Settings(
            data_dir=tmp_path / "data",
            scheduler=False,
            timezone="UTC",
            allowed_hosts=("testserver",),
            config=Config(webhook_set=True, interval_minutes=15),
        ),
        platforms={test_platform.id: test_platform},
        loader=lambda p: snapshot(_rows(), _cache()),
        popen=FakePopen(RUN_OUTPUT),
        lock_check=lambda p: None,
        pins=lambda p: PINS,
    )
    client = TestClient(app, follow_redirects=False)
    app.state.service.snapshots.load(test_platform.id)
    html = client.get("/p/AindVrForaging/settings").text
    assert '<a href="/p/AindVrForaging/settings" class="active" aria-current="page">Settings</a>' in html
    assert "Send a test message</button>" in html and "Preview of the daily report" in html
    settings = html[html.index('id="effective-h"') :]

    def shown(label, name, value, source):
        return (
            f'<dt>{label} <span class="var">{name}</span></dt>\n        <dd>{value}</dd>\n'
            f'        <dd class="src"><span class="sr-only">from </span>{source}</dd>'
        )

    assert shown("Teams webhook", "QC_RUNNER_TEAMS_WEBHOOK", "set", "environment") in settings
    assert ">.env<" not in settings  # .env and the compose file cannot be told apart
    # The query is not a secret: it is shown, as JSON.
    query = json.dumps(test_platform.query_filter, separators=(",", ":"))
    assert str(escape(query)) in settings
    assert shown("Daily report at", "QC_RUNNER_REPORT_TIME", "08:00[America/Los_Angeles]", "default") in settings
    assert shown("AWS profile", "AWS_PROFILE", "SyntheticProfile", "environment") in settings
    assert shown("Image", "QC_RUNNER_COMMIT", "abc1234", "image") in settings
    assert "<dt>Pipeline</dt>\n        <dd>vr_foraging</dd>" in settings
    # The variables left unset show the value in effect and where it comes from (never "-").
    for label, name, value, source in (
        ("Longest pass", "QC_RUNNER_MAX_RUNTIME_HOURS", "6 h (no new session after it)", "default"),
        ("Memory per session", "QC_RUNNER_WORKER_MEMORY_GB", "1.25 GB", "default"),
        ("mount-s3 memory", "QC_RUNNER_MOUNT_MEMORY_MB", "512 MiB", "default"),
        ("Every", "QC_RUNNER_INTERVAL_MINUTES", "15 min", "default"),
        ("Workers", "QC_RUNNER_WORKERS", "1", "platforms.yaml"),
    ):
        assert shown(label, name, value, source) in settings, name
    for path in (
        "/p/AindVrForaging",
        "/p/AindVrForaging/settings",
        "/api/p/AindVrForaging/status",
        "/api/p/AindVrForaging/runs",
    ):
        text = client.get(path).text
        assert secret not in text and "SYNTHETIC-SECRET" not in text


@pytest.mark.parametrize(
    ("public_url", "base", "line"),
    [
        (
            "https://host/qc-runner",
            "/qc-runner",
            "claude mcp add --transport http contraqctor-runner https://host/qc-runner/mcp",
        ),
        (None, "", "claude mcp add --transport http contraqctor-runner http://testserver/mcp"),
    ],
)
def test_mcp_line_uses_public_url(tmp_path, public_url, base, line):
    test_platform = platform(tmp_path)
    app = create_app(
        Settings(
            data_dir=tmp_path / "data",
            scheduler=False,
            timezone="UTC",
            allowed_hosts=("testserver",),
            public_url=public_url,
            base_path=base,
        ),
        platforms={test_platform.id: test_platform},
        loader=lambda p: snapshot(_rows(), _cache()),
        popen=FakePopen(RUN_OUTPUT),
        lock_check=lambda p: None,
        notifiers={test_platform.id: FakeNotifier()},
        pins=lambda p: PINS,
    )
    html = TestClient(app, follow_redirects=False).get(f"{base}/p/AindVrForaging/settings").text
    assert f'<code id="mcp-line">{line}</code>' in html
    assert '<button class="btn" type="button" data-copy="mcp-line">Copy</button>' in html


class _HeldProcess:
    """A ``qc-runner run`` that logs ``lines`` and then waits for ``gate`` before it ends."""

    pid = 4243

    def __init__(self, lines: list[str], gate: threading.Event, fed: threading.Event):
        self.stdout = self._read(lines, gate, fed)

    @staticmethod
    def _read(lines, gate, fed):
        yield from lines
        fed.set()
        gate.wait(10)

    def poll(self):
        return None

    def kill(self) -> None:
        pass

    def terminate(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return 0


def test_workers_rows_from_active_run(tmp_path):
    gate, fed = threading.Event(), threading.Event()
    lines = cli_output(
        "3 sessions pending (3 in the table, 0 already processed); processing 3.",
        "started s-worker-a",
        "started s-worker-b",
        "s-worker-a passed passed=1 failed=0 warning=0 skipped=0 error=0 seconds=40.0 peak_rss_mb=600",
        "started s-worker-c",
    )
    rows = [*_rows(), row("s-worker-c", "1.3.2", day(2))]
    app = App(tmp_path, rows=rows, popen=lambda command, **kwargs: _HeldProcess(lines, gate, fed))
    app.service.manager.worker_memory_gb = 1.25
    try:
        assert app.post("/p/AindVrForaging/run").status_code == 303
        assert fed.wait(10)
        deadline = time.monotonic() + 10
        while (
            len(
                [
                    w
                    for w in (app.service.manager.progress("AindVrForaging") or {}).get("workers", [])
                    if w["session_id"]
                ]
            )
            < 2
        ):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        html = app.client.get("/p/AindVrForaging").text
        workers = html[html.index('id="work-h"') : html.index('id="runs-h"')]
        assert workers.count('<div class="row">') == 2  # one row per worker
        assert "1.25 GB each" in workers and "Idle: no pass is going." not in workers
        # No memory figure: the log only has the peak of the session a worker finished before, not of this one.
        assert "600 MB" not in workers and 'class="bar"' not in workers
        assert '<span class="mono">s-worker-c</span>' in workers and '<span class="mono">s-worker-b</span>' in workers
        assert "2026-01-03" in workers  # s-worker-c's acquisition day, from the sessions found
        # The hooks app.js fills in while the run goes.
        for hook in ('id="workers-rows"', 'id="progress-bar"', 'id="n-done"', 'id="n-left"', 'id="n-pace"'):
            assert hook in html, hook
        # The API carries everything the table needs (app.js rebuilds the rows from it every few seconds).
        status = app.client.get("/api/p/AindVrForaging/status").json()
        running = status["running"]
        keys = {"slot", "session_id", "seconds", "last_peak_mb", "acquired"}
        assert [set(w) for w in running["workers"]] == [keys] * 2
        assert running["workers"][0]["acquired"] == "2026-01-03" and running["workers"][1]["acquired"] is None
        assert [(w["slot"], w["session_id"], w["last_peak_mb"]) for w in running["workers"]] == [
            (1, "s-worker-c", 600),
            (2, "s-worker-b", None),
        ]
        assert all(isinstance(w["seconds"], float) and w["seconds"] >= 0 for w in running["workers"])
        assert running["peak_mb"] == 600 and running["done"] == 1
        assert status["state"] == "Catching up" and status["state_tone"] == "running"
        assert status["coverage"]["readable"] == 6 and status["backlog"]["sessions"] == 4
    finally:
        gate.set()
        app.service.manager.wait(1, 10)


def test_a_finished_session_frees_its_worker_and_keeps_its_peak():
    parser = LogParser()
    for line in cli_output(
        "started s-a",
        "started s-b",
        "s-a passed passed=3 failed=0 warning=0 skipped=0 error=0 seconds=12.0 peak_rss_mb=610",
        "started s-c",
        "s-b runner-error: stopped at 1.25 GB; its error results are not cached. seconds=30.0 peak_rss_mb=1300",
    ):
        parser.feed(line)
    rows = [(w.slot, w.session_id, w.last_peak_mb) for w in parser.workers]
    assert rows == [(1, "s-c", 610), (2, None, 1300)]
    assert parser.peak_mb == 1300 and parser.done == 2


def test_session_results_of_a_log_put_the_problems_first():
    lines = cli_output(
        "started s-a",
        "s-a passed passed=3 failed=0 warning=0 skipped=0 error=0 seconds=12.0 peak_rss_mb=610",
        "s-b warning passed=2 failed=0 warning=1 skipped=0 error=0",
        "s-c failed passed=1 failed=2 warning=0 skipped=0 error=0",
        "unsupported: s-d 0.5.2 seconds=1.0 peak_rss_mb=90",
        "s-e runner-error: stopped at 1.25 GB. seconds=30.0 peak_rss_mb=1300",
        "Sessions that timed out (cached as errors): s-f.",
    ) + ["not a log line\n"]
    results = session_results(lines)
    assert [(item.session_id, item.status) for item in results] == [
        ("s-e", "runner-error"),
        ("s-f", "timed-out"),
        ("s-c", "failed"),
        ("s-b", "warning"),
        ("s-a", "passed"),
        ("s-d", "unsupported"),
    ]
    assert results[0].detail == "stopped at 1.25 GB." and results[2].counts["failed"] == 2
    assert results[5].detail == "0.5.2"


def test_the_page_script_builds_no_html_from_data():
    script = (Path(__file__).resolve().parents[1] / "src/qc_runner/service/static/app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script and "outerHTML" not in script
    for hook in ("workers-rows", "progress-bar", "n-done", "n-left", "n-pace", "data-copy"):
        assert hook in script
