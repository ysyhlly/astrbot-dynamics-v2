"""Core UMO-isolated dialogue scheduler orchestrating debounce, DAG, SDK slots, and pacing."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..defaults import DEFAULT_MAX_BARGE_IN_COALESCES, DEFAULT_SESSION_MAX_COUNT
from ..models import (
    CoreConfig,
    DebounceResult,
    DecisionInput,
    GroupChatMode,
    PacedPlan,
    PacedSegment,
    ParticipationDecision,
    RoutingResult,
    coerce_decision,
    coerce_plan,
)
from ..sdk import (
    BUILTIN_PROVIDER_ID,
    ExtensionHandle,
    IdleTickEvent,
    PersonaChangedEvent,
    ReplyContext,
    ReplyDraft,
    TurnEvent,
)
from ..store import CoreSessionStore, RecentImageStore
from . import decision_replay as dr
from . import delivery_control as dc
from . import image_context as img_ctx
from . import tuning_sync as ts
from .budget import AgentBudgetScheduler
from .command_guard import is_command_text
from .debounce import DebounceBuffer
from .decider import BuiltinParticipationDecider
from .graph import ConversationDAG, ConversationRouter
from .pacer import BuiltinPacer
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
    bot_id: str = "bot"
    dag: ConversationDAG = field(init=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cooldown_until: float = 0.0
    last_activity: float = field(default_factory=time.time)
    last_reply_at: float = 0.0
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
        self.budget = AgentBudgetScheduler(capacity=config.max_concurrent_agents, bg_idle_grace_seconds=20.0 if config.max_concurrent_agents <= 1 else 0.0)
        self.hub.llm.configure(concurrency_limit=config.max_concurrent_agents)
        self.hub.llm.bind_budget(self.budget)
        self.decider = BuiltinParticipationDecider(self.hub.llm, backend=config.participation_backend, decision_provider=config.decision_provider)
        self.pacer = BuiltinPacer()
        self._sessions: dict[str, UMOSession] = {}
        self._group_profiles_cache: dict[str, dict[str, Any]] | None = None
        self._group_profiles_ver: int = -1
        self._started_at = time.time()
        self.runtime_tuning: dict[str, Any] = {
            "reply_prompt": "", "peer_bot_ids": [], "peer_bot_max_rounds": 3, "peer_bot_reset_seconds": 1800.0,
            "proactive_quota_enabled": True, "proactive_quota_per_hour": 2, "console_show_message_content": False,
            "discussion_llm_provider": "", "private_reply_provider_id": "", "deep_cooling_minutes": 15.0, "reply_timeout": 60.0, "command_prefix": "/",
        }
        self._peer_bot_rounds: dict[tuple[str, str], tuple[int, float]] = {}
        self._outreach_timestamps: dict[str, list[float]] = {}
        self._active_deliveries: dict[tuple[str, str], set[dc.ActiveDelivery]] = {}
        self.handle.register_slot("chat.decider", BUILTIN_PROVIDER_ID, self.decider, label="内置 Jev / LLM 参与决策器", description="基于封闭词表的参与决策器，支持 Jev 原生抉择模型与普通 LLM 切换。", is_builtin=True)
        self.handle.register_slot("chat.pacer", BUILTIN_PROVIDER_ID, self.pacer, label="内置自然分段节奏器", description="结合群聊氛围的去模板化分段与拟人化打字节奏控制。", is_builtin=True)
        self._restore_persisted_state()

    def _restore_persisted_state(self) -> None:
        ts.restore_persisted_state(self)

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
        self.budget.configure(capacity=config.max_concurrent_agents, bg_idle_grace_seconds=20.0 if config.max_concurrent_agents <= 1 else 0.0)
        self.hub.llm.configure(concurrency_limit=config.max_concurrent_agents)
        self.decider.configure(backend=config.participation_backend, decision_provider=config.decision_provider)
        if persist:
            base = self._base_config.to_dict()
            diff = {k: v for k, v in config.to_dict().items() if v != base.get(k)}
            self.store.save_config_override({**diff, "_diff_version": 2})
        return self.config

    def _get_or_create_session(
        self, umo: str, *, group_id: str, is_private: bool = False, persona_id: str = "", bot_id: str = "bot"
    ) -> UMOSession:
        sess = self._sessions.get(umo)
        if sess is None:
            if len(self._sessions) >= DEFAULT_SESSION_MAX_COUNT:
                oldest = min(self._sessions.values(), key=lambda s: s.last_activity)
                self._sessions.pop(oldest.umo, None)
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
        persona_id: str = "", bot_id: str = "bot", is_private: bool = False, event: Any = None,
        timestamp: float | None = None, immediate: bool = False, dispatch_async: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Ingest an incoming platform message into UMO state and debounce buffer."""
        if not self.config.is_scope_enabled(group_id, is_private=is_private):
            return False
        extra_meta = dict(metadata or {})
        clean = (text or "").strip()
        if not clean:
            if extra_meta.get("image_attachments"):
                clean = "[图片]"
            else:
                return False
        cmd_prefix = str(self.runtime_tuning.get("command_prefix") or "/")
        if is_command_text(clean, prefixes=(cmd_prefix, "/")):
            return False

        now = time.time() if timestamp is None else float(timestamp)
        mid = msg_id or f"m_{uuid.uuid4().hex[:12]}"
        mentions = list(mentioned_users or ())
        sess = self._get_or_create_session(
            umo, group_id=group_id, is_private=is_private, persona_id=persona_id, bot_id=bot_id
        )
        node_meta = img_ctx.record_ingested_images(self.image_store, umo=umo, msg_id=mid, user_id=user_id, sender_name=sender_name, extra_meta=extra_meta, reply_to_id=reply_to_id, timestamp=now)

        persona_changed: PersonaChangedEvent | None = None
        quoted_bot, quoted_node = False, None
        async with sess.lock:
            if persona_id and sess.persona_id and sess.persona_id != persona_id:
                persona_changed = PersonaChangedEvent(umo=umo, old_persona_id=sess.persona_id, new_persona_id=persona_id, timestamp=now)
            if persona_id:
                sess.persona_id = persona_id
            if bot_id:
                sess.bot_id = bot_id
            sess.last_activity = now
            sess.turn_count += 1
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
                timestamp=now, reply_to_id=reply_to_id, mentioned_users=mentions, is_bot=False,
                metadata=node_meta or None,
            )

        if persona_changed is not None:
            await self.hub.bus.emit("on_persona_changed", persona_changed)

        explicit_mention = bool(bot_id and bot_id in mentions)
        is_reply_to_bot = quoted_bot or bool(bot_id and reply_sender_id == bot_id)
        await self.hub.bus.emit(
            "on_turn_ingested",
            TurnEvent(umo=umo, group_id=group_id, sender_id=user_id, sender_name=sender_name, text=clean, timestamp=now, message_id=mid, is_bot=False, mentions_bot=explicit_mention, persona_id=sess.persona_id, metadata=turn_meta),
            concurrent=True,
        )

        g_prof = self.get_group_profiles().get(group_id) if group_id else None
        raw_db = g_prof.get("debounce_seconds") if isinstance(g_prof, dict) else None
        try:
            eff_debounce = float(raw_db) if raw_db is not None else None
        except (TypeError, ValueError):
            eff_debounce = None
        direct_tail = (not immediate) and (explicit_mention or is_private or is_reply_to_bot)
        if dc.trigger_user_barge_in(self, umo=umo, user_id=user_id, is_private=is_private):
            self.room_budget.record_barge_in(umo, now=now)
        await self.debounce.ingest(
            umo=umo, user_id=user_id, text=clean, event=event, on_flush=self._on_turn_flushed,
            sender_name=sender_name, msg_id=mid, reply_to_id=reply_to_id, mentioned_users=mentions,
            image_attachments=extra_meta.get("image_attachments"),
            immediate=immediate, room_batch=(not is_private), direct_tail=direct_tail,
            base_cooldown=eff_debounce, dispatch_async=dispatch_async,
        )
        return True

    async def _on_turn_flushed(self, turn: DebounceResult) -> None:
        """Process a consolidated turn strictly out-of-lock for all model & SDK I/O."""
        sess = self._sessions.get(turn.umo)
        if sess is None or not turn.consolidated_text.strip() or not self.debounce.is_turn_current(turn):
            return
        async with sess.turn_lock:
            if not self.debounce.is_turn_current(turn):
                return
            await self.debounce.set_umo_busy(turn.umo, True)
            try:
                await self._process_flushed_turn(sess, turn)
            finally:
                self.debounce.finish_judging(turn)
                await self.debounce.set_umo_busy(turn.umo, False)

    async def _process_flushed_turn(self, sess: UMOSession, turn: DebounceResult) -> None:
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
            await self._process_planned_turn(sess, turn, plans[0], now=now)
            return
        for plan in plans:
            sp_uid = plan.primary_item.user_id or turn.user_id
            sub_turn = DebounceResult(
                umo=turn.umo, user_id=sp_uid, consolidated_text=plan.consolidated_text,
                items=list(plan.target_items), metadata={**turn.metadata, "superseded": False},
            )
            await self._process_planned_turn(sess, sub_turn, plan, now=time.time())

    async def _process_planned_turn(self, sess: UMOSession, turn: DebounceResult, plan: BatchPlan, *, now: float) -> None:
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
        can_barge_in = (not plan.multi_speaker_ambient) and coalesce_n < DEFAULT_MAX_BARGE_IN_COALESCES
        delivery, dkeys = dc.register_active_delivery(
            self, umo=turn.umo, target_speakers=target_speakers, is_private=is_private, can_barge_in_pre_send=can_barge_in
        )
        try:
            if can_barge_in:
                own_items = [it for it in plan.target_items if not it.user_id or it.user_id == target_uid] or plan.target_items
                self.debounce.begin_judging(turn, user_id=target_uid, items=own_items)
            if is_private:
                routing: RoutingResult = base_routing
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

            g_prof = self.get_group_profiles().get(group_id) if group_id else None
            eff_presence = str(g_prof.get("presence_knob")) if isinstance(g_prof, dict) and g_prof.get("presence_knob") else self.config.presence_knob
            eff_shadow = self.is_shadow_mode_for(group_id)

            dec_input = DecisionInput(
                umo=turn.umo, group_id=group_id, user_id=target_uid, sender_name=sender_name,
                text=target_text, msg_id=msg_id, persona_id=persona_id, vibe_mode=vibe_mode,
                telemetrics=telemetrics, routing=routing, recent_history=history,
                explicit_mention=routing.explicit_mention, vocative_mention=routing.vocative_mention,
                explicit_reply_to_bot=routing.explicit_reply_to_bot, ongoing_bot_thread=routing.ongoing_bot_thread,
                is_private=is_private, presence_knob=eff_presence, previous_state=prev_state,
                bot_names=tuple(self.config.bot_names),
                force_complete=bool(turn.metadata.get("force_complete")) or coalesce_n >= DEFAULT_MAX_BARGE_IN_COALESCES,
                metadata=reply_meta,
            )
            dec_input = await self.hub.bus.run_middleware("before_decision_context", dec_input, timeout=0.5, concurrent=True)
            is_direct = routing.explicit_mention or routing.explicit_reply_to_bot or routing.vocative_mention or is_private
            is_ongoing = routing.ongoing_bot_thread
            ts.apply_homeostatic_context(self, dec_input, umo=turn.umo, presence_knob=eff_presence, is_direct=is_direct, is_ongoing=is_ongoing, now=now)
            cancelled, decision = await dc.await_cancellable(self._invoke_decider(dec_input, msg_id), delivery.cancel_ev)
            if cancelled or not self.debounce.is_turn_current(turn):
                return
            if await ts.handle_post_decision_wait(
                self, sess, turn, plan, decision, msg_id=msg_id, target_uid=target_uid,
                is_direct=is_direct, is_ongoing=is_ongoing, eff_shadow=eff_shadow, vibe_mode=vibe_mode,
                keep_judging_on_reply=can_barge_in, dec_input=dec_input,
            ):
                return
            gate_blocked, peer_bots = ts.apply_post_decision_gates(
                self, decision, umo=turn.umo, target_uid=target_uid, presence_knob=eff_presence,
                is_direct=is_direct, is_ongoing=is_ongoing, now=now,
            )
            self.store.record_decision(
                umo=turn.umo, msg_id=msg_id, user_id=target_uid, should_reply=decision.should_reply, action=decision.action,
                reason=decision.reason, backend=f"{decision.backend}:shadow" if (eff_shadow and decision.should_reply) else decision.backend,
                confidence=decision.confidence,
            )
            snapshot_id = dr.capture_decision_snapshot(self, dec_input, decision)
            async with sess.lock:
                sess.last_decision = decision
                sess.previous_state = decision.state
                self._persist_session_locked(sess, vibe_mode)

            if not decision.should_reply or eff_shadow or gate_blocked or self._reply_generator is None:
                return
            trigger_event = plan.primary_item.event or next((it.event for it in reversed(plan.target_items) if it.event is not None), turn.last_event)
            delivered = await self._generate_and_deliver(
                sess=sess, turn=turn, batch_plan=plan, delivery=delivery, umo=turn.umo,
                target_uid=target_uid, target_text=target_text, msg_id=msg_id, sender_name=sender_name,
                persona_id=persona_id, group_id=group_id, vibe_mode=vibe_mode, mpm=telemetrics.mpm,
                history=history, routing=routing, decision=decision, image_attachments=plan.image_attachments,
                trigger_event=trigger_event, multi_speaker_ambient=plan.multi_speaker_ambient,
                is_direct=is_direct, is_ongoing=is_ongoing, reply_meta=reply_meta, snapshot_id=snapshot_id,
            )
            if delivered and target_uid in peer_bots:
                pkey = (turn.umo, target_uid)
                used, _ = self._peer_bot_rounds.get(pkey, (0, 0.0))
                self._peer_bot_rounds[pkey] = (used + 1, time.time())
        finally:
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

    async def _invoke_decider(self, dec_input: DecisionInput, msg_id: str) -> ParticipationDecision:
        return await self._invoke_slot("chat.decider", lambda h: h(dec_input), lambda r: coerce_decision(r, msg_id), lambda: self.decider(dec_input))

    async def _invoke_pacer(self, *, text: str, mode: GroupChatMode, **kwargs: Any) -> PacedPlan:
        return await self._invoke_slot("chat.pacer", lambda h: h(text=text, mode=mode, **kwargs), lambda r: coerce_plan(r, mode), lambda: self.pacer(text=text, mode=mode, **kwargs))

    def cancel_user_delivery(self, umo: str, user_id: str = "") -> bool:
        """Signal in-flight reply generations/pacings for `(umo, user_id)` or whole room (`""` / `__room__`) to stop."""
        return dc.cancel_active_delivery(self, umo, user_id)

    async def _generate_and_deliver(
        self, *, sess: UMOSession, turn: DebounceResult, batch_plan: BatchPlan, delivery: dc.ActiveDelivery,
        umo: str, target_uid: str, target_text: str, msg_id: str, sender_name: str, persona_id: str,
        group_id: str, vibe_mode: GroupChatMode, mpm: float, history: list[dict[str, Any]],
        routing: RoutingResult, decision: ParticipationDecision, image_attachments: list[dict[str, Any]],
        trigger_event: Any, multi_speaker_ambient: bool = False, is_direct: bool = False,
        is_ongoing: bool = False, reply_meta: dict[str, Any] | None = None, snapshot_id: int = 0,
    ) -> bool:
        cancel_ev = delivery.cancel_ev
        ctx = ReplyContext(
            umo=umo, group_id=group_id, persona_id=persona_id, trigger_text=target_text,
            sender_id=target_uid, sender_name=sender_name, history=history,
            extra={
                "vibe_mode": vibe_mode.value, "decision": decision.to_dict(), "routing": routing.to_dict(),
                "image_attachments": image_attachments, "event": trigger_event,
                "is_private": sess.is_private, "multi_speaker_ambient": multi_speaker_ambient, **(reply_meta or {}),
            },
        )
        if (trig_node := sess.dag.nodes.get(msg_id)) is not None:
            img_ctx.prepare_reply_image_context(ctx, dag=sess.dag, node=trig_node, routing=routing, image_store=self.image_store, runtime_tuning=self.runtime_tuning)
        allow_ambient_skip = not is_direct and not is_ongoing and not sess.is_private and not routing.explicit_reply_to_bot
        if goal_block := ts.build_reply_goal_block(decision, multi_speaker_ambient=multi_speaker_ambient, allow_ambient_skip=allow_ambient_skip):
            ctx.add_block("dynamics_goal", goal_block)
        if reply_prompt := str(self.runtime_tuning.get("reply_prompt") or "").strip():
            ctx.add_block("dynamics_style", reply_prompt[:2000])
        ctx = await self.hub.bus.run_middleware("before_reply_context", ctx)
        if cancel_ev.is_set() or not self.debounce.is_turn_current(turn):
            return False
        gen_started = time.monotonic()
        with self.hub.open_turn_staging(umo, ctx.extra) as staged_turn:
            try:
                cancelled, draft_text = await dc.await_cancellable(
                    self.budget.run(
                        "reply", lambda: self._reply_generator(ctx, decision),  # type: ignore[misc]
                        provider_id=self.resolve_reply_provider_id(is_private=sess.is_private) or "host_default", acquire_timeout=45.0,
                    ),
                    cancel_ev,
                )
                if cancelled:
                    return False
            except Exception as exc:
                logger.warning("Reply generation failed for %s: %s", umo, exc)
                self.store.record_decision(
                    umo=umo, msg_id=msg_id, user_id=target_uid, should_reply=False,
                    action="ignore", reason=f"reply_error:{type(exc).__name__}", backend="delivery", confidence=1.0,
                )
                if (decision.backend == "builtin:direct" or sess.is_private or routing.explicit_reply_to_bot) and self._segment_sender and not cancel_ev.is_set():
                    try:
                        await self._segment_sender(umo, group_id, "刚才走神了一下，稍等再叫我～", {"fallback_notice": True})
                    except Exception:
                        pass
                return False
        staged_atts = ts.collect_staged_attachments(staged_turn, ctx.extra)
        if cancel_ev.is_set() or not self.debounce.is_turn_current(turn) or (not (draft_text or "").strip() and not staged_atts):
            return False
        if allow_ambient_skip and not staged_atts and ts.is_ambient_skip_reply(draft_text):
            self.room_budget.record_ambient_skip(umo)
            self.store.record_decision(umo=umo, msg_id=msg_id, user_id=target_uid, should_reply=False, action="ignore", reason="ambient_self_skip", backend="reply_gate", confidence=1.0)
            if snapshot_id > 0:
                self.store.update_decision_snapshot_action(snapshot_id, action="ambient_self_skip", decision_json={**decision.to_dict(), "should_reply": False, "action": "ambient_self_skip", "reason": "ambient_self_skip"})
            return False
        draft = ReplyDraft(
            umo=umo, group_id=group_id, persona_id=persona_id, text=(draft_text or "").strip(),
            attachments=staged_atts,
            metadata={"decision": decision.to_dict(), "trigger_msg_id": msg_id},
        )
        draft = await self.hub.bus.run_middleware("after_reply_draft", draft)
        draft.text = self.pacer.style_shaper.clean_media_placeholders(draft.text)
        if cancel_ev.is_set() or not self.debounce.is_turn_current(turn) or draft.suppress or (not draft.text.strip() and not draft.attachments):
            return False
        if draft.text.strip():
            plan = await self._invoke_pacer(
                text=draft.text, mode=vibe_mode, input_text=target_text, mpm=mpm,
                elapsed_gen_seconds=time.monotonic() - gen_started, delay_scale=decision.delay_scale,
                jitter_seed=f"{umo}:{msg_id}", target_length=decision.length, is_private=sess.is_private,
            )
        else:
            plan = PacedPlan(segments=[PacedSegment(text="", delay_seconds=0.0)], mode=vibe_mode.value, backend="attachment_only")

        target_msg_ids = {msg_id, *batch_plan.merged_msg_ids}

        def _on_first_send(send_ts: float) -> None:
            delivery.sent_any = True
            delivery.first_sent_ts = send_ts
            self.debounce.finish_judging(turn)

        sent_att_records: list[dict[str, Any]] = []
        sent_segments, sent_atts = await dc.deliver_paced_segments(
            self, umo=umo, group_id=group_id, plan=plan, attachments=draft.attachments,
            base_meta={"trigger_msg_id": msg_id}, cancel_ev=cancel_ev,
            is_private=sess.is_private, delay_scale=decision.delay_scale,
            on_first_send=_on_first_send,
            resolve_quote_msg_id=lambda: dc.resolve_auto_quote_msg_id(
                sess, msg_id=msg_id, target_msg_ids=target_msg_ids, split_multi_direct=batch_plan.split_multi_direct
            ),
            sent_attachments_out=sent_att_records,
        )
        if not sent_segments and not sent_atts:
            return False
        await dc.finalize_sent_reply(
            self, sess=sess, umo=umo, group_id=group_id, msg_id=msg_id, persona_id=persona_id,
            vibe_mode=vibe_mode, routing=routing, is_direct=is_direct, is_ongoing=is_ongoing,
            draft_text=draft.text, sent_segments=sent_segments, sent_att_records=sent_att_records,
            first_sent_ts=delivery.first_sent_ts, reply_ctx=ctx,
        )
        return True

    def _persist_session_locked(self, sess: UMOSession, vibe_mode: GroupChatMode) -> None:
        self.store.upsert_session(
            sess.umo, group_id=sess.group_id, persona_id=sess.persona_id, vibe_mode=vibe_mode.value,
            cooldown_until=sess.cooldown_until, last_activity=sess.last_activity,
            turn_count=sess.turn_count, reply_count=sess.reply_count, state={"previous_state": sess.previous_state},
        )

    async def tick_idle(self, *, default_persona_id: str = "") -> int:
        now, fallback_pid = time.time(), str(default_persona_id or "").strip()
        if not self._sessions:
            await self.hub.bus.emit("on_idle_tick", IdleTickEvent(umo="", persona_id=fallback_pid or "default", now=now, idle_seconds=0.0, metadata={"heartbeat": True}))
            return 1
        emitted, seen_personas = 0, set()
        for sess in list(self._sessions.values()):
            if sess.persona_id:
                seen_personas.add(sess.persona_id)
            await self.hub.bus.emit("on_idle_tick", IdleTickEvent(umo=sess.umo, persona_id=sess.persona_id, now=now, idle_seconds=max(0.0, now - sess.last_activity), metadata={"group_id": sess.group_id}))
            emitted += 1
        if fallback_pid and fallback_pid not in seen_personas:
            await self.hub.bus.emit("on_idle_tick", IdleTickEvent(umo="", persona_id=fallback_pid, now=now, idle_seconds=0.0, metadata={"heartbeat": True}))
            emitted += 1
        return emitted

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
        if self.image_store is not None:
            await self.image_store.aclose()
        await self.hub.io.shutdown()
        await self.hub.llm.shutdown()
