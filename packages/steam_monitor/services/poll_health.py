"""Track observed Steam status separately from attempts, including across reloads."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..models import ActiveSession

_KEY = "summaries_health_v1"
NETWORK_ERROR = "Steam 连接失败或超时，玩家状态暂时未知"


def stale_gap(cfg: dict[str, Any]) -> float:
    return max(600, 4 * int(cfg.get("poll_interval_seconds", 60) or 60),
               2 * int(cfg.get("exit_debounce_seconds", 180) or 0))


def _route(cfg: dict[str, Any]) -> str:
    values = [str(cfg.get(k) or "") for k in ("steam_api_key", "steam_api_base", "enable_proxy", "proxy_url")]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()[:24]


class PollHealth:
    def __init__(self) -> None:
        self.attempt = 0.0
        self.success = 0.0
        self.retry_at = 0.0
        self.denied = 0
        self.network_failures = 0
        self.route = ""
        self.error = ""
        self.confirmed: dict[str, float] = {}
        self.failed: set[str] = set()

    def restore(self, store: Any, cfg: dict[str, Any]) -> None:
        self.__init__()
        try:
            data = json.loads(store.get_kv(_KEY) or "{}")
            self.success = float(data.get("success") or 0)
            self.attempt = float(data.get("attempt") or 0)
            if data.get("route") == _route(cfg):
                self.route = data["route"]
                self.denied = max(0, min(6, int(data.get("denied") or 0)))
                self.network_failures = max(0, min(5, int(data.get("network_failures") or 0)))
                self.retry_at = min(self.attempt + 3600, float(data.get("retry_at") or 0))
                self.error = self._message(data.get("code"))
        except (TypeError, ValueError, AttributeError, OverflowError):
            self.__init__()
        # Existing installations also have durable timestamps on active sessions.
        sessions = store.list_active_sessions()
        self.success = max([self.success] + [s.last_seen_at for s in sessions])
        self.confirmed = {s.steam_id: s.last_seen_at for s in sessions}

    @staticmethod
    def _message(code: Any) -> str:
        if code in (401, 403):
            return f"Steam 拒绝访问（HTTP {code}），请检查 API Key 或访问权限"
        if code == "network":
            return NETWORK_ERROR
        return "部分或全部玩家状态暂时未知" if code else ""

    def backing_off(self, cfg: dict[str, Any], now: float) -> bool:
        return bool(self.attempt <= now < self.retry_at and self.route == _route(cfg))

    def record(
        self, store: Any, cfg: dict[str, Any], now: float, good: set[str], failed: set[str], reason: str,
    ) -> None:
        route = _route(cfg)
        self.attempt = now
        self.failed = set(failed)
        self.confirmed = {sid: now if sid in good else self.confirmed.get(sid, 0.0) for sid in good | failed}
        if good:
            self.success = now
        code = next((n for n in (401, 403) if f"HTTP {n}" in reason and failed), int(bool(failed)))
        if failed and not good and reason == NETWORK_ERROR:
            code = "network"
        # Count whole failed polls, not individual request retries or absent players.
        # Any confirmed player keeps the normal cadence for the healthy subset.
        if self.route != route:
            self.denied = self.network_failures = 0
        self.denied = min(6, self.denied + 1) if code in (401, 403) and not good else 0
        self.network_failures = min(5, self.network_failures + 1) if code == "network" else 0
        if self.denied:
            self.retry_at = now + min(3600, 300 * 2 ** (self.denied - 1))
        elif self.network_failures >= 2:
            self.retry_at = now + min(900, 120 * 2 ** (self.network_failures - 2))
        else:
            self.retry_at = 0.0
        self.route, self.error = route, self._message(code)
        store.set_kv(_KEY, json.dumps({
            "success": self.success, "attempt": now, "denied": self.denied,
            "retry_at": self.retry_at, "route": route, "code": code, "network_failures": self.network_failures,
        }))

    def current(self, sid: str, cfg: dict[str, Any], now: float, session: ActiveSession | None = None) -> bool:
        if sid in self.failed or not cfg.get("enabled", True):
            return False
        if self.route and self.route != _route(cfg):
            return False
        if session is not None:
            if session.state != "playing" or session.consecutive_failures:
                return False
            seen = session.last_seen_at
        else:
            seen = self.confirmed.get(sid, 0.0)
        return bool(seen > 0 and 0 <= now - seen <= stale_gap(cfg))
