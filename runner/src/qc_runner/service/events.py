"""Sends a platform's messages (the daily report and its test) and records the outcome of the last attempt.

There are no per-event notifications: everything worth telling is in the daily report (:mod:`.report`).
"""

import json
import logging
from dataclasses import dataclass

from qc_runner.platforms import Platform
from qc_runner.service.notify import Message, Notifier, NotifyError, notifier_for
from qc_runner.service.store import Store, now

logger = logging.getLogger(__name__)

LAST_KEY = "notify.last"


@dataclass(frozen=True)
class SendResult:
    """The outcome of a send: true when it was sent; otherwise ``error`` is the scrubbed reason (never the URL)."""

    error: str | None = None

    @property
    def sent(self) -> bool:
        return self.error is None

    def __bool__(self) -> bool:
        return self.sent


class Events:
    def __init__(self, store: Store, platforms: dict[str, Platform], notifiers: dict[str, Notifier] | None = None):
        self.store = store
        self.platforms = platforms
        self.notifiers = notifiers or {platform_id: notifier_for(p) for platform_id, p in platforms.items()}

    def notifier(self, platform_id: str) -> Notifier:
        return self.notifiers[platform_id]

    def send(self, platform_id: str, message: Message, event: str) -> SendResult:
        """Sends a message; returns whether it was sent, with the scrubbed reason when not (so a caller never reads
        it back from the shared "last message" record). A failure is logged (without the URL) and recorded."""
        notifier = self.notifier(platform_id)
        try:
            notifier.send(message)
        except (NotifyError, NotImplementedError) as error:
            reason = notifier.scrub(str(error))
            logger.warning("Could not send the %s message of %s: %s", event, platform_id, reason)
            self._record(platform_id, event, reason)
            return SendResult(reason)
        except Exception as error:
            # An unexpected error's text could hold the channel's secret: log and keep its type only.
            reason = f"Could not send ({type(error).__name__})."
            logger.warning("Could not send the %s message of %s: %s", event, platform_id, reason)
            self._record(platform_id, event, reason)
            return SendResult(reason)
        logger.info("Sent the %s message of %s.", event, platform_id)
        self._record(platform_id, event, None)
        return SendResult()

    def _record(self, platform_id: str, event: str, error: str | None) -> None:
        self.store.set_setting(
            platform_id, LAST_KEY, json.dumps({"when": now().isoformat(), "event": event, "error": error})
        )

    def last(self, platform_id: str) -> dict | None:
        value = self.store.setting(platform_id, LAST_KEY)
        return json.loads(value) if value else None
