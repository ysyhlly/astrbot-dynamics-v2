"""Core UMO-isolated dialogue scheduler orchestrating debounce, DAG, SDK slots, and pacing."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .. import defaults as d
from .. import models as m
from ..models import CoreConfig, GroupChatMode, ParticipationDecision
from ..sdk import BUILTIN_PROVIDER_ID, ExtensionHandle, PersonaChangedEvent, ReplyContext, ReplySentEvent, TurnEvent
from ..store import CoreSessionStore, RecentImageStore
from . import decision_replay as dr
from . import delivery_control as dc
from . import image_context as img_ctx
from . import group_interaction as gi
from . import comfort
from . import latency_trace as lt
from . import prefetch as pf
from . import tool_profiles as tp
from . import tuning_sync as ts
from .budget import AgentBudgetScheduler
from .command_guard import is_command_text
from .debounce import DebounceBuffer
from .decider import PRIVATE_BOUNDARY_BACKEND, BuiltinParticipationDecider, private_boundary_decision
from .graph import ConversationDAG, ConversationRouter
from .pacer import BuiltinPacer
from .social_voice import SocialVoice
from .room_rhythm import BatchPlan, RoomBudgetTracker, plan_batch_turns
from .vibe import VibeAnalyzer

logger = logging.getLogger("chat_dynamics.scheduler")

ReplyGenerator = Callable[[ReplyContext, ParticipationDecision], Awaitable[str]]
SegmentSender = Callable[[str, str, str, dict[str, Any]], Awaitable[None]]


@dataclass(slots=True)
class UMOSession:
    """Per-UMO isolated runtime state; locks guard state only, NEVER model I/O."""

    umo: str
    group_id: str
    is_private: bool = False
    persona_id: str = ""
    persona_prompt: str = ""
    persona_prompt_at: float = 0.0
    bot_id: str = "bot"
    dag: ConversationDAG = field(init=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cooldown_until: float = 0.0
    last_activity: float = field(default_factory=time.time)
    last_reply_at: float = 0.0
    last_dispatch_async: bool = False
    turn_count: int = 0
    reply_count: int = 0
    previous_state: str = "observing"
    last_decision: ParticipationDecision | None = None

    def __post_init__(self) -> None:
        self.dag = ConversationDAG(self.umo)


class CoreDialogueScheduler:
    """Filter-First Core dialogue orchestrator backed by Dynamics SDK v2."""

    def __init__(self, *, handle: ExtensionHandle, config: CoreConfig, store: CoreSessionStore, image_store: RecentImageStore | None = None, reply_generator: ReplyGenerator | None = None, segment_sender: SegmentSender | None = None, sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.handle, self.hub, self.image_store = handle, handle.hub, image_store
        self._base_config = self.config = config
        self.store, self._reply_generator, self._segment_sender, self._sleep = store, reply_generator, segment_sender, sleep_fn
        self.vibe, self.router, self.room_budget = VibeAnalyzer(), ConversationRouter(), RoomBudgetTracker()
        self.debounce = DebounceBuffer(base_cooldown=config.debounce_seconds, extended_cooldown=config.extended_debounce_seconds)
        self.budget = AgentBudgetScheduler(capacity=config.max_concurrent_agents, bg_idle_grace_seconds=d.DEFAULT_BG_IDLE_GRACE_SECONDS)
        ts.configure_budget_safe(
            self.budget, capacity=config.max_concurrent_agents,
            bg_idle_grace_seconds=d.DEFAULT_BG_IDLE_GRACE_SECONDS, preempt_local_same_origin=d.DEFAULT_BG_PREEMPT_LOCAL_SAME_ORIGIN,
        )
        self.hub.llm.configure(concurrency_limit=config.max_concurrent_agents)
        self.hub.llm.bind_budget(self.budget)
        self.decider = BuiltinParticipationDecider(self.hub.llm, backend=config.participation_backend, decision_provider=config.decision_provider)
        self.pacer = BuiltinPacer()
        self.latency_tracker = lt.LatencyTracker()
        self.social_voice = SocialVoice(store)
        self._sessions: dict[str, UMOSession] = {}
        self._last_ingest_ms: dict[str, float] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._group_profiles_cache: dict[str, dict[str, Any]] | None = None
        self._group_profiles_ver: int = -1
        self._started_at = time.time()
        self.runtime_tuning: dict[str, Any] = ts.default_runtime_tuning()
        self._peer_bot_rounds: dict[tuple[str, str], tuple[int, float]] = {}
        self._outreach_timestamps: dict[str, list[float]] = {}
        self._active_deliveries: dict[tuple[str, str], set[dc.ActiveDelivery]] = {}
        self.handle.register_slot("chat.decider", BUILTIN_PROVIDER_ID, self.decider, label="内置 Jev / LLM 参与决策器", description="基于封闭词表的参与决策器，支持 Jev 原生抉择模型与普通 LLM 切换。", is_builtin=True)
        self.handle.register_slot("chat.pacer", BUILTIN_PROVIDER_ID, self.pacer, label="内置自然分段节奏器", description="结合群聊氛围的去模板化分段与拟人化打字节奏控制。", is_builtin=True)
        self._restore_persisted_state()

    def _restore_persisted_state(self) -> None:
        ts.restore_persisted_state(self)

    def _spawn_bg_task(self, coro: Awaitable[Any], *, name: str = "") -> asyncio.Task[Any]:
        async def _guarded() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background scheduler task '%s' failed: %s", name or "bg", exc)

        task = asyncio.create_task(_guarded(), name=name or None)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def get_group_profiles(self) -> dict[str, dict[str, Any]]:
        ver = self.store.kv_version("group_profiles") if hasattr(self.store, "kv_version") else -1
        if self._group_profiles_cache is None or ver != self._group_profiles_ver:
            raw = self.store.get_kv("group_profiles", {})
            self._group_profiles_cache = dict(raw) if isinstance(raw, dict) else {}
            self._group_profiles_ver = ver
        return self._group_profiles_cache

    def invalidate_group_profiles(self) -> None:
        self._group_profiles_cache = None
        self._group_profiles_ver = -1

    def is_shadow_mode_for(self, group_id: str) -> bool:
        """Resolve effective shadow_mode for a scope, honoring per-group overrides."""
        if group_id and isinstance(g_prof := self.get_group_profiles().get(group_id), dict):
            if g_prof.get("shadow_mode") is not None:
                return bool(g_prof["shadow_mode"])
        return self.config.shadow_mode

    def apply_config(self, config: CoreConfig, *, persist: bool = True) -> CoreConfig:
        self.config = config
        tuned_ext = self.runtime_tuning.get("debounce_extended_cooldown")
        base_ext = float(tuned_ext) if isinstance(tuned_ext, (int, float)) else config.extended_debounce_seconds
        ext = max(config.debounce_seconds + 1.5, base_ext) if base_ext <= config.debounce_seconds else base_ext
        self.debounce.configure(base_cooldown=config.debounce_seconds, extended_cooldown=ext, max_cap=max(self.debounce.max_cap, ext))
        ts.configure_budget_safe(
            self.budget, capacity=config.max_concurrent_agents,
            bg_idle_grace_seconds=float(self.runtime_tuning.get("bg_idle_grace_seconds", d.DEFAULT_BG_IDLE_GRACE_SECONDS)),
            preempt_local_same_origin=bool(self.runtime_tuning.get("bg_preempt_local_same_origin", d.DEFAULT_BG_PREEMPT_LOCAL_SAME_ORIGIN)),
        )
        self.hub.llm.configure(concurrency_limit=config.max_concurrent_agents)
        self.decider.configure(backend=config.participation_backend, decision_provider=config.decision_provider)
        if persist:
            base = self._base_config.to_dict()
            diff = {k: v for k, v in config.to_dict().items() if v != base.get(k)}
            self.store.save_config_override({**diff, "_diff_version": 2})
        return self.config

    def _get_or_create_session(self, umo: str, *, group_id: str, is_private: bool = False, persona_id: str = "", bot_id: str = "bot") -> UMOSession:
        sess = self._sessions.get(umo)
        if sess is None:
            if len(self._sessions) >= d.DEFAULT_SESSION_MAX_COUNT:
                oldest = min(self._sessions.values(), key=lambda s: s.last_activity)
                self._sessions.pop(oldest.umo, None)
                self._last_ingest_ms.pop(oldest.umo, None)
                self.debounce.evict_session(oldest.umo)
                ts.evict_session_runtime(self, oldest.umo)
            sess = UMOSession(umo=umo, group_id=group_id, is_private=is_private, persona_id=persona_id, bot_id=bot_id)
            if persisted := self.store.get_session(umo):
                sess.cooldown_until = float(persisted.get("cooldown_until", 0.0))
                sess.turn_count, sess.reply_count = int(persisted.get("turn_count", 0)), int(persisted.get("reply_count", 0))
            self._sessions[umo] = sess
        return sess

    async def ingest_message(
        self, *, umo: str, group_id: str, user_id: str, sender_name: str, text: str,
        msg_id: str = "", reply_to_id: str = "", mentioned_users: list[str] | None = None,
        persona_id: str = "", persona_prompt: str = "", bot_id: str = "bot", is_private: bool = False, event: Any = None,
        timestamp: float | None = None, immediate: bool = False, dispatch_async: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Ingest an incoming platform message into UMO state and debounce buffer."""
        t_ingest0 = time.monotonic()
        if not self.config.is_scope_enabled(group_id, is_private=is_private):
            return False
        extra_meta = dict(metadata or {})
        resolved_p_prompt = (persona_prompt or str(extra_meta.pop("_persona_prompt", "") or "")).strip()
        clean = (text or "").strip() or ("[图片]" if extra_meta.get("image_attachments") else "")
        cmd_prefix = str(self.runtime_tuning.get("command_prefix") or "/")
        if not clean or is_command_text(clean, prefixes=(cmd_prefix, "/")):
            return False

        now = time.time() if timestamp is None else float(timestamp)
        mid = msg_id or f"m_{uuid.uuid4().hex[:12]}"
        mentions = list(mentioned_users or ())
        sess = self._get_or_create_session(umo, group_id=group_id, is_private=is_private, persona_id=persona_id, bot_id=bot_id)
        node_meta = img_ctx.record_ingested_images(self.image_store, umo=umo, msg_id=mid, user_id=user_id, sender_name=sender_name, extra_meta=extra_meta, reply_to_id=reply_to_id, timestamp=now)

        persona_changed: PersonaChangedEvent | None = None
        quoted_bot, quoted_node = False, None
        async with sess.lock:
            if persona_id and sess.persona_id and sess.persona_id != persona_id:
                persona_changed = PersonaChangedEvent(umo=umo, old_persona_id=sess.persona_id, new_persona_id=persona_id, timestamp=now)
                sess.persona_prompt, sess.persona_prompt_at = "", 0.0
            if persona_id:
                sess.persona_id = persona_id
            if resolved_p_prompt:
                sess.persona_prompt, sess.persona_prompt_at = resolved_p_prompt, time.monotonic()
            if bot_id:
                sess.bot_id = bot_id
            sess.last_activity, sess.last_dispatch_async = now, bool(dispatch_async)
            sess.turn_count += 1
            last_reply_at = sess.last_reply_at
            if reply_to_id and (quoted := sess.dag.nodes.get(reply_to_id)) is not None:
                quoted_node = quoted
                quoted_bot = bool(quoted.is_bot or (bot_id and quoted.user_id == bot_id))
            turn_meta, reply_sender_id = ts.canonicalize_turn_metadata(
                extra_meta, reply_to_id=reply_to_id, mentioned_users=mentions, is_private=is_private, quoted_node=quoted_node, bot_id=bot_id, quoted_bot=quoted_bot,
            )
            for rk in ("reply_to_sender_id", "reply_to_sender_name", "reply_to_text", "reply_sender_id", "reply_sender_name", "reply_text"):
                if turn_meta.get(rk):
                    node_meta[rk] = turn_meta[rk]
            self.vibe.record_message(umo, clean, timestamp=now, user_id=user_id)
            sess.dag.add_message(
                msg_id=mid, user_id=user_id, sender_name=sender_name, text=clean,
                timestamp=now, reply_to_id=reply_to_id, mentioned_users=mentions, is_bot=False, metadata=node_meta or None,
            )

        if persona_changed is not None:
            await self.hub.bus.emit("on_persona_changed", persona_changed)

        explicit_mention = bool(bot_id and bot_id in mentions)
        is_reply_to_bot = quoted_bot or bool(bot_id and reply_sender_id == bot_id)
        if group_id and not is_private and (explicit_mention or is_reply_to_bot) and not self.is_shadow_mode_for(group_id):
            self.social_voice.note_boundary(umo, sess.persona_id, user_id, clean, now)
        is_active_chat = last_reply_at > 0.0 and (now - last_reply_at) <= d.DEFAULT_ONGOING_THREAD_WINDOW_SECONDS
        if (is_private or explicit_mention or is_reply_to_bot or is_active_chat) and not self.is_shadow_mode_for(group_id):
            self.budget.mark_foreground_activity()

        turn_event = TurnEvent(
            umo=umo, group_id=group_id, sender_id=user_id, sender_name=sender_name, text=clean, timestamp=now,
            message_id=mid, is_bot=False, mentions_bot=explicit_mention, persona_id=sess.persona_id, metadata=turn_meta,
        )
        g_prof = self.get_group_profiles().get(group_id) if group_id else None
        raw_db = g_prof.get("debounce_seconds") if isinstance(g_prof, dict) else None
        try:
            eff_debounce = float(raw_db) if raw_db is not None else None
        except (TypeError, ValueError):
            eff_debounce = None
        direct_tail = (not immediate) and (explicit_mention or is_private or is_reply_to_bot)
        replied_barge: list[bool] = []
        if dc.trigger_user_barge_in(self, umo=umo, user_id=user_id, is_private=is_private, replied_out=replied_barge) and replied_barge:
            self.room_budget.record_barge_in(umo, now=now)

        debounce_kw: dict[str, Any] = {
            "umo": umo, "user_id": user_id, "text": clean, "event": event, "on_flush": self._on_turn_flushed,
            "sender_name": sender_name, "msg_id": mid, "reply_to_id": reply_to_id, "mentioned_users": mentions,
            "image_attachments": extra_meta.get("image_attachments"), "immediate": immediate,
            "room_batch": not is_private, "direct_tail": direct_tail, "base_cooldown": eff_debounce, "dispatch_async": dispatch_async,
        }
        if immediate and not dispatch_async:
            await self.hub.bus.emit("on_turn_ingested", turn_event, concurrent=True)
            self._last_ingest_ms[umo] = (time.monotonic() - t_ingest0) * 1000.0
            await self.debounce.ingest(**debounce_kw)
            return True
        await self.debounce.ingest(**debounce_kw)
        self._last_ingest_ms[umo] = (time.monotonic() - t_ingest0) * 1000.0
        if dispatch_async:
            self._spawn_bg_task(self.hub.bus.emit("on_turn_ingested", turn_event, concurrent=True), name=f"ingest:{umo}")
            await asyncio.sleep(0)
        else:
            await self.hub.bus.emit("on_turn_ingested", turn_event, concurrent=True)
        return True

    async def _on_turn_flushed(self, turn: m.DebounceResult) -> None:
        """Process a consolidated turn strictly out-of-lock for all model & SDK I/O."""
        sess = self._sessions.get(turn.umo)
        if sess is None or not turn.consolidated_text.strip() or not self.debounce.is_turn_current(turn):
            return
        pending_sent: list[ReplySentEvent] = []
        dispatch_async = False
        async with sess.turn_lock:
            if not self.debounce.is_turn_current(turn):
                return
            dispatch_async = sess.last_dispatch_async
            await self.debounce.set_umo_busy(turn.umo, True)
            try:
                await self._process_flushed_turn(sess, turn, pending_sent)
            finally:
                self.debounce.finish_judging(turn)
                await self.debounce.set_umo_busy(turn.umo, False)
        for ev in pending_sent:
            self.social_voice.record(ev)
            if dispatch_async:
                self._spawn_bg_task(self.hub.bus.emit("after_reply_sent", ev), name=f"after-sent:{turn.umo}")
            else:
                await self.hub.bus.emit("after_reply_sent", ev)

    async def _process_flushed_turn(self, sess: UMOSession, turn: m.DebounceResult, pending_sent: list[ReplySentEvent]) -> None:
        now = time.time()
        async with sess.lock:
            plans = plan_batch_turns(turn, bot_id=sess.bot_id, bot_names=tuple(self.config.bot_names), dag=sess.dag)
            if sess.cooldown_until > now:
                p_mid, p_uid = plans[0].primary_item.msg_id or turn.last_msg_id, plans[0].primary_item.user_id or turn.user_id
                sess.last_decision = ParticipationDecision(False, "ignore", "disengaging", "brief", "cooldown_active", 1.0, 0.0, p_mid, "cooldown")
                self.store.record_decision(umo=turn.umo, msg_id=p_mid, user_id=p_uid, should_reply=False, action="ignore", reason="cooldown_active", backend="cooldown", confidence=1.0)
                self._persist_session_locked(sess, self.vibe.get_mode(sess.umo, now=now))
                return
            self.room_budget.record_human_turn(turn.umo, now=now, count=len(turn.items))

        if len(plans) == 1:
            await self._process_planned_turn(sess, turn, plans[0], now=now, pending_sent=pending_sent)
            return
        for plan in plans:
            sub_turn = m.DebounceResult(
                umo=turn.umo, user_id=plan.primary_item.user_id or turn.user_id, consolidated_text=plan.consolidated_text,
                items=list(plan.target_items), metadata={**turn.metadata, "superseded": False},
            )
            await self._process_planned_turn(sess, sub_turn, plan, now=time.time(), pending_sent=pending_sent)

    async def _process_planned_turn(
        self, sess: UMOSession, turn: m.DebounceResult, plan: BatchPlan, *, now: float, pending_sent: list[ReplySentEvent]
    ) -> None:
        trace = lt.init_turn_trace(turn.umo, ingest_ms=self._last_ingest_ms.get(turn.umo, 0.0), turn_metadata=turn.metadata, items=plan.target_items or turn.items)
        async with sess.lock:
            node, target_uid, target_text, reply_meta = ts.resolve_batch_dag_node(sess.dag, plan, turn, bot_id=sess.bot_id, now=now)
            vibe_mode = self.vibe.get_mode(sess.umo, now=now)
            telemetrics = self.vibe.get_telemetrics(sess.umo, now=now)
            base_routing, candidates, history = self.router.route_deterministic(
                sess.dag, node, bot_id=sess.bot_id, bot_names=tuple(self.config.bot_names), exclude_msg_ids=plan.merged_msg_ids,
            )
            snap = (node.msg_id, node.sender_name, sess.persona_id, sess.bot_id, sess.previous_state, sess.is_private, sess.group_id)

        msg_id, sender_name, persona_id, bot_id, prev_state, is_private, group_id = snap
        target_speakers = {it.user_id for it in plan.target_items if it.user_id} | ({target_uid} if target_uid else set())
        coalesce_n = int(turn.metadata.get("coalesce_count") or 0)
        can_barge_in = (not plan.multi_speaker_ambient) and coalesce_n < d.DEFAULT_MAX_BARGE_IN_COALESCES
        delivery, dkeys = dc.register_active_delivery(self, umo=turn.umo, target_speakers=target_speakers, is_private=is_private, can_barge_in_pre_send=can_barge_in)
        g_prof = self.get_group_profiles().get(group_id) if group_id else None
        eff_presence = str(g_prof.get("presence_knob")) if isinstance(g_prof, dict) and g_prof.get("presence_knob") else self.config.presence_knob
        eff_shadow = self.is_shadow_mode_for(group_id)
        trigger_event = plan.primary_item.event or next((it.event for it in reversed(plan.target_items) if it.event is not None), turn.last_event)
        boundary = private_boundary_decision(plan.target_items[-1].text, msg_id) if is_private and plan.target_items else None
        prefetch_job: pf.PrefetchJob | None = None
        try:
            if can_barge_in:
                own_items = [it for it in plan.target_items if not it.user_id or it.user_id == target_uid] or plan.target_items
                self.debounce.begin_judging(turn, user_id=target_uid, items=own_items)

            if boundary is None:
                prefetch_job = pf.maybe_start_prefetch(
                    self, sess, umo=turn.umo, group_id=group_id, persona_id=persona_id, target_text=target_text,
                    target_uid=target_uid, sender_name=sender_name, msg_id=msg_id, history=history, vibe_mode_value=vibe_mode.value,
                    base_routing=base_routing, image_attachments=plan.image_attachments, trigger_event=trigger_event,
                    is_private=is_private, multi_speaker_ambient=plan.multi_speaker_ambient, reply_meta=reply_meta, eff_shadow=eff_shadow,
                )

            t_route0 = time.monotonic()
            if is_private or base_routing.explicit_mention or base_routing.explicit_reply_to_bot:
                routing: m.RoutingResult = base_routing
            else:
                routing_chat_pid = str(self.runtime_tuning.get("discussion_llm_provider") or self.config.reply_provider)
                cancelled, routing = await dc.await_cancellable(
                    self.router.attribute_out_of_lock(
                        base=base_routing, text=target_text, author_id=target_uid, bot_id=bot_id,
                        candidates=candidates, history=history, backend=self.config.routing_backend, llm=self.hub.llm,
                        rerank_provider=self.config.rerank_provider, chat_provider=routing_chat_pid, umo=turn.umo,
                    ),
                    delivery.cancel_ev,
                )
                if cancelled or not self.debounce.is_turn_current(turn):
                    return
                async with sess.lock:
                    if routing.topic_id and msg_id in sess.dag.nodes:
                        sess.dag.assign_topic(sess.dag.nodes[msg_id], routing.topic_id)
                        if self.image_store is not None:
                            self.image_store.update_topic(turn.umo, msg_id, routing.topic_id)
            trace.routing_ms = (time.monotonic() - t_route0) * 1000.0

            dec_input = m.DecisionInput(
                umo=turn.umo, group_id=group_id, user_id=target_uid, sender_name=sender_name, text=target_text, msg_id=msg_id,
                persona_id=persona_id, vibe_mode=vibe_mode, telemetrics=telemetrics, routing=routing, recent_history=history,
                explicit_mention=routing.explicit_mention, vocative_mention=routing.vocative_mention,
                explicit_reply_to_bot=routing.explicit_reply_to_bot, ongoing_bot_thread=routing.ongoing_bot_thread,
                is_private=is_private, presence_knob=eff_presence, previous_state=prev_state, bot_names=tuple(self.config.bot_names),
                force_complete=bool(turn.metadata.get("force_complete")) or coalesce_n >= d.DEFAULT_MAX_BARGE_IN_COALESCES, metadata=reply_meta,
            )
            t_dctx0 = time.monotonic()
            dec_input = await self.hub.bus.run_middleware("before_decision_context", dec_input, timeout=0.5, concurrent=True)
            trace.decision_ctx_ms = (time.monotonic() - t_dctx0) * 1000.0
            is_direct = routing.explicit_mention or routing.explicit_reply_to_bot or routing.vocative_mention or is_private
            is_ongoing = routing.ongoing_bot_thread
            ts.apply_homeostatic_context(self, dec_input, umo=turn.umo, presence_knob=eff_presence, is_direct=is_direct, is_ongoing=is_ongoing, now=now)
            t_dec0 = time.monotonic()
            if boundary is None:
                cancelled, decision = await dc.await_cancellable(self._invoke_decider(dec_input, msg_id), delivery.cancel_ev)
            else:
                cancelled, decision = delivery.cancel_ev.is_set(), boundary
            trace.decision_ms = (time.monotonic() - t_dec0) * 1000.0
            if cancelled or not self.debounce.is_turn_current(turn):
                return
            if await ts.handle_post_decision_wait(
                self, sess, turn, plan, decision, msg_id=msg_id, target_uid=target_uid, is_direct=is_direct,
                is_ongoing=is_ongoing, eff_shadow=eff_shadow, vibe_mode=vibe_mode, keep_judging_on_reply=can_barge_in, dec_input=dec_input,
            ):
                return
            gate_blocked, peer_bots = ts.apply_post_decision_gates(
                self, decision, umo=turn.umo, target_uid=target_uid, presence_knob=eff_presence, is_direct=is_direct, is_ongoing=is_ongoing, now=now,
            )
            self.store.record_decision(
                umo=turn.umo, msg_id=msg_id, user_id=target_uid, should_reply=decision.should_reply, action=decision.action,
                reason=decision.reason, backend=f"{decision.backend}:shadow" if (eff_shadow and decision.should_reply) else decision.backend, confidence=decision.confidence,
            )
            snapshot_id = dr.capture_decision_snapshot(self, dec_input, decision)
            async with sess.lock:
                sess.last_decision, sess.previous_state = decision, decision.state
                self._persist_session_locked(sess, vibe_mode)

            if not decision.should_reply or eff_shadow or gate_blocked or self._reply_generator is None:
                return
            delivery.decided_to_reply = True
            delivered = await self._generate_and_deliver(
                sess=sess, turn=turn, batch_plan=plan, delivery=delivery, umo=turn.umo, target_uid=target_uid, target_text=target_text,
                msg_id=msg_id, sender_name=sender_name, persona_id=persona_id, group_id=group_id, vibe_mode=vibe_mode, mpm=telemetrics.mpm,
                history=history, routing=routing, decision=decision, image_attachments=plan.image_attachments, trigger_event=trigger_event,
                multi_speaker_ambient=plan.multi_speaker_ambient, is_direct=is_direct, is_ongoing=is_ongoing, reply_meta=reply_meta,
                snapshot_id=snapshot_id, prefetch_job=prefetch_job, trace=trace, pending_sent=pending_sent,
            )
            if delivered and target_uid in peer_bots:
                pkey = (turn.umo, target_uid)
                used, _ = self._peer_bot_rounds.get(pkey, (0, 0.0))
                self._peer_bot_rounds[pkey] = (used + 1, time.time())
        finally:
            if prefetch_job is not None and not prefetch_job.consumed:
                await prefetch_job.cancel()
            self.debounce.finish_judging(turn)
            dc.unregister_active_delivery(self, delivery, dkeys)

    def resolve_reply_provider_id(self, *, is_private: bool = False) -> str:
        """Resolve effective reply provider ID (honoring `private_reply_provider_id` in private chats)."""
        if is_private and (priv := str(self.runtime_tuning.get("private_reply_provider_id") or "").strip()):
            return priv
        return str(self.config.reply_provider or "").strip()

    async def _invoke_slot(self, slot_id: str, invoke: Callable[[Any], Any], coerce: Callable[[Any], Any], fallback: Callable[[], Any]) -> Any:
        cands = self.hub.slots.get_active_candidates(slot_id)
        if cands and cands[0].provider_id != BUILTIN_PROVIDER_ID:
            cand = cands[0]
            try:
                res = invoke(cand.handler)
                raw = await asyncio.wait_for(res, timeout=10.0) if inspect.isawaitable(res) else res
                out = coerce(raw)
                self.hub.slots.record_success(slot_id, cand.provider_id)
                return out
            except Exception as exc:
                self.hub.slots.record_failure(slot_id, cand.provider_id, exc)
                logger.warning("Slot '%s' provider '%s' failed (%s); falling back to builtin.", slot_id, cand.provider_id, exc)
        res = fallback()
        return await res if inspect.isawaitable(res) else res

    async def _invoke_decider(self, dec_input: m.DecisionInput, msg_id: str) -> ParticipationDecision:
        if dec_input.is_private and (boundary := private_boundary_decision(dec_input.text, msg_id)):
            return boundary
        return await self._invoke_slot("chat.decider", lambda h: h(dec_input), lambda r: m.coerce_decision(r, msg_id), lambda: self.decider(dec_input))

    async def _invoke_pacer(self, *, text: str, mode: GroupChatMode, **kwargs: Any) -> m.PacedPlan:
        return await self._invoke_slot("chat.pacer", lambda h: h(text=text, mode=mode, **kwargs), lambda r: m.coerce_plan(r, mode), lambda: self.pacer(text=text, mode=mode, **kwargs))

    def cancel_user_delivery(self, umo: str, user_id: str = "") -> bool:
        """Signal in-flight reply generations/pacings for `(umo, user_id)` or whole room (`""` / `__room__`) to stop."""
        return dc.cancel_active_delivery(self, umo, user_id)

    async def _generate_and_deliver(
        self, *, sess: UMOSession, turn: m.DebounceResult, batch_plan: BatchPlan, delivery: dc.ActiveDelivery,
        umo: str, target_uid: str, target_text: str, msg_id: str, sender_name: str, persona_id: str,
        group_id: str, vibe_mode: GroupChatMode, mpm: float, history: list[dict[str, Any]],
        routing: m.RoutingResult, decision: ParticipationDecision, image_attachments: list[dict[str, Any]],
        trigger_event: Any, multi_speaker_ambient: bool = False, is_direct: bool = False,
        is_ongoing: bool = False, reply_meta: dict[str, Any] | None = None, snapshot_id: int = 0,
        prefetch_job: pf.PrefetchJob | None = None, trace: lt.TurnLatencyTrace | None = None,
        pending_sent: list[ReplySentEvent] | None = None,
    ) -> bool:
        cancel_ev, tr = delivery.cancel_ev, trace or lt.TurnLatencyTrace(umo=umo)
        if decision.backend == PRIVATE_BOUNDARY_BACKEND:
            ctx = ReplyContext(
                umo=umo, group_id=group_id, persona_id=persona_id, trigger_text=target_text,
                sender_id=target_uid, sender_name=sender_name, history=history, extra=reply_meta or {},
            )
            return await dc.build_and_deliver_draft(
                self, sess=sess, turn=turn, batch_plan=batch_plan, delivery=delivery, ctx=ctx, umo=umo, group_id=group_id,
                msg_id=msg_id, target_uid=target_uid, target_text=target_text, persona_id=persona_id, vibe_mode=vibe_mode,
                mpm=mpm, routing=routing, decision=decision, draft_text="好啦", staged_atts=[],
                short_close=True, allow_ambient_skip=False, is_direct=is_direct, is_ongoing=is_ongoing,
                snapshot_id=snapshot_id, budget_enter=time.monotonic(), trace=tr, pending_sent=pending_sent,
            )
        allow_ambient_skip = not is_direct and not is_ongoing and not sess.is_private and not routing.explicit_reply_to_bot
        group_close = decision.action == "close" and not sess.is_private
        reply_text = str((reply_meta or {}).get("reply_text") or "")
        final_tier = tp.select_context_tier(
            action=decision.action, state=decision.state, length=decision.length, is_private=sess.is_private,
            trigger_text=target_text, reply_text=reply_text,
            tiered_enabled=bool(self.runtime_tuning.get("tiered_context_budget_enabled", d.DEFAULT_TIERED_CONTEXT_BUDGET_ENABLED)),
        )
        tr.context_tier = final_tier
        voice = None
        if group_id and not sess.is_private and not group_close:
            voice = self.social_voice.plan(
                umo=umo, persona=persona_id, uid=target_uid, text=target_text, decision=decision,
                tier=final_tier, multi=multi_speaker_ambient, ongoing=is_ongoing,
            )
        motive = ""
        if voice and allow_ambient_skip and not multi_speaker_ambient:
            motive = gi.motive(target_text, routing, sess.dag, time.time())
            if gi.skip_unmotivated(decision, motive):
                self.store.record_decision(umo=umo, msg_id=msg_id, user_id=target_uid, should_reply=False,
                                           action="ignore", reason="no_public_motive", backend="delivery", confidence=1.0)
                return False
        goal_block = ts.build_reply_goal_block(
            decision, multi_speaker_ambient=multi_speaker_ambient, allow_ambient_skip=allow_ambient_skip,
            group_close=group_close, expression=voice.hint + motive if voice else "",
        )
        fresh_persona = sess.persona_prompt if (sess.persona_prompt and (time.monotonic() - sess.persona_prompt_at) <= d.DEFAULT_PERSONA_CACHE_TTL_SECONDS) else ""
        cancelled, ctx = await pf.resolve_reply_context(
            bus=self.hub.bus, prefetch=prefetch_job, cancel_ev=cancel_ev, final_tier=final_tier, decision=decision,
            routing=routing, umo=umo, group_id=group_id, persona_id=persona_id, target_text=target_text, target_uid=target_uid,
            sender_name=sender_name, msg_id=msg_id, history=history, vibe_mode_value=vibe_mode.value,
            image_attachments=image_attachments, trigger_event=trigger_event, is_private=sess.is_private,
            multi_speaker_ambient=multi_speaker_ambient, reply_meta=reply_meta or {}, dag=sess.dag, image_store=self.image_store,
            runtime_tuning=self.runtime_tuning, goal_block=goal_block,
            timeout=float(self.runtime_tuning.get("reply_context_timeout_seconds", d.DEFAULT_REPLY_CONTEXT_TIMEOUT_SECONDS)),
            trace=tr, cached_persona_prompt=fresh_persona, cached_persona_at=sess.persona_prompt_at if fresh_persona else 0.0,
        )
        if cancelled or ctx is None or cancel_ev.is_set() or not self.debounce.is_turn_current(turn):
            return False

        if voice:
            ctx.extra["expression_mode"] = voice.mode
            if not multi_speaker_ambient and not image_attachments and not (ctx.extra.get("_image_context") or {}).get("attached_count"):
                ctx.history = gi.focused_history(ctx.history, sess.dag, routing, msg_id, target_uid,
                                                 tp.resolve_history_limit(self.config.reply_history_messages, final_tier))
        tool_profile = tp.select_tool_profile(
            action=decision.action, state=decision.state, length=decision.length, is_private=sess.is_private,
            multi_speaker_ambient=multi_speaker_ambient, trigger_text=target_text, reply_text=reply_text,
            has_unattached_images=tp.has_unattached_recent_images(ctx.extra),
            has_current_images=bool(image_attachments),
            tiered_enabled=bool(self.runtime_tuning.get("tiered_tool_routing_enabled", d.DEFAULT_TIERED_TOOL_ROUTING_ENABLED)),
        )
        if voice and not image_attachments and decision.length != "detailed" and final_tier != "full":
            self.social_voice.prepare_comfort(ctx, direct=is_direct, ongoing=is_ongoing, multi=multi_speaker_ambient)
            if ctx.extra.get("comfort_kind"):
                tool_profile = "lean"
        ctx.extra["tool_profile"] = tr.tool_profile = tool_profile
        budget_enter, gen_enter = time.monotonic(), []

        async def _timed_gen() -> str:
            gen_enter.append(time.monotonic())
            return await self._reply_generator(ctx, decision)  # type: ignore[misc]

        with self.hub.open_turn_staging(umo, ctx.extra) as staged_turn:
            try:
                cancelled, draft_text = await dc.await_cancellable(
                    self.budget.run("reply", _timed_gen, provider_id=self.resolve_reply_provider_id(is_private=sess.is_private) or "host_default", acquire_timeout=45.0),
                    cancel_ev,
                )
                if cancelled:
                    return False
            except Exception as exc:
                logger.warning("Reply generation failed for %s: %s", umo, exc)
                self.store.record_decision(umo=umo, msg_id=msg_id, user_id=target_uid, should_reply=False, action="ignore", reason=f"reply_error:{type(exc).__name__}", backend="delivery", confidence=1.0)
                if not group_close and (decision.backend == "builtin:direct" or sess.is_private or routing.explicit_reply_to_bot) and self._segment_sender and not cancel_ev.is_set():
                    with contextlib.suppress(Exception):
                        await self._segment_sender(umo, group_id, "刚才走神了一下，稍等再叫我～", {"fallback_notice": True})
                return False
        if ctx.extra.get("comfort_kind"):
            draft_text = comfort.finish(ctx, draft_text)
        gen_done = time.monotonic()
        gen_start = gen_enter[0] if gen_enter else budget_enter
        tr.budget_wait_ms, tr.llm_gen_ms = max(0.0, (gen_start - budget_enter) * 1000.0), max(0.0, (gen_done - gen_start) * 1000.0)
        staged_atts = ts.collect_staged_attachments(staged_turn, ctx.extra)
        if cancel_ev.is_set() or not self.debounce.is_turn_current(turn) or (not (draft_text or "").strip() and not staged_atts):
            return False
        return await dc.build_and_deliver_draft(
            self, sess=sess, turn=turn, batch_plan=batch_plan, delivery=delivery, ctx=ctx, umo=umo, group_id=group_id,
            msg_id=msg_id, target_uid=target_uid, target_text=target_text, persona_id=persona_id, vibe_mode=vibe_mode,
            mpm=mpm, routing=routing, decision=decision, draft_text=draft_text or "", staged_atts=staged_atts,
            short_close=group_close, allow_ambient_skip=allow_ambient_skip, is_direct=is_direct, is_ongoing=is_ongoing,
            snapshot_id=snapshot_id, budget_enter=budget_enter, trace=tr, pending_sent=pending_sent,
        )

    def _persist_session_locked(self, sess: UMOSession, vibe_mode: GroupChatMode) -> None:
        self.store.upsert_session(
            sess.umo, group_id=sess.group_id, persona_id=sess.persona_id, vibe_mode=vibe_mode.value,
            cooldown_until=sess.cooldown_until, last_activity=sess.last_activity,
            turn_count=sess.turn_count, reply_count=sess.reply_count, state={"previous_state": sess.previous_state},
        )

    async def tick_idle(self, *, default_persona_id: str = "") -> int:
        return await ts.emit_idle_ticks(self, default_persona_id=default_persona_id)

    async def set_cooldown(self, umo: str, seconds: float) -> dict[str, Any]:
        sess = self._sessions.get(umo)
        if sess is None:
            persisted = self.store.get_session(umo)
            if persisted is None:
                raise KeyError(f"Unknown session '{umo}'.")
            gid = str(persisted.get("group_id") or "")
            sess = self._get_or_create_session(umo, group_id=gid, is_private=not bool(gid), persona_id=str(persisted.get("persona_id") or ""))
        async with sess.lock:
            sess.cooldown_until = (time.time() + float(seconds)) if seconds > 0 else 0.0
            self._persist_session_locked(sess, self.vibe.get_mode(umo))
        return self.session_summary(sess)

    async def reset_session(self, umo: str) -> None:
        self.cancel_user_delivery(umo, "")
        await self.debounce.reset_session(umo)
        self._sessions.pop(umo, None)
        self._last_ingest_ms.pop(umo, None)
        ts.evict_session_runtime(self, umo)
        self.store.delete_session(umo)

    def session_summary(self, sess: UMOSession) -> dict[str, Any]:
        from .admin_ops import build_session_summary
        return build_session_summary(self, sess)

    def list_sessions(self) -> list[dict[str, Any]]:
        return [self.session_summary(s) for s in sorted(self._sessions.values(), key=lambda s: s.last_activity, reverse=True)]

    def get_session_detail(self, umo: str) -> dict[str, Any]:
        from .admin_ops import build_session_detail
        return build_session_detail(self, umo)

    def overview_snapshot(self) -> dict[str, Any]:
        from .admin_ops import build_overview_snapshot
        return build_overview_snapshot(self)

    async def send_proactive_outreach(self, **kwargs: Any) -> dict[str, Any]:
        from .console_ops import dispatch_proactive_outreach
        return await dispatch_proactive_outreach(self, **kwargs)

    async def close(self) -> None:
        for k_umo, _ in list(self._active_deliveries):
            dc.cancel_active_delivery(self, k_umo, "")
        self._active_deliveries.clear()
        await self.debounce.close()
        await lt.drain_background_tasks(self._bg_tasks)
        if self.image_store is not None:
            await self.image_store.aclose()
        await self.hub.io.shutdown()
        await self.hub.llm.shutdown()
