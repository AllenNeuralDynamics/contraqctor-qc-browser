"""Sends the notification of an event when its toggle is on, and records the outcome of the last attempt."""

import json
import logging

from qc_runner.platforms import Platform
from qc_runner.service.notify import Message, Notifier, NotifyError, notifier_for
from qc_runner.service.store import EVENTS, Store, now

logger = logging.getLogger(__name__)

LAST_KEY = "notify.last"


class Events:
    def __init__(self, store: Store, platforms: dict[str, Platform], notifiers: dict[str, Notifier] | None = None):
        self.store = store
        self.platforms = platforms
        self.notifiers = notifiers or {platform_id: notifier_for(p) for platform_id, p in platforms.items()}

    def notifier(self, platform_id: str) -> Notifier:
        return self.notifiers[platform_id]

    def send(self, platform_id: str, message: Message, event: str) -> bool:
        """Sends a message; returns whether it was sent. A failure is logged (without the URL) and recorded."""
        notifier = self.notifier(platform_id)
        try:
            notifier.send(message)
        except (NotifyError, NotImplementedError) as error:
            logger.warning("Could not send the %s notification of %s: %s", event, platform_id, error)
            self._record(platform_id, event, str(error))
            return False
        except Exception as error:
            # An unexpected error's text could hold the channel's secret: log and keep its type only.
            reason = f"Could not send ({type(error).__name__})."
            logger.warning("Could not send the %s notification of %s: %s", event, platform_id, reason)
            self._record(platform_id, event, reason)
            return False
        logger.info("Sent the %s notification of %s.", event, platform_id)
        self._record(platform_id, event, None)
        return True

    def emit(self, platform_id: str, event: str, message: Message) -> bool:
        """Sends the message of an event if the event is on and the channel configured; returns whether it was sent."""
        if event not in EVENTS:
            raise ValueError(f"unknown event {event!r}")
        if not self.store.toggles(platform_id).get(event):
            return False
        if not self.notifier(platform_id).configured:
            logger.info("Not sending the %s notification of %s: no channel configured.", event, platform_id)
            return False
        return self.send(platform_id, message, event)

    def _record(self, platform_id: str, event: str, error: str | None) -> None:
        self.store.set_setting(
            platform_id, LAST_KEY, json.dumps({"when": now().isoformat(), "event": event, "error": error})
        )

    def last(self, platform_id: str) -> dict | None:
        value = self.store.setting(platform_id, LAST_KEY)
        return json.loads(value) if value else None
