"""Teams notifications: the Adaptive Card payloads, posted to a local fake webhook, and the URL kept secret."""

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from service_fakes import day, platform

from qc_runner.platforms import Notifications
from qc_runner.service import notify
from qc_runner.service.events import Events
from qc_runner.service.notify import EmailNotifier, Message, NotifyError, TeamsNotifier, adaptive_card
from qc_runner.service.store import Run, Store

SECRET_PATH = "/workflows/0123secret-signature/triggers/manual/paths/invoke"
ENV = "TEST_TEAMS_WEBHOOK"


class FakeWebhook:
    """A local HTTP server standing in for the Teams Workflows trigger."""

    def __init__(self):
        self.posts: list[dict] = []
        self.status = 202
        webhook = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                webhook.posts.append(
                    {
                        "path": self.path,
                        "type": self.headers["Content-Type"],
                        "body": json.loads(self.rfile.read(length)),
                    }
                )
                self.send_response(webhook.status)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}{SECRET_PATH}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def webhook(monkeypatch):
    server = FakeWebhook()
    monkeypatch.setenv(ENV, server.url)
    yield server
    server.close()


def _content(post: dict) -> dict:
    [attachment] = post["body"]["attachments"]
    assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    return attachment["content"]


def test_a_test_card_is_posted_as_an_adaptive_card(webhook, tmp_path, caplog):
    vrf = platform(tmp_path)
    with caplog.at_level(logging.DEBUG):
        TeamsNotifier(ENV).send(notify.test_message(vrf))
    [post] = webhook.posts
    assert post["path"] == SECRET_PATH and post["type"] == "application/json"
    assert post["body"]["type"] == "message"
    card = _content(post)
    assert card["type"] == "AdaptiveCard" and card["version"] == "1.4"
    assert card["$schema"] == "http://adaptivecards.io/schemas/adaptive-card.json"
    assert card["body"][0]["text"] == "Test message from the VR Foraging QC runner"
    assert webhook.url not in caplog.text and "secret" not in caplog.text


def _run(**fields) -> Run:
    base = {"id": 7, "platform": "vr-foraging", "trigger": "nightly", "status": "finished", "started": day(1)}
    return Run(**{**base, **fields})


def test_event_cards(webhook, tmp_path):
    vrf = platform(tmp_path)
    teams = TeamsNotifier(ENV)
    ids = [f"s{index}" for index in range(60)]
    run = _run(runner_errors=60, failing_ids=ids, sessions_processed=400, problems=90)
    teams.send(notify.runner_errors_message(vrf, run, "http://runner.internal/p/vr-foraging/runs/7"))
    teams.send(notify.could_not_start_message(vrf, _run(status="failed", exit_code=1), "Lock held.", None))
    teams.send(notify.unsupported_version_message(vrf, {"0.1.0": 3}, None))
    teams.send(notify.daily_summary_message(vrf, {"4C": 2, "5A": 1}, day(1)))
    errors, stopped, versions, summary = (_content(post) for post in webhook.posts)

    assert errors["body"][0]["text"] == "VR Foraging: run 7 ended with 60 runner errors"
    assert errors["body"][0]["color"] == "Attention"
    facts = {fact["title"]: fact["value"] for fact in errors["body"][2]["facts"]}
    assert facts["Sessions processed"] == "400" and facts["Problems"] == "90"
    assert errors["body"][3]["text"].startswith("s0 s1 ") and errors["body"][3]["text"].endswith("(and 10 more)")
    assert errors["actions"] == [
        {"type": "Action.OpenUrl", "title": "Open the run", "url": "http://runner.internal/p/vr-foraging/runs/7"}
    ]
    assert stopped["body"][1]["text"] == "Lock held."
    assert {"title": "Exit code", "value": "1"} in stopped["body"][2]["facts"]
    assert "actions" not in stopped
    assert versions["body"][2]["facts"] == [{"title": "0.1.0", "value": "3 sessions"}]
    assert summary["body"][1]["text"].startswith("3 sessions QC'd since")
    assert summary["body"][2]["facts"] == [{"title": "4C", "value": "2"}, {"title": "5A", "value": "1"}]


def test_a_failed_post_never_reveals_the_url(webhook, tmp_path, caplog):
    webhook.status = 400
    store = Store(tmp_path / "state.sqlite")
    vrf = platform(tmp_path, notifications=Notifications("teams", "#qc", ENV))
    events = Events(store, {vrf.id: vrf})
    with caplog.at_level(logging.DEBUG):
        assert events.send(vrf.id, notify.test_message(vrf), "test") is False
    last = events.last(vrf.id)
    assert last["error"] == "Teams answered HTTP 400 Bad Request"
    assert webhook.url not in caplog.text and SECRET_PATH not in caplog.text
    assert webhook.url not in json.dumps(last)


def test_a_connection_error_is_scrubbed(monkeypatch):
    url = "http://127.0.0.1:9/hooks/very-secret-token"
    monkeypatch.setenv(ENV, url)
    with pytest.raises(NotifyError) as raised:
        TeamsNotifier(ENV, timeout=2).send(Message("x"))
    assert "very-secret-token" not in str(raised.value)


def test_an_unset_webhook_is_not_configured(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    teams = TeamsNotifier(ENV)
    assert not teams.configured
    assert teams.missing == f"set {ENV} to the Workflows webhook URL"
    with pytest.raises(NotifyError, match="not configured"):
        teams.send(Message("x"))


def test_email_is_a_stub():
    email = EmailNotifier()
    assert not email.configured
    with pytest.raises(NotImplementedError):
        email.send(Message("x"))


def test_events_respect_the_toggles(webhook, tmp_path):
    store = Store(tmp_path / "state.sqlite")
    vrf = platform(tmp_path, notifications=Notifications("teams", "#qc", ENV))
    events = Events(store, {vrf.id: vrf})
    assert store.toggles(vrf.id) == {
        "runner_errors": True,
        "could_not_start": True,
        "unsupported_version": True,
        "daily_summary": False,
    }
    assert events.emit(vrf.id, "daily_summary", Message("summary")) is False
    assert events.emit(vrf.id, "runner_errors", Message("errors")) is True
    store.set_toggles(vrf.id, ["daily_summary"])
    assert events.emit(vrf.id, "runner_errors", Message("errors")) is False
    assert events.emit(vrf.id, "daily_summary", Message("summary")) is True
    assert [_content(post)["body"][0]["text"] for post in webhook.posts] == ["errors", "summary"]
    with pytest.raises(ValueError):
        events.emit(vrf.id, "nope", Message("x"))


def test_adaptive_card_without_extras():
    payload = adaptive_card(Message("Just a title"))
    card = payload["attachments"][0]["content"]
    assert card["body"] == [
        {
            "type": "TextBlock",
            "text": "Just a title",
            "weight": "Bolder",
            "size": "Medium",
            "wrap": True,
            "color": "Default",
        }
    ]
    assert payload["attachments"][0]["contentUrl"] is None
