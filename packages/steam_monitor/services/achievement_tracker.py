"""Diff Steam achievements across debounce, game switches and failed final reads."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from ..achievement_times import achievement_time
from ..models import ActiveSession
from ..store import SteamStore, achievement_tracking
from .steam_client import SteamApiClient

logger = logging.getLogger(__name__)
Items = list[dict[str, Any]]
MAX_RECOVERY_TARGETS = 8
Notify = Callable[[ActiveSession, Items, dict[str, Any]], Awaitable[None]]


class AchievementTracker:
    def __init__(self, store: SteamStore, client: SteamApiClient, notify: Notify) -> None:
        self.store = store
        self.client = client
        self.notify = notify
        self.baselines: dict[tuple[str, str], set[str]] = {}
        self.last_poll: dict[tuple[str, str], float] = {}
        self._session_starts: dict[tuple[str, str], float] = {}
        self._recovered: dict[tuple[str, str], set[str] | None] = {}

    @staticmethod
    def _interval(cfg: dict[str, Any]) -> int:
        return max(30, int(cfg.get("achievement_poll_interval_seconds", 180) or 180))

    def start_cycle(self) -> None:
        self._recovered.clear()

    def prune(self, active: dict[str, ActiveSession]) -> None:
        for key, start in list(self._session_starts.items()):
            session = active.get(key[0])
            if session is None or session.game_id != key[1] or session.started_at != start:
                self.baselines.pop(key, None)
                self.last_poll.pop(key, None)
                self._session_starts.pop(key, None)

    async def _fetch(self, sid: str, game: str) -> set[str] | None:
        if (sid, game) in self._recovered:
            return self._recovered[sid, game]
        try:
            return await self.client.get_player_achievements(sid, game)
        except Exception as exc:
            logger.warning("Steam achievement lookup failed: %s", type(exc).__name__)
            return None

    async def _diff(
        self, current: set[str] | None, session: ActiveSession, row: dict[str, Any] | None,
        now: float, end: float | None = None,
    ) -> tuple[set[str], Items] | None:
        if current is None:
            return None
        names = set(current)
        if not row:
            return names, []  # A new session starts with a silent baseline.
        baseline = set(self.store.loads_json(row["baseline"], []))
        if end is not None and baseline and not names:
            # A blank list cannot confirm the final delta of a previously
            # nonempty library. Keep the durable checkpoint for a later read.
            return None
        times = current if isinstance(current, Mapping) else getattr(current, "unlock_times", {})
        fresh = []
        for name in sorted(names - baseline):
            stamp, source = achievement_time(times.get(name), now)
            if source == "steam" and (stamp < math.floor(session.started_at) or (end is not None and stamp > end)):
                continue
            fresh.append(name)
        items: Items = []
        if fresh:
            try:
                schema = await self.client.get_achievement_schema(session.game_id, lang="schinese")
            except Exception as exc:
                logger.warning("Steam achievement metadata unavailable: %s", type(exc).__name__)
                schema = {}
            for name in fresh:
                info = schema.get(name) or {}
                items.append({
                    "apiname": name, "display_name": str(info.get("display_name") or name),
                    "description": str(info.get("description") or ""), "icon": str(info.get("icon") or ""),
                    "percent": info.get("global_percent"), "unlocktime": times.get(name),
                })
            items.sort(key=lambda item: achievement_time(item["unlocktime"], now)[0], reverse=True)
        return names | baseline, items

    async def poll(self, session: ActiveSession, now: float, cfg: dict[str, Any], *, notify: bool) -> int:
        key = (session.steam_id, session.game_id)
        if self._session_starts.get(key) == session.started_at and key in self.last_poll:
            if now - self.last_poll[key] < self._interval(cfg):
                return 0
        row = await asyncio.to_thread(achievement_tracking.checkpoint, self.store, session)
        if self._session_starts.get(key) != session.started_at:
            self.last_poll.pop(key, None)
            self.baselines.pop(key, None)
            self._session_starts[key] = session.started_at
            if row:
                self.baselines[key] = set(self.store.loads_json(row["baseline"], []))
                self.last_poll[key] = row["checked_at"]
        if key in self.last_poll and now - self.last_poll[key] < self._interval(cfg):
            return 0
        diff = await self._diff(await self._fetch(*key), session, row, now)
        if diff is None:
            self.last_poll[key] = now
            return 0
        names, items = diff
        saved = await asyncio.to_thread(achievement_tracking.save_diff, self.store, session, names, items, now, final=False)
        if saved is None:
            return 0
        self.last_poll[key] = now
        self.baselines[key] = names
        if saved and notify:
            await self.notify(session, saved, cfg)
        return len(saved)

    async def prepare_close(self, session: ActiveSession, now: float, end: float) -> tuple[set[str], Items] | None:
        row = await asyncio.to_thread(achievement_tracking.checkpoint, self.store, session)
        if not row:
            return None
        current = await self._fetch(session.steam_id, session.game_id)
        return await self._diff(current, session, row, now, end)

    async def finish_close(
        self, session: ActiveSession, diff: tuple[set[str], Items] | None, now: float, cfg: dict[str, Any], *, notify: bool,
    ) -> int:
        if diff is None:
            await asyncio.to_thread(achievement_tracking.defer, self.store, session, now + self._interval(cfg))
            return 0
        saved = await asyncio.to_thread(achievement_tracking.save_diff, self.store, session, *diff, now, final=True)
        if saved and notify:
            await self.notify(session, saved, cfg)
        return len(saved or ())

    async def recover(
        self, now: float, cfg: dict[str, Any], monitored: set[str], reentered: set[tuple[str, str]],
    ) -> int:
        """Retry missed final reads silently. Do not replay old alerts into a changed audience."""
        self._recovered.clear()
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in await asyncio.to_thread(achievement_tracking.pending, self.store):
            key = row["steam_id"], row["game_id"]
            if key[0] not in monitored or (row["retry_at"] > now and key not in reentered):
                continue
            groups.setdefault(key, []).append(row)

        # Start with re-entered games, then oldest due attempts. One immutable
        # provider snapshot is diffed separately against each session window.
        targets = sorted(groups, key=lambda key: key not in reentered)
        count = 0
        for key in targets[:MAX_RECOVERY_TARGETS]:
            current = await self._fetch(*key)
            self._recovered[key] = current
            for row in groups[key]:
                session = ActiveSession.from_dict(row)
                diff = await self._diff(current, session, row, now, row["ended_at"])
                if diff is None:
                    interval = min(3600, self._interval(cfg) * 2 ** min(row["retry_count"], 7))
                    await asyncio.to_thread(achievement_tracking.defer, self.store, session, now + interval)
                else:
                    count += await self.finish_close(session, diff, now, cfg, notify=False)
        return count
