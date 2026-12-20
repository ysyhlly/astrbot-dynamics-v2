"""Steam notification receipts and one durable daily attempt state per group."""

from __future__ import annotations

import logging
from enum import Enum
from typing import Any

from ..store import SteamStore

_MAX_ATTEMPTS = 3


class Outcome(Enum):
    SENT = "sent"
    RETRY = "retry"
    STOP = "stop"


def outcome(result: Any) -> Outcome:
    if isinstance(result, Outcome):
        return result
    if isinstance(result, dict):
        if result.get("sent") is True:
            return Outcome.SENT
        if result.get("sent") is False and result.get("reason") in ("cooldown_active", "hourly_quota_exceeded"):
            return Outcome.RETRY
        return Outcome.STOP
    # Legacy direct callbacks return None after a successful send.
    return Outcome.SENT if result is None or result is True else Outcome.STOP


async def send_direct(sender: Any, target_umo: str, message: Any) -> Any:
    try:
        return await sender(target_umo, message)
    except Exception as exc:
        logging.getLogger(__name__).warning("Steam direct send unconfirmed (%s): %s", target_umo, type(exc).__name__)
        return False


class DailyPush:
    """Claim before invoking the sender. A lost receipt must not open another attempt."""

    def __init__(self, store: SteamStore, group_id: str, day: str) -> None:
        self.store = store
        self.day = day
        self.sent_key = f"rank_push_last_day:{group_id}"
        self.state_key = f"rank_push_attempt:{group_id}"
        self.attempt = 0

    def available(self) -> bool:
        if self.store.get_kv(self.sent_key) == self.day:
            return False
        day, _, state = (self.store.get_kv(self.state_key) or "").partition(":")
        if day != self.day:
            self.attempt = 0
            return True
        if not state.isdecimal():
            return False
        self.attempt = int(state)
        return self.attempt < _MAX_ATTEMPTS

    def claim(self) -> bool:
        with self.store.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if not self.available():
                return False
            self.attempt += 1
            self.store.set_kv(self.state_key, f"{self.day}:pending")
            return True

    def finish(self, result: Outcome) -> None:
        with self.store.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if self.store.get_kv(self.state_key) != f"{self.day}:pending":
                return
            if result is Outcome.SENT:
                self.store.set_kv(self.sent_key, self.day)
                self.store.set_kv(self.state_key, "")
            elif result is Outcome.RETRY:
                self.store.set_kv(self.state_key, f"{self.day}:{self.attempt}")
            else:
                self.store.set_kv(self.state_key, f"{self.day}:stop")
