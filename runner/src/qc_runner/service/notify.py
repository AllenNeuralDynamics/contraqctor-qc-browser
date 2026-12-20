"""Notifications: a small :class:`Notifier` interface, Microsoft Teams through a Workflows webhook, and the cards.

The Teams channel is a Workflows flow, "Post to a channel when a webhook request is received", whose URL is read from
the environment variable the platform config names. The URL is a secret: it is never logged, shown or stored, and it
is scrubbed from any error message.
"""

import abc
import datetime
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
"""Most session ids listed in a card; the rest are counted."""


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


class Message:
    """A channel-neutral message: a title, an optional tone, lines of text, facts, session ids and a link."""

    def __init__(
        self,
        title: str,
        lines: Iterable[str] = (),
        *,
        facts: dict[str, str] | None = None,
        ids: Iterable[str] = (),
        link: tuple[str, str] | None = None,
        tone: str = "default",
    ):
        self.title = title
        self.lines = list(lines)
        self.facts = dict(facts or {})
        self.ids = list(ids)
        self.link = link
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
    if message.ids:
        shown = message.ids[:MAX_IDS]
        text = " ".join(shown)
        if len(message.ids) > MAX_IDS:
            text += f" (and {len(message.ids) - MAX_IDS} more)"
        body.append({"type": "TextBlock", "text": text, "wrap": True, "fontType": "Monospace", "size": "Small"})
    card: dict[str, Any] = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": body,
    }
    if message.link is not None:
        card["actions"] = [{"type": "Action.OpenUrl", "title": message.link[0], "url": message.link[1]}]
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

    def _scrub(self, text: str) -> str:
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
            raise NotifyError(f"Teams answered HTTP {error.code} {self._scrub(str(error.reason))}") from None
        except urllib.error.URLError as error:
            raise NotifyError(f"Could not reach Teams: {self._scrub(str(error.reason))}") from None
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


# The messages of each event.


def _when(value: datetime.datetime | None) -> str:
    return value.astimezone().strftime("%d %b %H:%M") if value else "-"


def test_message(platform: Platform) -> Message:
    return Message(
        f"Test message from the {platform.name} QC runner",
        ["If you can read this, the runner's notifications reach this channel."],
        tone="good",
    )


def runner_errors_message(platform: Platform, run: Any, link: str | None) -> Message:
    return Message(
        f"{platform.name}: run {run.id} ended with {run.runner_errors} runner errors",
        ["The runner could not process these sessions; Retry failed on the status page runs them again."],
        facts={
            "Started": _when(run.started),
            "Sessions processed": str(run.sessions_processed),
            "Problems": str(run.problems),
        },
        ids=run.failing_ids,
        link=("Open the run", link) if link else None,
        tone="attention",
    )


def could_not_start_message(platform: Platform, run: Any, reason: str, link: str | None) -> Message:
    facts = {"Started": _when(run.started), "Trigger": run.trigger}
    if run.exit_code is not None:
        facts["Exit code"] = str(run.exit_code)
    return Message(
        f"{platform.name}: run {run.id} could not start or was stopped",
        [reason],
        facts=facts,
        ids=run.failing_ids,
        link=("Open the run", link) if link else None,
        tone="attention",
    )


def unsupported_version_message(platform: Platform, versions: dict[str, int], link: str | None) -> Message:
    return Message(
        f"{platform.name}: sessions arrived with a version this runner can't read",
        ["They are left out of the backlog and of the nightly run (qc-runner run --include-unsupported runs them)."],
        facts={version: f"{count} sessions" for version, count in sorted(versions.items())},
        link=("Open the status page", link) if link else None,
        tone="warning",
    )


def daily_summary_message(platform: Platform, by_rig: dict[str, int], since: datetime.datetime) -> Message:
    total = sum(by_rig.values())
    lines = [f"{total} sessions QC'd since {_when(since)} have failed or error results."] if total else []
    return Message(
        f"{platform.name}: daily summary of new problems",
        lines or ["No new problems since the last run."],
        facts={rig: str(count) for rig, count in by_rig.items()},
    )
