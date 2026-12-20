"""Messages: a small :class:`Notifier` interface, Microsoft Teams through a Workflows webhook, and the card layout.

The only messages are the daily report (:mod:`qc_runner.service.report`) and its "Send a test".

The Teams channel is a Workflows flow, "Post to a channel when a webhook request is received", whose URL is read from
the environment variable the platform config names. The URL is a secret: it is never logged, shown or stored, and it
is scrubbed from any error message.
"""

import abc
import json
import logging
import os
import urllib.error
import urllib.request
from collections.abc import Iterable
from typing import Any

from qc_runner.platforms import Platform

logger = logging.getLogger(__name__)

MAX_IDS = 50
"""Most session ids listed in a card's id list; the rest are counted."""


class NotifyError(RuntimeError):
    """A message could not be sent. Its text never holds the webhook URL."""


class Notifier(abc.ABC):
    """A notification channel."""

    kind: str = ""

    @property
    @abc.abstractmethod
    def configured(self) -> bool:
        """Whether the channel has what it needs to send (for Teams, its webhook URL)."""

    @property
    def missing(self) -> str:
        """What to configure when the channel is not configured."""
        return ""

    @abc.abstractmethod
    def send(self, message: "Message") -> None:
        """Sends a message.

        Raises:
            NotifyError: If it could not be sent.
        """

    def scrub(self, text: str) -> str:
        """``text`` without the channel's secrets (for error messages that are logged or stored)."""
        return text


class Message:
    """A channel-neutral message: a title, an optional tone, lines of text, facts, labelled lists of session ids
    and links."""

    def __init__(
        self,
        title: str,
        lines: Iterable[str] = (),
        *,
        facts: dict[str, str] | None = None,
        id_groups: dict[str, list[str]] | None = None,
        links: Iterable[tuple[str, str]] = (),
        tone: str = "default",
    ):
        self.title = title
        self.lines = list(lines)
        self.facts = dict(facts or {})
        self.id_groups = {label: list(ids) for label, ids in (id_groups or {}).items() if ids}
        self.links = list(links)
        self.tone = tone


def adaptive_card(message: Message) -> dict[str, Any]:
    """The Teams Workflows payload for a message: an Adaptive Card 1.4 in a ``message`` attachment."""
    color = {"attention": "Attention", "warning": "Warning", "good": "Good"}.get(message.tone, "Default")
    body: list[dict[str, Any]] = [
        {"type": "TextBlock", "text": message.title, "weight": "Bolder", "size": "Medium", "wrap": True, "color": color}
    ]
    body += [{"type": "TextBlock", "text": line, "wrap": True, "spacing": "Small"} for line in message.lines]
    if message.facts:
        body.append({"type": "FactSet", "facts": [{"title": k, "value": v} for k, v in message.facts.items()]})
    for label, ids in message.id_groups.items():
        text = " ".join(ids[:MAX_IDS])
        if len(ids) > MAX_IDS:
            text += f" (and {len(ids) - MAX_IDS} more)"
        body.append({"type": "TextBlock", "text": label, "wrap": True, "weight": "Bolder", "spacing": "Medium"})
        body.append({"type": "TextBlock", "text": text, "wrap": True, "fontType": "Monospace", "size": "Small"})
    card: dict[str, Any] = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": body,
    }
    if message.links:
        card["actions"] = [{"type": "Action.OpenUrl", "title": title, "url": url} for title, url in message.links]
    return {
        "type": "message",
        "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}
        ],
    }


class TeamsNotifier(Notifier):
    """Posts Adaptive Cards to a Teams Workflows webhook whose URL is in the environment variable ``url_env``."""

    kind = "teams"

    def __init__(self, url_env: str | None, timeout: float = 15.0):
        self.url_env = url_env
        self.timeout = timeout

    @property
    def _url(self) -> str | None:
        return os.environ.get(self.url_env) if self.url_env else None

    @property
    def configured(self) -> bool:
        return bool(self._url)

    @property
    def missing(self) -> str:
        return f"set {self.url_env} to the Workflows webhook URL" if self.url_env else "no webhook_env in the config"

    def scrub(self, text: str) -> str:
        url = self._url
        return text.replace(url, "<webhook URL>") if url else text

    def send(self, message: Message) -> None:
        url = self._url
        if not url:
            raise NotifyError(f"Teams is not configured: {self.missing}.")
        data = json.dumps(adaptive_card(message)).encode()
        # Everything that sees the URL is in the try, and no error is chained (``from None``): a traceback of a
        # malformed URL would print it.
        try:
            request = urllib.request.Request(
                url, data=data, headers={"Content-Type": "application/json"}, method="POST"
            )
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            raise NotifyError(f"Teams answered HTTP {error.code} {self.scrub(str(error.reason))}") from None
        except urllib.error.URLError as error:
            raise NotifyError(f"Could not reach Teams: {self.scrub(str(error.reason))}") from None
        except ValueError:
            raise NotifyError(f"The webhook URL in {self.url_env} is not a valid URL.") from None
        except Exception as error:
            # Other errors may quote the URL in pieces the scrub cannot find: give the type only.
            raise NotifyError(f"Could not post to Teams ({type(error).__name__}).") from None
        if not 200 <= status < 300:
            raise NotifyError(f"Teams answered HTTP {status}")


class EmailNotifier(Notifier):
    """Email over SMTP: not implemented yet; here so the interface has a second channel to grow into."""

    kind = "email"

    def __init__(self, *args: Any, **kwargs: Any):
        pass

    @property
    def configured(self) -> bool:
        return False

    @property
    def missing(self) -> str:
        return "email is not implemented yet"

    def send(self, message: Message) -> None:
        raise NotImplementedError("Email notifications are not implemented yet.")


def notifier_for(platform: Platform) -> Notifier:
    channel = platform.notifications.channel
    if channel == "teams":
        return TeamsNotifier(platform.notifications.webhook_env)
    if channel == "email":
        return EmailNotifier()
    raise ValueError(f"Unknown notification channel {channel!r} for platform {platform.id}")


# The test message.


def test_message(platform: Platform) -> Message:
    return Message(
        f"Test message from the {platform.name} QC runner",
        ["If you can read this, the runner's daily report reaches this channel."],
        tone="good",
    )
