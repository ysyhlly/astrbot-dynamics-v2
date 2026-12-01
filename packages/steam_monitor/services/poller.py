"""Background Steam polling engine, achievement tracker, notification delivery, and context injector."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..models import ActiveSession, PlayerStatus, SessionEvent
from ..store import SteamStore
from .card_renderer import render_status_card_file
from .state_machine import apply_poll_observation, end_game_tip, format_duration, should_skip_game
from .steam_client import SteamApiClient

logger = logging.getLogger("steam_monitor.poller")

SendCallback = Callable[[str, str, Path | None], Awaitable[None]]


def derive_scoped_group_id(umo: str, group_id: str = "") -> str:
    """Derive adapter-scoped group key (e.g. ``adapter:123456``) matching live v1 DB."""
    raw_umo = str(umo or "").strip()
    raw_gid = str(group_id or "").strip()
    if raw_umo:
        parts = raw_umo.split(":", 2)
        if len(parts) == 3 and parts[2].strip():
            return f"{parts[0].strip()}:{parts[2].strip()}"
    return raw_gid


class SteamPollerService:
    """Cancellation-safe Steam status & achievement polling engine."""

    def __init__(
        self,
        store: SteamStore,
        client: SteamApiClient,
        config_getter: Callable[[], dict[str, Any]],
        cards_dir: Path,
        *,
        send_callback: SendCallback | None = None,
    ) -> None:
        self.store = store
        self.client = client
        self._config_getter = config_getter
        self.cards_dir = Path(cards_dir)
        self._send_callback = send_callback

        self._poll_task: asyncio.Task[Any] | None = None
        self._poll_lock = asyncio.Lock()
        self._running = False
        self.last_poll_at: float = 0.0
        self.last_error: str = ""
        self.last_statuses: dict[str, PlayerStatus] = {}
        self._ach_baselines: dict[tuple[str, str], set[str]] = {}
        self._ach_last_poll: dict[tuple[str, str], float] = {}

    def _cfg(self) -> dict[str, Any]:
        c = self._config_getter()
        return c if isinstance(c, dict) else {}

    @property
    def is_polling(self) -> bool:
        return bool(self._running and self._poll_task is not None and not self._poll_task.done())

    def set_send_callback(self, callback: SendCallback | None) -> None:
        self._send_callback = callback

    def start(self) -> bool:
        """Start background polling task if an event loop is running."""
        if self.is_polling:
            return True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._running = True
        self._poll_task = loop.create_task(self._poll_loop(), name="steam_monitor_poller")
        return True

    async def stop(self) -> None:
        """Cancel and await background polling task cleanly."""
        self._running = False
        task, self._poll_task = self._poll_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await self.client.aclose()

    def stop_sync(self) -> None:
        """Best-effort synchronous cancellation for non-async dispose paths."""
        self._running = False
        task, self._poll_task = self._poll_task, None
        if task is not None and not task.done():
            task.cancel()

    async def _poll_loop(self) -> None:
        try:
            while self._running:
                cfg = self._cfg()
                interval = max(15, int(cfg.get("poll_interval_seconds", 60) or 60))
                if bool(cfg.get("enabled", True)) and str(cfg.get("steam_api_key") or "").strip():
                    try:
                        await self.poll_once(notify=True)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.last_error = str(exc)
                        logger.warning("Steam poll cycle failed: %s", exc)
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise

    async def poll_once(self, *, notify: bool = True, now: float | None = None) -> dict[str, Any]:
        """Run one full status + optional achievement poll cycle."""
        async with self._poll_lock:
            now_ts = float(now if now is not None else time.time())
            cfg = self._cfg()
            sids = await asyncio.to_thread(self.store.list_monitored_steam_ids)
            if not sids:
                self.last_poll_at = now_ts
                self.last_error = ""
                return {
                    "polled": 0,
                    "online_count": 0,
                    "playing_count": 0,
                    "failed_count": 0,
                    "events": [],
                    "achievements_unlocked": 0,
                    "last_poll_at": now_ts,
                }

            statuses, failed_sids = await self.client.get_player_summaries(sids)
            debounce = max(0, int(cfg.get("exit_debounce_seconds", 180) or 0))
            filter_mode = str(cfg.get("game_filter_mode") or "全部游戏")
            filter_ids = str(cfg.get("game_filter_ids") or "")

            active_map = {s.steam_id: s for s in await asyncio.to_thread(self.store.list_active_sessions)}
            emitted_events: list[dict[str, Any]] = []
            ach_unlocked_total = 0

            for sid in sids:
                cur_session = active_map.get(sid)
                if sid in failed_sids:
                    next_sess, _ = apply_poll_observation(
                        cur_session, None, now=now_ts, steam_id=sid, api_ok=False, debounce_seconds=debounce
                    )
                    if next_sess is not None:
                        await asyncio.to_thread(self.store.upsert_active_session, next_sess)
                    continue

                ps = statuses.get(sid)
                if ps is None:
                    continue
                self.last_statuses[sid] = ps
                binding = await asyncio.to_thread(self.store.get_binding, sid)
                display_name = (binding.nickname if binding and binding.nickname else ps.persona_name) or sid
                await asyncio.to_thread(
                    self.store.upsert_binding,
                    sid,
                    last_persona_name=ps.persona_name,
                    last_avatar_url=ps.avatar_url,
                )

                obs_gid = ps.game_id
                obs_gname = ps.game_name or ""
                if obs_gid and should_skip_game(filter_mode, filter_ids, obs_gid):
                    obs_gid = None
                    obs_gname = ""
                elif obs_gid:
                    obs_gname = await self.client.get_game_name(obs_gid, fallback=obs_gname)

                next_sess, events = apply_poll_observation(
                    cur_session,
                    obs_gid,
                    now=now_ts,
                    steam_id=sid,
                    game_name=obs_gname,
                    player_name=display_name,
                    avatar_url=ps.avatar_url,
                    api_ok=True,
                    debounce_seconds=debounce,
                )
                if next_sess is not None:
                    await asyncio.to_thread(self.store.upsert_active_session, next_sess)
                    active_map[sid] = next_sess
                elif cur_session is not None:
                    await asyncio.to_thread(self.store.delete_active_session, sid)
                    active_map.pop(sid, None)

                for ev in events:
                    if ev.kind == "closed" and ev.ended_at is not None:
                        await asyncio.to_thread(
                            self.store.record_play_session,
                            steam_id=ev.steam_id,
                            game_id=ev.game_id,
                            game_name=ev.game_name,
                            started_at=ev.started_at,
                            ended_at=ev.ended_at,
                            duration_sec=ev.duration_sec,
                            source="live",
                        )
                    emitted_events.append(
                        {
                            "kind": ev.kind,
                            "steam_id": ev.steam_id,
                            "player_name": ev.player_name or display_name,
                            "game_id": ev.game_id,
                            "game_name": ev.game_name,
                            "duration_sec": ev.duration_sec,
                        }
                    )
                    if notify:
                        await self._dispatch_session_notification(ev, cfg)

                # Optional achievement diff polling while actively playing
                if bool(cfg.get("enable_achievement_poll", False)) and next_sess is not None and next_sess.state == "playing":
                    ach_unlocked_total += await self._poll_player_achievements(next_sess, now_ts, cfg, notify=notify)

            self.last_poll_at = now_ts
            self.last_error = ""
            online_count = sum(1 for sid in sids if (st := self.last_statuses.get(sid)) and st.is_online)
            playing_count = sum(1 for s in active_map.values() if s.state == "playing")
            if cfg.get("detailed_poll_log"):
                logger.info(
                    "Steam poll ok: polled=%d online=%d playing=%d events=%d ach=%d",
                    len(sids),
                    online_count,
                    playing_count,
                    len(emitted_events),
                    ach_unlocked_total,
                )
            return {
                "polled": len(sids),
                "online_count": online_count,
                "playing_count": playing_count,
                "failed_count": len(failed_sids),
                "events": emitted_events,
                "achievements_unlocked": ach_unlocked_total,
                "last_poll_at": now_ts,
            }

    async def _poll_player_achievements(
        self,
        session: ActiveSession,
        now_ts: float,
        cfg: dict[str, Any],
        *,
        notify: bool,
    ) -> int:
        key = (session.steam_id, session.game_id)
        interval = max(30, int(cfg.get("achievement_poll_interval_seconds", 180) or 180))
        last_t = self._ach_last_poll.get(key, 0.0)
        if last_t > 0.0 and (now_ts - last_t) < interval:
            return 0
        self._ach_last_poll[key] = now_ts
        current = await self.client.get_player_achievements(session.steam_id, session.game_id)
        if current is None:
            return 0
        baseline = self._ach_baselines.get(key)
        if baseline is None:
            self._ach_baselines[key] = set(current)
            return 0
        newly = sorted(current - baseline)
        self._ach_baselines[key] = set(current)
        if not newly:
            return 0
        schema = await self.client.get_achievement_schema(session.game_id, lang="schinese")
        items: list[dict[str, Any]] = []
        for api_name in newly[:10]:
            info = schema.get(api_name) or {}
            items.append(
                {
                    "apiname": api_name,
                    "display_name": str(info.get("display_name") or api_name),
                    "description": str(info.get("description") or ""),
                    "icon": str(info.get("icon") or ""),
                    "percent": info.get("global_percent"),
                }
            )
        await asyncio.to_thread(
            self.store.record_achievement_events,
            steam_id=session.steam_id,
            player_name=session.player_name or session.steam_id,
            game_id=session.game_id,
            game_name=session.game_name,
            achievements=items,
            unlocked_at=now_ts,
        )
        if notify:
            await self._dispatch_achievement_notification(session, items, cfg)
        return len(items)

    async def _dispatch_session_notification(self, ev: SessionEvent, cfg: dict[str, Any]) -> None:
        if ev.kind == "started" and not bool(cfg.get("enable_game_start_notify", True)):
            return
        if ev.kind == "closed" and not bool(cfg.get("enable_game_end_notify", True)):
            return
        if ev.kind == "fluctuation" and not bool(cfg.get("enable_network_fluctuation_notify", False)):
            return

        targets = await asyncio.to_thread(self.store.list_notify_targets_for_player, ev.steam_id)
        if not targets or self._send_callback is None:
            return

        pname = ev.player_name or ev.steam_id
        send_text = bool(cfg.get("notify_send_text", True))
        send_img = bool(cfg.get("notify_send_image", True))

        if ev.kind == "started":
            text = f"🎮 {pname} 开始游玩《{ev.game_name}》！"
            badge, accent, sub, lines = "开始游玩", "green", f"正在游玩《{ev.game_name}》", [f"SteamID: {ev.steam_id}", f"AppID: {ev.game_id}"]
        elif ev.kind == "closed":
            dur_str = format_duration(ev.duration_sec)
            tip = end_game_tip(ev.duration_sec / 60.0)
            text = f"🏁 {pname} 结束了《{ev.game_name}》，本次游玩 {dur_str}。{tip}"
            badge, accent, sub, lines = "结束游玩", "amber", f"《{ev.game_name}》 · 本次 {dur_str}", [tip]
        else:
            text = f"🔄 {pname} 的《{ev.game_name}》状态已恢复（网络波动合并）。"
            badge, accent, sub, lines = "状态恢复", "blue", f"继续游玩《{ev.game_name}》", ["防抖窗口内自动续接会话"]

        card_path: Path | None = None
        if send_img:
            try:
                fname = f"card_{ev.kind}_{ev.steam_id}_{int(time.time())}.png"
                card_path = await asyncio.to_thread(
                    render_status_card_file,
                    self.cards_dir,
                    fname,
                    badge=badge,
                    title=pname,
                    subtitle=sub,
                    lines=lines,
                    accent=accent,
                )
            except Exception as exc:
                logger.debug("Pillow card render failed: %s", exc)
                card_path = None

        for target in targets:
            dest = target.notify_session or target.group_id
            if not dest:
                continue
            try:
                await self._send_callback(dest, text if send_text else "", card_path)
            except Exception as exc:
                logger.warning("Notify delivery failed (%s): %s", dest, exc)

    async def _dispatch_achievement_notification(
        self,
        session: ActiveSession,
        items: list[dict[str, Any]],
        cfg: dict[str, Any],
    ) -> None:
        if self._send_callback is None:
            return
        targets = await asyncio.to_thread(
            self.store.list_notify_targets_for_player, session.steam_id, require_achievement=True
        )
        if not targets:
            return
        pname = session.player_name or session.steam_id
        names = "、".join(f"「{it['display_name']}」" for it in items[:3])
        extra = f" 等 {len(items)} 项成就" if len(items) > 3 else ""
        text = f"🏆 {pname} 在《{session.game_name}》中解锁了新成就：{names}{extra}！"

        card_path: Path | None = None
        if bool(cfg.get("notify_send_image", True)):
            try:
                lines = [
                    f"• {it['display_name']}" + (f" ({it['percent']:.1f}%)" if isinstance(it.get("percent"), (int, float)) else "")
                    for it in items[:5]
                ]
                card_path = await asyncio.to_thread(
                    render_status_card_file,
                    self.cards_dir,
                    f"card_ach_{session.steam_id}_{int(time.time())}.png",
                    badge="成就解锁",
                    title=pname,
                    subtitle=f"《{session.game_name}》 新解锁 {len(items)} 项成就",
                    lines=lines,
                    accent="blue",
                )
            except Exception:
                card_path = None

        send_text = bool(cfg.get("notify_send_text", True))
        for target in targets:
            dest = target.notify_session or target.group_id
            if not dest:
                continue
            try:
                await self._send_callback(dest, text if send_text else "", card_path)
            except Exception as exc:
                logger.warning("Achievement notify failed (%s): %s", dest, exc)

    # ------------------------------------------------------------------
    # Context Injection & Live Overview
    # ------------------------------------------------------------------

    def get_active_players_view(self, *, group_id: str = "", now: float | None = None) -> list[dict[str, Any]]:
        """Build enriched list of currently playing players (filtered by group if given)."""
        now_ts = float(now if now is not None else time.time())
        active_sessions = [s for s in self.store.list_active_sessions() if s.state == "playing"]
        if group_id.strip():
            allowed = set(self.store.list_group_players(group_id))
            active_sessions = [s for s in active_sessions if s.steam_id in allowed]
        out: list[dict[str, Any]] = []
        for s in active_sessions:
            binding = self.store.get_binding(s.steam_id)
            groups = self.store.list_player_groups(s.steam_id)
            elapsed = max(0.0, now_ts - float(s.started_at))
            out.append(
                {
                    "steam_id": s.steam_id,
                    "player_name": (binding.display_name if binding else "") or s.player_name or s.steam_id,
                    "qq_id": binding.qq_id if binding else "",
                    "avatar_url": s.avatar_url or (binding.last_avatar_url if binding else ""),
                    "game_id": s.game_id,
                    "game_name": s.game_name or s.game_id,
                    "cover_url": self.client.default_cover_url(s.game_id),
                    "started_at": float(s.started_at),
                    "duration_sec": elapsed,
                    "duration_text": format_duration(elapsed),
                    "groups": groups,
                }
            )
        return out

    def build_context_block(self, group_id: str, umo: str = "") -> str:
        """Build concise ``[steam_playing]`` text for SDK ``before_reply_context``."""
        cfg = self._cfg()
        if not bool(cfg.get("enabled", True)) or not bool(cfg.get("enable_context_injection", True)):
            return ""
        scoped = derive_scoped_group_id(umo, group_id)
        players = self.get_active_players_view(group_id=scoped)
        if not players and group_id and group_id != scoped:
            players = self.get_active_players_view(group_id=group_id)
        if not players:
            return ""
        lines = [f"- {p['player_name']} 正在玩《{p['game_name']}》（已玩 {p['duration_text']}）" for p in players[:6]]
        return "当前群友 Steam 游玩动态：\n" + "\n".join(lines)
