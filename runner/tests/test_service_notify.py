"""Teams notifications: the Adaptive Card payloads, posted to a local fake webhook, and the URL kept secret."""

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from service_fakes import platform

from qc_runner.platforms import Notifications
from qc_runner.service import notify
from qc_runner.service.events import Events
from qc_runner.service.notify import EmailNotifier, Message, NotifyError, TeamsNotifier, adaptive_card
from qc_runner.service.store import Store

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
    assert card["body"][0]["text"] == "Test message from the AindVrForaging QC runner"
    assert webhook.url not in caplog.text and "secret" not in caplog.text


def test_a_card_with_id_lists_and_links(webhook):
    ids = [f"s{index}" for index in range(60)]
    message = Message(
        "AindVrForaging: daily QC report",
        ["A line."],
        facts={"QC'd": "400", "Runner errors": "60"},
        id_groups={"Runner errors": ids, "Empty": []},
        links=[("Open the status page", "http://runner.internal/p/AindVrForaging"), ("Open the viewer", "http://v/")],
        tone="attention",
    )
    TeamsNotifier(ENV).send(message)
    card = _content(webhook.posts[0])
    assert card["body"][0]["text"] == "AindVrForaging: daily QC report" and card["body"][0]["color"] == "Attention"
    assert card["body"][1]["text"] == "A line."
    facts = {fact["title"]: fact["value"] for fact in card["body"][2]["facts"]}
    assert facts == {"QC'd": "400", "Runner errors": "60"}
    assert card["body"][3]["text"] == "Runner errors" and card["body"][3]["weight"] == "Bolder"
    assert card["body"][4]["text"].startswith("s0 s1 ") and card["body"][4]["text"].endswith("(and 10 more)")
    assert len(card["body"]) == 5  # an empty id list is left out
    assert card["actions"] == [
        {"type": "Action.OpenUrl", "title": "Open the status page", "url": "http://runner.internal/p/AindVrForaging"},
        {"type": "Action.OpenUrl", "title": "Open the viewer", "url": "http://v/"},
    ]


def test_a_failed_post_never_reveals_the_url(webhook, tmp_path, caplog):
    webhook.status = 400
    store = Store(tmp_path / "state.sqlite")
    vrf = platform(tmp_path, notifications=Notifications("teams", "#qc", ENV))
    events = Events(store, {vrf.id: vrf})
    with caplog.at_level(logging.DEBUG):
        result = events.send(vrf.id, notify.test_message(vrf), "test")
        assert not result.sent and result.error and webhook.url not in result.error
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


def test_events_only_send_and_record(tmp_path):
    store = Store(tmp_path / "state.sqlite")
    vrf = platform(tmp_path, notifications=Notifications("teams", "#qc", ENV))
    events = Events(store, {vrf.id: vrf})
    assert not hasattr(events, "emit")
    assert not hasattr(store, "toggles")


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
