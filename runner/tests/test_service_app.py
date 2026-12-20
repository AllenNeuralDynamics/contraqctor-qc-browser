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
from qc_runner.service.runs import LogParser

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

    def run_and_wait(self, path="/p/vr-foraging/run"):
        response = self.post(path)
        assert response.status_code == 303
        run = self.service.store.last_run("vr-foraging")
        self.service.manager.wait(run.id, 10)
        return response, self.service.store.run(run.id)


@pytest.fixture
def app(tmp_path):
    return App(tmp_path)


def test_home_redirects_to_the_first_platform(app):
    response = app.client.get("/")
    assert response.status_code == 307 and response.headers["location"] == "/p/vr-foraging"


def test_the_status_page_renders(app):
    page = app.client.get("/p/vr-foraging")
    assert page.status_code == 200
    html = page.text
    assert "<h1>VR Foraging</h1>" in html
    assert "3 sessions waiting. No run yet." in html
    assert "Next check" in html and 'Runner image <span class="mono">abc1234</span>' in html
    assert "Retry all flagged (0)</button>" in html and "Run now</button>" in html
    assert "Retry failed" not in html  # runner errors are retried by the back-off; flagged ones by hand
    for session_id in ("s-new", "s-rc", "s-also-new"):
        assert f'<td class="mono">{session_id}</td>' in html
    assert "s-too-old" not in html and '<td class="mono">s-done</td>' not in html
    assert "aind-behavior-vr-foraging 1.4.2" in html and "VrForagingDataset 1.0.0" in html
    assert "No (before 1.0)" in html
    assert "1 session was QC'd by an older runner" in html
    assert "Queue them for re-run" in html
    assert "Daily Teams report" in html
    assert "Sent at 08:00 only when there are new failures or flagged sessions" in html
    assert "Send a test</button>" in html and "Pause</button>" in html
    assert 'name="events"' not in html and "Flagged sessions" not in html
    assert "Teams notifications: <b>off</b>" in html and "/p/vr-foraging/notifications/on" in html
    assert 'data-watch=""' in html
    assert "#vr-foraging-qc" in html and "nothing sent yet" in html
    # The headline, the progress bar and the sessions missing after a day.
    assert '<span class="state running" id="state">Catching up.</span>' in html
    assert "2 of 5 sessions this runner can read are QC'd; 3 left." in html
    assert "1 cannot be read by this runner" in html
    missing = html[html.index('id="missing-h"') : html.index('id="report-h"')]
    assert [line for line in ("s-new", "s-rc", "s-also-new") if f'<td class="mono">{line}</td>' in missing] == [
        "s-new",
        "s-rc",
        "s-also-new",
    ]
    assert '<td class="muted">Waiting</td>' in missing and "In the queue" not in missing and "s-too-old" not in missing
    # The daily report's preview is the card that would be sent.
    assert "VR Foraging: daily QC report" in html and 'class="card' in html
    assert "No run is going: the 1 worker is idle." in html


def test_the_page_says_it_is_reading_the_sessions_while_they_load(tmp_path):
    gate = threading.Event()

    def slow(p):
        gate.wait(10)
        return snapshot(_rows())

    app = App(tmp_path, loader=slow)
    html = app.client.get("/p/vr-foraging").text
    assert "Reading the sessions. No run yet." in html
    assert 'data-watch="stats"' in html
    assert app.client.get("/api/p/vr-foraging/backlog").status_code == 503
    status = app.client.get("/api/p/vr-foraging/status").json()
    assert status["stats"]["ready"] is False and status["backlog"] is None
    gate.set()


def test_a_snapshot_error_is_shown(tmp_path):
    app = App(tmp_path, loader=lambda p: _error())
    app.service.snapshots.load("vr-foraging")
    html = app.client.get("/p/vr-foraging").text
    assert "Could not read the session table: offline" in html


def _error():
    result = snapshot([])
    result.error = "Could not read the session table: offline"
    return result


def test_run_now_starts_the_subprocess_and_shows_on_the_pages(app):
    response, run = app.run_and_wait()
    assert response.headers["location"] == "/p/vr-foraging?note=started"
    command = app.popen.calls[0][0]
    assert command[1:4] == ["-m", "qc_runner.cli", "run"]
    assert command[command.index("--platform") + 1] == "vr-foraging"
    assert run.status == "finished" and run.failing_ids == ["s2"]

    html = app.client.get("/p/vr-foraging?note=started").text
    assert "Run started." in html
    assert 'The last run finished with <span class="warning">1 runner error</span>.' in html
    assert f'<a href="/p/vr-foraging/runs/{run.id}">' in html
    assert '<td class="error">1 runner error, started by hand</td>' in html

    detail = app.client.get(f"/p/vr-foraging/runs/{run.id}")
    assert detail.status_code == 200
    assert "Failing sessions" in detail.text and '<p class="ids">s2</p>' in detail.text
    assert "s2 runner-error" in detail.text and "Started by hand" in detail.text
    assert app.client.get("/p/vr-foraging/runs/999").status_code == 404

    retry, retried = app.run_and_wait("/p/vr-foraging/retry")
    assert retry.headers["location"] == "/p/vr-foraging?note=retry-started"
    assert retried.trigger == "retry" and retried.retry_ids == ["s2"]


def test_buttons_are_disabled_while_a_run_goes(tmp_path):
    gate = threading.Event()
    app = App(tmp_path, popen=FakePopen(RUN_OUTPUT, gate=gate))
    assert app.post("/p/vr-foraging/run").status_code == 303
    html = app.client.get("/p/vr-foraging").text
    assert 'data-watch="run"' in html
    assert "Disabled while a run is going." in html
    assert '<button class="btn p" type="submit" disabled>Run now</button>' in html
    status = app.client.get("/api/p/vr-foraging/status").json()
    assert status["running"]["run_id"] == 1
    assert app.post("/p/vr-foraging/run").headers["location"] == "/p/vr-foraging?note=busy"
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
        "/p/vr-foraging/run",
        "/p/vr-foraging/retry",
        "/p/vr-foraging/requeue",
        "/p/vr-foraging/pause",
        "/p/vr-foraging/resume",
        "/p/vr-foraging/report/test",
    ],
)
def test_posts_without_same_origin_and_token_are_refused(app, headers, token, path):
    token = app.service.csrf_token if token == "good" else token
    response = app.client.post(path, data={"csrf": token}, headers=headers)
    assert response.status_code == 403
    assert app.popen.calls == [] and app.notifier.sent == []
    assert app.service.store.paused("vr-foraging") is None


def test_a_same_origin_referer_is_accepted(app):
    response = app.post("/p/vr-foraging/pause", headers={"Referer": "http://testserver/p/x"})
    assert response.status_code == 303


def test_the_old_notification_routes_are_gone_and_a_test_report_is_sent_while_off(app):
    assert app.post("/p/vr-foraging/notifications", {"events": ["daily_summary"]}).status_code == 404
    assert app.post("/p/vr-foraging/notifications/test").status_code == 404
    assert app.service.store.notifications_since("vr-foraging") is None  # off by default
    assert app.post("/p/vr-foraging/report/test").headers["location"] == "/p/vr-foraging?note=test-sent"
    [message] = app.notifier.sent
    assert message.title.startswith("Test: VR Foraging: daily QC report")
    html = app.client.get("/p/vr-foraging?note=test-sent").text
    assert "Test report sent." in html and ">connected</span>" in html
    assert "a webhook is set, but no daily report is sent until they are turned on" in html
    assert "No report is sent while the Teams notifications are off." in html


def test_the_notifications_toggle(app):
    assert app.post("/p/vr-foraging/notifications/on").headers["location"] == "/p/vr-foraging?note=notifications-on"
    since = app.service.store.notifications_since("vr-foraging")
    assert since is not None
    html = app.client.get("/p/vr-foraging").text
    assert "Teams notifications: <b>on</b>" in html and "/p/vr-foraging/notifications/off" in html
    assert "Today's report is not sent yet." in html and "no daily report is sent until" not in html
    app.post("/p/vr-foraging/notifications/on")  # already on: keeps the time it was turned on
    assert app.service.store.notifications_since("vr-foraging") == since
    assert app.post("/p/vr-foraging/notifications/off").headers["location"] == "/p/vr-foraging?note=notifications-off"
    assert app.service.store.notifications_since("vr-foraging") is None
    assert app.post("/p/vr-foraging/notifications/maybe").status_code == 404


def test_the_notifications_toggle_needs_the_form_token_and_same_origin(app):
    for state in ("on", "off"):
        path = f"/p/vr-foraging/notifications/{state}"
        assert app.client.post(path, data={}, headers=ORIGIN).status_code == 403
        assert app.client.post(path, data={"csrf": "stale"}, headers=ORIGIN).status_code == 403
        assert app.post(path, headers={"origin": "https://evil.example"}).status_code == 403
    assert app.service.store.notifications_since("vr-foraging") is None


def test_on_without_a_webhook_is_shown(tmp_path):
    app = App(tmp_path)
    app.notifier._configured = False
    app.post("/p/vr-foraging/notifications/on")
    html = app.client.get("/p/vr-foraging").text
    assert "Teams notifications are on, but no webhook is set" in html


def test_pause_and_resume(app):
    assert app.post("/p/vr-foraging/pause").headers["location"] == "/p/vr-foraging?note=paused"
    html = app.client.get("/p/vr-foraging").text
    assert "Paused since" in html and "Resume</button>" in html
    assert '<button class="btn p" type="submit" disabled>Run now</button>' in html
    assert app.client.get("/api/p/vr-foraging/status").json()["paused_since"] is not None
    assert app.post("/p/vr-foraging/retry").status_code == 409
    assert app.post("/p/vr-foraging/resume").headers["location"] == "/p/vr-foraging?note=resumed"
    assert app.service.store.paused("vr-foraging") is None
    assert "Pause</button>" in app.client.get("/p/vr-foraging").text
    _, run = app.run_and_wait()
    assert run.status == "finished"


def test_queue_older_runner_sessions_for_re_run(app):
    assert app.post("/p/vr-foraging/requeue").headers["location"] == "/p/vr-foraging?note=queued"
    assert set(app.service.store.queued("vr-foraging")) == {"s-old-runner"}
    html = app.client.get("/p/vr-foraging").text
    assert "All queued for the next run." in html
    assert '<td class="reason queued">Queued for re-run</td>' in html
    assert "4 sessions waiting." in html
    _, run = app.run_and_wait()
    assert run.retry_ids == ["s-old-runner"]
    # Once the cache has a newer QC of the session, the queue entry goes.
    app.data["cache"] = [cached("s-done"), cached("s-old-runner", "0.6.1", created=datetime.datetime.now(datetime.UTC))]
    app.service.snapshots.load("vr-foraging", fresh=True)
    assert app.service.store.queued("vr-foraging") == {}


def test_the_backlog_page_pages(tmp_path):
    rows = [row(f"s{index:03d}", "1.3.2", day(1) + datetime.timedelta(minutes=index)) for index in range(120)]
    app = App(tmp_path, rows=rows, cache=[])
    status = app.client.get("/p/vr-foraging").text
    backlog = status[status.index('id="backlog-h"') : status.index('id="versions-h"')]
    assert backlog.count('<td class="mono">s') == 50
    # The same sessions, acquired days ago, are also missing after 24 hours: the newest 50 are listed there.
    missing = status[status.index('id="missing-h"') : status.index('id="report-h"')]
    assert missing.count('<td class="mono">s') == 50 and "And 70 more." in missing
    assert '<a href="/p/vr-foraging/backlog">Show all 120</a>' in status
    first = app.client.get("/p/vr-foraging/backlog").text
    assert "120 sessions waiting." in first and "Showing 1 to 100." in first and "Page 1 of 2" in first
    assert first.index("s119") < first.index("s020")
    second = app.client.get("/p/vr-foraging/backlog?page=2").text
    assert "Showing 101 to 120." in second and second.count('<td class="mono">s') == 20
    assert 'href="?page=1">Newer</a>' in second


def test_refresh_reloads_the_stats(app):
    response = app.client.get("/p/vr-foraging?refresh=1")
    assert response.status_code == 303 and response.headers["location"] == "/p/vr-foraging"


def test_unknown_platform_is_404(app):
    assert app.client.get("/p/nope").status_code == 404
    assert "Not found" in app.client.get("/p/nope").text
    assert app.client.get("/api/p/nope/status").json() == {"detail": "No platform 'nope'."}


def test_api_shapes(app):
    _, run = app.run_and_wait()
    assert app.client.get("/api/platforms").json() == {
        "platforms": [{"id": "vr-foraging", "name": "VR Foraging", "url": "/p/vr-foraging"}]
    }

    status = app.client.get("/api/p/vr-foraging/status").json()
    assert set(status) == {
        "platform", "state", "state_tone", "pace", "verdict", "coverage", "missing_after_24h", "running", "last_run",
        "next_run", "last_checked", "backlog", "retry_ids", "stats", "pins", "paused_since",
    }  # fmt: skip
    assert status["platform"] == {"id": "vr-foraging", "name": "VR Foraging"}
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

    backlog = app.client.get("/api/p/vr-foraging/backlog?per_page=2").json()
    assert backlog["total"] == 3 and backlog["page"] == 1 and backlog["per_page"] == 2
    assert backlog["items"] == [
        {"session_id": "s-new", "acquired": "2026-01-10T10:00:00+00:00", "version": "1.4.0", "why_waiting": "New"},
        {"session_id": "s-rc", "acquired": "2026-01-09T10:00:00+00:00", "version": "1.0.0-rc6", "why_waiting": "New"},
    ]

    runs = app.client.get("/api/p/vr-foraging/runs").json()["runs"]
    assert [item["id"] for item in runs] == [run.id]
    assert set(runs[0]) == {
        "id", "platform", "trigger", "status", "started", "ended", "dry_run", "pending", "planned", "done",
        "sessions_processed", "problems", "runner_errors", "exit_code", "failing_ids", "retry_ids", "note", "attempts",
    }  # fmt: skip
    detail = app.client.get(f"/api/p/vr-foraging/runs/{run.id}").json()
    assert detail["failing_ids"] == ["s2"] and "runner-error" in detail["log_tail"]
    assert app.client.get("/api/p/vr-foraging/runs/42").status_code == 404

    versions = app.client.get("/api/p/vr-foraging/versions").json()
    assert versions["version_column"] is None
    assert versions["version_code_name"] == "aind-behavior-vr-foraging"
    assert [(b["name"], b["sessions"], b["qc_done"], b["label"]) for b in versions["buckets"]] == [
        ("1.4", 1, 0, "Yes"),
        ("1.0 to 1.3", 4, 2, "Yes"),
        ("0.5", 1, 0, "No (before 1.0)"),
    ]
    assert versions["older_runner"] == {"sessions": 1, "versions": {"0.5.0": 1}, "queued": 0}
    assert versions["pins"]["pipeline_version"] == "1.4.2"


def test_restart_marks_left_running_runs_as_stopped(tmp_path):
    first = App(tmp_path)
    first.service.store.create_run("vr-foraging", "nightly")
    second = App(tmp_path)
    [run] = second.service.store.runs("vr-foraging")
    assert run.status == "stopped" and "service stopped" in run.note
    assert "could not start or was stopped" in second.client.get("/p/vr-foraging").text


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
    pages = [f"{base}/", f"{base}/p/{pid}", f"{base}/p/{pid}/backlog"]
    for page in pages:
        response = client.get(page, follow_redirects=True)
        assert response.status_code == 200, page
        for url in _urls(response.text):
            assert url.startswith(("https://", "data:", "?")) or url.startswith(f"{base}/"), (page, url)
    post = client.post(f"{base}/p/{pid}/run", data={"csrf": service.csrf_token}, headers=ORIGIN)
    assert post.status_code == 303 and post.headers["location"].startswith(f"{base}/p/{pid}?")
    run = service.store.runs(pid, 1)[0]
    service.manager.wait(run.id)
    assert client.get(f"{base}/p/{pid}/runs/{run.id}").status_code == 200
    for asset in ("style.css", "app.js"):
        assert client.get(f"{base}/static/{asset}").status_code == 200
    assert client.get(f"{base}/api/platforms").json()["platforms"][0]["url"] == f"{base}/p/{pid}"
    assert client.get(f"{base}/api/p/{pid}/status").status_code == 200
    assert client.get(f"{base}/nope").status_code == 404
    if base:
        for path in ("/", base):
            moved = client.get(path)
            assert moved.status_code in (307, 308) and moved.headers["location"].endswith(f"{base}/")
        assert client.get(f"{base}/").status_code == 307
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
    html = app.client.get("/p/vr-foraging").text
    assert "Flagged sessions" in html and "Retry all flagged (2)</button>" in html
    assert "/p/vr-foraging/flagged/s-new/retry" in html and "/p/vr-foraging/flagged/s-also-new/retry" not in html
    # The flagged sessions are not in the backlog: no automatic pass takes them on.
    assert [item.session_id for item in app.service.status(app.platform)["items"]] == ["s-also-new"]

    response, run = app.run_and_wait("/p/vr-foraging/flagged/s-rc/retry")
    assert response.headers["location"] == "/p/vr-foraging?note=flagged-retry-started"
    assert run.trigger == "retry" and _retried_ids(app) == ["s-rc"]

    response, _ = app.run_and_wait("/p/vr-foraging/flagged/retry")
    assert response.headers["location"] == "/p/vr-foraging?note=flagged-retry-started"
    assert _retried_ids(app) == ["s-new", "s-rc"]


def test_retrying_a_session_that_is_not_flagged_starts_nothing(tmp_path):
    app = App(tmp_path)
    _write_runner_errors(app, {"s-also-new": (2, False)})
    assert app.post("/p/vr-foraging/flagged/s-also-new/retry").headers["location"] == (
        "/p/vr-foraging?note=not-flagged"
    )
    assert app.post("/p/vr-foraging/flagged/retry").headers["location"] == "/p/vr-foraging?note=not-flagged"
    assert app.popen.calls == []


def test_the_flagged_retries_need_the_form_token_and_same_origin(tmp_path):
    app = App(tmp_path)
    _write_runner_errors(app, {"s-new": (4, True)})
    for path in ("/p/vr-foraging/flagged/retry", "/p/vr-foraging/flagged/s-new/retry"):
        assert app.client.post(path, data={}, headers=ORIGIN).status_code == 403
        assert app.post(path, headers={"origin": "https://evil.example"}).status_code == 403
    assert app.popen.calls == []


SECTIONS = (
    "Workers",
    "Missing after 24 hours",
    "Flagged sessions",
    "Daily Teams report",
    "Recent runs",
    "Backlog",
    "Versions",
    "Settings",
)


def test_status_sections_present(tmp_path):
    app = App(tmp_path)
    _write_runner_errors(app, {"s-new": (4, True)})
    html = app.client.get("/p/vr-foraging").text
    missing = html[html.index('id="missing-h"') : html.index('id="flagged-h"')]
    assert '<td class="error">Runner error: could not process the session</td>' in missing  # s-new, flagged
    headings = [heading for heading in SECTIONS if f">{heading}</h2>" in html]
    assert headings == list(SECTIONS)
    assert sorted(headings, key=lambda heading: html.index(f">{heading}</h2>")) == list(SECTIONS)
    assert '<form method="post" action="/p/vr-foraging/pause">' in html
    assert '<form method="post" action="/p/vr-foraging/flagged/retry">' in html
    assert "Retry all flagged (1)</button>" in html and "Run now</button>" in html
    # One platform per deployment: no platform switcher; the header links the viewer.
    assert "<select" not in html and ">Open the viewer</a>" in html
    # No flagged session: no section.
    _write_runner_errors(app, {})
    assert "Flagged sessions" not in app.client.get("/p/vr-foraging").text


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
    html = client.get("/p/vr-foraging").text
    settings = html[html.index('id="settings-h"') :]
    assert '<dt class="mono">QC_RUNNER_TEAMS_WEBHOOK</dt>\n    <dd><span class="mono val">set</span>' in settings
    assert "Send a test</button>" in html
    # The query is not a secret: it is shown, as JSON.
    query = json.dumps(test_platform.query_filter, separators=(",", ":"))
    assert str(escape(query)) in settings
    assert "QC_RUNNER_REPORT_TIME" in settings and "08:00[America/Los_Angeles]" in settings
    assert "SyntheticProfile" in settings
    # The variables left unset show the value in effect, marked as a default (never "-").
    for name, shown in (
        ("QC_RUNNER_MAX_RUNTIME_HOURS", "6 (default)"),
        ("QC_RUNNER_WORKER_MEMORY_GB", "1.25 (default)"),
        ("QC_RUNNER_MOUNT_MEMORY_MB", "512 (default)"),
        ("QC_RUNNER_INTERVAL_MINUTES", "15 (default)"),
        ("QC_RUNNER_WORKERS", "1 (registry)"),
    ):
        assert f'<dt class="mono">{name}</dt>\n    <dd><span class="mono val">{shown}</span>' in settings, name
    for path in ("/p/vr-foraging", "/api/p/vr-foraging/status", "/api/p/vr-foraging/runs"):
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
    html = TestClient(app, follow_redirects=False).get(f"{base}/p/vr-foraging").text
    assert f'<code class="code mono">{line}</code>' in html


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
    app = App(tmp_path, popen=lambda command, **kwargs: _HeldProcess(lines, gate, fed))
    try:
        assert app.post("/p/vr-foraging/run").status_code == 303
        assert fed.wait(10)
        deadline = time.monotonic() + 10
        while (
            len([w for w in (app.service.manager.progress("vr-foraging") or {}).get("workers", []) if w["session_id"]])
            < 2
        ):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        html = app.client.get("/p/vr-foraging").text
        workers = html[html.index('id="workers-h"') : html.index('id="missing-h"')]
        assert workers.count("<tr>") == 3  # the header row and one row per worker
        assert '<td class="mono">s-worker-c</td>' in workers and '<td class="mono">s-worker-b</td>' in workers
        # The hooks app.js fills in while the run goes.
        for hook in (
            'id="workers-rows"',
            'id="workers-peak"',
            'id="state"',
            'id="progress-bar"',
            'id="progress-label"',
        ):
            assert hook in html, hook
        # The API carries everything the table needs (app.js rebuilds the rows from it every few seconds).
        status = app.client.get("/api/p/vr-foraging/status").json()
        running = status["running"]
        assert [set(w) for w in running["workers"]] == [{"slot", "session_id", "seconds", "last_peak_mb"}] * 2
        assert [(w["slot"], w["session_id"], w["last_peak_mb"]) for w in running["workers"]] == [
            (1, "s-worker-c", 600),
            (2, "s-worker-b", None),
        ]
        assert all(isinstance(w["seconds"], float) and w["seconds"] >= 0 for w in running["workers"])
        assert running["peak_mb"] == 600 and running["done"] == 1
        assert status["state"] == "Catching up" and status["state_tone"] == "running"
        assert status["coverage"]["readable"] == 5 and status["backlog"]["sessions"] == 3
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


def test_the_page_script_builds_no_html_from_data():
    script = (Path(__file__).resolve().parents[1] / "src/qc_runner/service/static/app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script and "outerHTML" not in script
    for hook in ("workers-rows", "workers-peak", "progress-bar", "progress-label", '"state"'):
        assert hook in script
