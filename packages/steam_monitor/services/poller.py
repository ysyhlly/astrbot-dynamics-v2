"""Background Steam polling engine, achievement tracker, notification delivery, and context injector."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..models import ActiveSession, PlayerStatus, SessionEvent
from ..store import SteamStore
from .delivery import DailyPush, Outcome, outcome
from .html_renderer import (
    SteamCardRenderer,
    enrich_rank_entries,
    render_achievement_card,
    render_daily_rank_card,
    render_session_card,
    render_switch_card,
)
from .poll_health import PollHealth, stale_gap
from .state_machine import (
    aggregate_playtime_window,
    apply_poll_observation,
    format_duration,
    natural_day_bounds,
    should_skip_game,
)
from .steam_client import SteamApiClient
from .steam_parsers import derive_scoped_group_id, format_session_event_text, resolve_notify_dest

_resolve_notify_dest = resolve_notify_dest

logger = logging.getLogger("steam_monitor.poller")

SendCallback = Callable[[str, str, Path | str | None], Awaitable[Outcome | dict[str, Any] | bool | None]]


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
        renderer: SteamCardRenderer | None = None,
    ) -> None:
        self.store = store
        self.client = client
        self._config_getter = config_getter
        self.cards_dir = Path(cards_dir)
        self._send_callback = send_callback
        self.renderer = renderer if renderer is not None else SteamCardRenderer(cards_dir=self.cards_dir)

        self._poll_task: asyncio.Task[Any] | None = None
        self._poll_lock = asyncio.Lock()
        self._running = False
        self.health = PollHealth()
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
        self.client.close_sync()

    async def _poll_loop(self) -> None:
        try:
            while self._running:
                cfg = self._cfg()
                interval = max(15, int(cfg.get("poll_interval_seconds", 60) or 60))
                if bool(cfg.get("enabled", True)):
                    if str(cfg.get("steam_api_key") or "").strip():
                        try:
                            await self.poll_once(notify=True, manual=False)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            self.last_error = "Steam 同步异常"
                            logger.warning("Steam poll cycle failed: %s", type(exc).__name__)
                    else:
                        self.last_error = "未配置 Steam Web API Key，后台轮询已暂停。"
                    try:
                        await self.maybe_push_daily_rank(cfg=cfg)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("Steam daily rank push failed: %s", exc)
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise

    async def maybe_push_daily_rank(self, *, now_dt: datetime | None = None, cfg: dict[str, Any] | None = None) -> int:
        """Push yesterday's playtime leaderboard once per day to groups with rank_push_enabled."""
        if self._send_callback is None:
            return 0
        eff_cfg = cfg if cfg is not None else self._cfg()
        if not bool(eff_cfg.get("enabled", True)):
            return 0
        now_local = now_dt if now_dt is not None else datetime.now().astimezone()
        target_hour = max(0, min(23, int(eff_cfg.get("rank_push_hour", 8) or 0)))
        target_min = max(0, min(59, int(eff_cfg.get("rank_push_minute", 0) or 0)))
        if (now_local.hour, now_local.minute) < (target_hour, target_min):
            return 0

        today_key = now_local.strftime("%Y-%m-%d")
        yday_date = now_local.date() - timedelta(days=1)
        yday_key = yday_date.strftime("%Y-%m-%d")
        yday_label = yday_date.strftime("%Y/%m/%d")
        groups = [g for g in await asyncio.to_thread(self.store.list_group_settings) if g.monitor_enabled and g.rank_push_enabled]
        if not groups:
            return 0

        w_start, w_end = natural_day_bounds(yday_key, tz=now_local.tzinfo)
        active = await asyncio.to_thread(self.store.list_active_sessions)
        send_img = bool(eff_cfg.get("notify_send_image", True))
        pushed = 0
        for g in groups:
            push = DailyPush(self.store, g.group_id, today_key)
            if not await asyncio.to_thread(push.available):
                continue
            dest = _resolve_notify_dest(g.notify_session, g.group_id)
            if not dest:
                continue
            sids = None if g.rank_push_global else await asyncio.to_thread(self.store.list_group_players, g.group_id)
            closed = await asyncio.to_thread(self.store.list_play_sessions_in_window, w_start, w_end, steam_ids=sids)
            legacy = await asyncio.to_thread(self.store.list_legacy_daily_in_window, yday_key, yday_key, steam_ids=sids)
            ranked = aggregate_playtime_window(
                closed, active, legacy, start_day=yday_key, end_day=yday_key, now_ts=now_local.timestamp(), target_sids=sids, tz=now_local.tzinfo
            )
            from .notification_preferences import eligible_ranking
            ranked = await asyncio.to_thread(eligible_ranking, self.store, dest, ranked)
            if not ranked:
                continue
            entries = await enrich_rank_entries(
                ranked, store=self.store, client=self.client, last_statuses=self.last_statuses, limit=15
            )
            lines_txt = [f"📊 Steam 昨日游玩时长榜（{yday_label}）："]
            for e in entries:
                lines_txt.append(f"{e['rank']}. {e['player_name']} — {format_duration(e['total_seconds'])}（《{e['top_game_name']}》）")
            text, card_ref = "\n".join(lines_txt), None
            if send_img:
                card_ref = await render_daily_rank_card(
                    self.renderer, cards_dir=self.cards_dir, group_id=g.group_id, is_global=g.rank_push_global,
                    yday_key=yday_key, yday_label=yday_label, now_ts=now_local.timestamp(),
                    total_players=len(ranked), total_seconds=sum(float(r["total_seconds"]) for r in ranked),
                    entries=entries, fallback_lines=lines_txt[1:],
                )
            if not await asyncio.to_thread(push.claim):
                continue
            try:
                current = await asyncio.to_thread(eligible_ranking, self.store, dest, ranked)
                if len(current) != len(ranked):
                    result = Outcome.RETRY
                else:
                    result = outcome(await self._send_callback(dest, "" if card_ref is not None else text, card_ref))
            except Exception as exc:
                # Legacy callbacks signal a failed attempt by raising. Core and host
                # adapters convert uncertain results to STOP before reaching here.
                logger.warning("Daily rank push failed (%s): %s", dest, exc)
                result = Outcome.STOP if isinstance(exc, TimeoutError) else Outcome.RETRY
            await asyncio.to_thread(push.finish, result)
            if result is Outcome.SENT:
                pushed += 1
        return pushed

    async def poll_once(self, *, notify: bool = True, now: float | None = None, manual: bool = False) -> dict[str, Any]:
        """Run one full status + optional achievement poll cycle."""
        async with self._poll_lock:
            now_ts = float(now if now is not None else time.time())
            cfg = self._cfg()
            has_key = bool(str(cfg.get("steam_api_key") or "").strip())
            waiting = self.health.backing_off(cfg, now_ts) and not manual
            sids = await asyncio.to_thread(self.store.list_monitored_steam_ids) if has_key and not waiting else []
            if not sids:
                if not has_key:
                    self.last_error = "未配置 Steam Web API Key，无法轮询玩家状态。"
                elif not waiting:
                    self.last_error = ""
                return {
                    "polled": 0, "online_count": 0, "playing_count": 0, "failed_count": 0,
                    "events": [], "achievements_unlocked": 0, "last_poll_at": self.last_poll_at,
                    "error": self.last_error, "retry_at": self.health.retry_at, "backoff": waiting,
                }

            statuses, failed_sids = await self.client.get_player_summaries(sids)
            failed_sids = (set(failed_sids) | (set(sids) - statuses.keys())) & set(sids)
            good = set(sids) - failed_sids
            self.last_statuses = {sid: statuses[sid] for sid in good}
            await asyncio.to_thread(self.health.record, self.store, cfg, now_ts, good, failed_sids, self.client.last_api_error)
            self.last_poll_at = now_ts
            self.last_error = self.health.error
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
                    max_stale_gap=stale_gap(cfg),
                )
                if next_sess is not None:
                    await asyncio.to_thread(self.store.upsert_active_session, next_sess)
                    active_map[sid] = next_sess
                elif cur_session is not None:
                    await asyncio.to_thread(self.store.delete_active_session, sid)
                    active_map.pop(sid, None)

                for ev in events:
                    if ev.kind == "closed" and ev.ended_at is not None and ev.duration_sec >= 15.0:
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
                notify_events = [ev for ev in events if not ev.stale]
                if notify and notify_events:
                    is_switch = (
                        len(notify_events) == 2
                        and notify_events[0].kind == "closed"
                        and notify_events[1].kind == "started"
                        and notify_events[0].game_id != notify_events[1].game_id
                    )
                    if is_switch:
                        if notify_events[0].duration_sec < 30.0:
                            await self._dispatch_session_notification(notify_events[1], cfg)
                        elif bool(cfg.get("enable_game_start_notify", True)) and bool(
                            cfg.get("enable_game_end_notify", True)
                        ):
                            await self._dispatch_game_switch_notification(notify_events[0], notify_events[1], cfg)
                        else:
                            for ev in notify_events:
                                await self._dispatch_session_notification(ev, cfg)
                    else:
                        for ev in notify_events:
                            if ev.kind == "closed" and ev.duration_sec < 30.0:
                                continue
                            await self._dispatch_session_notification(ev, cfg)

                # Optional achievement diff polling while actively playing
                if bool(cfg.get("enable_achievement_poll", False)) and next_sess is not None and next_sess.state == "playing":
                    ach_unlocked_total += await self._poll_player_achievements(next_sess, now_ts, cfg, notify=notify)

            # Prune in-memory achievement caches only after sessions fully close (preserve across confirming_exit debounce)
            active_keys = {
                (s.steam_id, s.game_id)
                for s in active_map.values()
                if s.state in ("playing", "confirming_exit")
            }
            for k in list(self._ach_baselines):
                if k not in active_keys:
                    self._ach_baselines.pop(k, None)
                    self._ach_last_poll.pop(k, None)

            online_count = sum(1 for sid in sids if (st := self.last_statuses.get(sid)) and st.is_online)
            playing_count = sum(1 for s in active_map.values() if s.steam_id in good and s.state == "playing")
            if cfg.get("detailed_poll_log"):
                logger.info(
                    "Steam poll: polled=%d online=%d playing=%d events=%d ach=%d",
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
                "last_poll_at": now_ts, "last_success_at": self.health.success,
                "retry_at": self.health.retry_at, "error": self.last_error if not good else "",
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
            recorded = await asyncio.to_thread(
                self.store.list_recorded_achievement_apinames, session.steam_id, session.game_id
            )
            self._ach_baselines[key] = set(current) | recorded
            return 0
        newly = sorted(current - baseline)
        baseline |= current
        if not newly:
            return 0
        recorded = await asyncio.to_thread(
            self.store.list_recorded_achievement_apinames, session.steam_id, session.game_id
        )
        fresh_names = [api_name for api_name in newly if api_name not in recorded]
        if not fresh_names:
            return 0
        schema = await self.client.get_achievement_schema(session.game_id, lang="schinese")
        items: list[dict[str, Any]] = []
        for api_name in fresh_names:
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
        inserted = await asyncio.to_thread(
            self.store.record_achievement_events,
            steam_id=session.steam_id,
            player_name=session.player_name or session.steam_id,
            game_id=session.game_id,
            game_name=session.game_name,
            achievements=items,
            unlocked_at=now_ts,
        )
        if inserted <= 0:
            return 0
        if notify:
            await self._dispatch_achievement_notification(session, items, cfg)
        return inserted

    async def _resolve_avatar(self, steam_id: str, fallback: str = "") -> str:
        if fallback:
            return fallback
        binding = await asyncio.to_thread(self.store.get_binding, steam_id)
        if binding and binding.last_avatar_url:
            return binding.last_avatar_url
        st = self.last_statuses.get(steam_id)
        return st.avatar_url if st else ""

    async def _deliver_to_targets(
        self, targets: list[Any], text: str, card_ref: Path | str | None, *, send_text: bool, label: str, steam_id: str = ""
    ) -> None:
        if self._send_callback is None:
            return
        from .notification_preferences import allowed
        binding = await asyncio.to_thread(self.store.get_binding, steam_id) if steam_id else None
        member = str(getattr(binding, "qq_id", "") or "")
        eff_text = text if (send_text or card_ref is None) else ""
        for target in targets:
            dest = _resolve_notify_dest(target.notify_session, target.group_id)
            if not dest or (member and not allowed(dest, member)):
                continue
            try:
                await self._send_callback(dest, eff_text, card_ref)
            except Exception as exc:
                logger.warning("%s failed (%s): %s", label, dest, exc)

    async def _dispatch_game_switch_notification(
        self, closed_ev: SessionEvent, started_ev: SessionEvent, cfg: dict[str, Any]
    ) -> None:
        if not bool(cfg.get("enable_game_start_notify", True)) and not bool(cfg.get("enable_game_end_notify", True)):
            return
        targets = await asyncio.to_thread(self.store.list_notify_targets_for_player, started_ev.steam_id)
        if not targets or self._send_callback is None:
            return
        pname, dur_str = started_ev.player_name or started_ev.steam_id, format_duration(closed_ev.duration_sec)
        text = f"🔄 {pname} 结束《{closed_ev.game_name}》（{dur_str}），切换至《{started_ev.game_name}》！"
        card_ref: Path | str | None = None
        if bool(cfg.get("notify_send_image", True)):
            card_ref = await render_switch_card(
                self.renderer, cards_dir=self.cards_dir, steam_id=started_ev.steam_id, player_name=pname,
                avatar_url=await self._resolve_avatar(started_ev.steam_id, started_ev.avatar_url),
                closed_game_name=closed_ev.game_name, closed_dur_str=dur_str,
                started_game_id=started_ev.game_id, started_game_name=started_ev.game_name,
                cover_url=await self.client.get_cover_url(started_ev.game_id),
                started_at=started_ev.started_at, ts_int=int(time.time()),
            )
        await self._deliver_to_targets(targets, text, card_ref, send_text=bool(cfg.get("notify_send_text", True)), label="Switch notify", steam_id=started_ev.steam_id)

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
        text = format_session_event_text(ev, pname)
        card_ref: Path | str | None = None
        if bool(cfg.get("notify_send_image", True)):
            card_ref = await render_session_card(
                self.renderer, cards_dir=self.cards_dir, ev=ev, player_name=pname,
                avatar_url=await self._resolve_avatar(ev.steam_id, ev.avatar_url),
                cover_url=await self.client.get_cover_url(ev.game_id), ts_int=int(time.time()),
            )
        await self._deliver_to_targets(targets, text, card_ref, send_text=bool(cfg.get("notify_send_text", True)), label="Notify delivery", steam_id=ev.steam_id)

    async def _dispatch_achievement_notification(
        self, session: ActiveSession, items: list[dict[str, Any]], cfg: dict[str, Any]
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
        card_ref: Path | str | None = None
        if bool(cfg.get("notify_send_image", True)):
            card_ref = await render_achievement_card(
                self.renderer, cards_dir=self.cards_dir, steam_id=session.steam_id, player_name=pname,
                avatar_url=await self._resolve_avatar(session.steam_id, session.avatar_url),
                game_id=session.game_id, game_name=session.game_name,
                cover_url=await self.client.get_cover_url(session.game_id), items=items, ts_int=int(time.time()),
            )
        await self._deliver_to_targets(targets, text, card_ref, send_text=bool(cfg.get("notify_send_text", True)), label="Achievement notify", steam_id=session.steam_id)

    # ------------------------------------------------------------------
    # Context Injection & Live Overview
    # ------------------------------------------------------------------

    def current_sessions(self, now: float | None = None) -> dict[str, ActiveSession]:
        cfg = self._cfg()
        ts = time.time() if now is None else now
        return {s.steam_id: s for s in self.store.list_active_sessions()
                if self.health.current(s.steam_id, cfg, ts, s)}

    def status_for(self, sid: str) -> PlayerStatus | None:
        return self.last_statuses.get(sid) if self.health.current(sid, self._cfg(), time.time()) else None

    def unknown_count(self, group_id: str = "") -> int:
        sids = self.store.list_group_players(group_id) if group_id else self.store.list_monitored_steam_ids()
        seen = self.current_sessions()
        return sum(1 for sid in sids if sid not in seen and self.status_for(sid) is None)

    def get_active_players_view(self, *, group_id: str = "", now: float | None = None) -> list[dict[str, Any]]:
        """Build enriched list of currently playing players (filtered by group if given)."""
        now_ts = float(now if now is not None else time.time())
        active_sessions = list(self.current_sessions(now_ts).values())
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
        if not scoped:
            return ""
        players = self.get_active_players_view(group_id=scoped)
        if not players and group_id and group_id != scoped:
            players = self.get_active_players_view(group_id=group_id)
        if not players:
            return ""
        lines = [f"- {p['player_name']} 正在玩《{p['game_name']}》（已玩 {p['duration_text']}）" for p in players[:6]]
        return "当前群友 Steam 游玩动态：\n" + "\n".join(lines)
