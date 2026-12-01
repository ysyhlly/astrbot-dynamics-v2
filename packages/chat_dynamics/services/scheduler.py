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

from ..defaults import DEFAULT_SESSION_MAX_COUNT
from ..models import (
    CoreConfig,
    DebounceResult,
    DecisionInput,
    GroupChatMode,
    PacedPlan,
    PacedSegment,
    ParticipationDecision,
    RoutingResult,
)
from ..sdk import (
    BUILTIN_PROVIDER_ID,
    DynamicsHub,
    ExtensionHandle,
    IdleTickEvent,
    PersonaChangedEvent,
    ReplyContext,
    ReplyDraft,
    ReplySentEvent,
    TurnEvent,
)
from ..store import CoreSessionStore
from .budget import AgentBudgetScheduler
from .debounce import DebounceBuffer
from .decider import BuiltinParticipationDecider
from .graph import ConversationDAG, ConversationRouter
from .pacer import BuiltinPacer
from .vibe import VibeAnalyzer

logger = logging.getLogger("chat_dynamics.scheduler")

ReplyGenerator = Callable[[ReplyContext, ParticipationDecision], Awaitable[str]]
SegmentSender = Callable[[str, str, str, dict[str, Any]], Awaitable[None]]


def coerce_decision(raw: Any, msg_id: str) -> ParticipationDecision:
    if isinstance(raw, ParticipationDecision):
        return raw
    if isinstance(raw, dict):
        should = bool(raw.get("should_reply", False))
        return ParticipationDecision(
            should_reply=should,
            action=str(raw.get("action") or ("reply" if should else "ignore")),
            state=str(raw.get("state") or "casual"),
            length=str(raw.get("length") or "normal"),
            reason=str(raw.get("reason") or "custom_decider"),
            confidence=float(raw.get("confidence", 1.0)),
            join_probability=float(raw.get("join_probability", 1.0 if should else 0.0)),
            target_msg_id=str(raw.get("target_msg_id") or msg_id),
            backend=str(raw.get("backend") or "custom"),
            goal=str(raw.get("goal") or ""),
        )
    raise TypeError(f"Invalid chat.decider output type: {type(raw).__name__}")


def coerce_plan(raw: Any, mode: GroupChatMode) -> PacedPlan:
    if isinstance(raw, PacedPlan):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("segments"), list):
        segs = [
            PacedSegment(text=str(s.get("text", "")), delay_seconds=float(s.get("delay_seconds", 0.0)))
            for s in raw["segments"]
            if isinstance(s, dict) and str(s.get("text", "")).strip()
        ]
        if segs:
            return PacedPlan(segments=segs, mode=mode.value, total_delay_seconds=sum(s.delay_seconds for s in segs), backend="custom")
    if isinstance(raw, list) and all(isinstance(s, str) for s in raw):
        segs = [PacedSegment(text=s, delay_seconds=0.0) for s in raw if s.strip()]
        if segs:
            return PacedPlan(segments=segs, mode=mode.value, total_delay_seconds=0.0, backend="custom")
    raise TypeError(f"Invalid chat.pacer output type: {type(raw).__name__}")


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

    def __init__(
        self,
        *,
        handle: ExtensionHandle,
        config: CoreConfig,
        store: CoreSessionStore,
        reply_generator: ReplyGenerator | None = None,
        segment_sender: SegmentSender | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.handle = handle
        self.hub: DynamicsHub = handle.hub
        self.config = config
        self.store = store
        self._reply_generator = reply_generator
        self._segment_sender = segment_sender
        self._sleep = sleep_fn

        self.vibe = VibeAnalyzer()
        self.router = ConversationRouter()
        self.debounce = DebounceBuffer(
            base_cooldown=config.debounce_seconds,
            extended_cooldown=config.extended_debounce_seconds,
        )
        self.budget = AgentBudgetScheduler(capacity=config.max_concurrent_agents)
        self.decider = BuiltinParticipationDecider(
            self.hub.llm,
            backend=config.participation_backend,
            decision_provider=config.decision_provider,
        )
        self.pacer = BuiltinPacer()
        self._sessions: dict[str, UMOSession] = {}
        self._started_at = time.time()
        self.runtime_tuning: dict[str, Any] = {
            "reply_prompt": "", "peer_bot_ids": [], "peer_bot_max_rounds": 3,
            "proactive_quota_enabled": True, "proactive_quota_per_hour": 2,
            "deep_cooling_minutes": 15.0, "reply_timeout": 60.0, "command_prefix": "/",
        }
        self._peer_bot_rounds: dict[tuple[str, str], int] = {}
        self._outreach_timestamps: dict[str, list[float]] = {}

        self.handle.register_slot(
            "chat.decider", BUILTIN_PROVIDER_ID, self.decider,
            label="内置 Jev / LLM 参与决策器",
            description="基于封闭词表的参与决策器，支持 Jev 原生抉择模型与普通 LLM 切换。",
            is_builtin=True,
        )
        self.handle.register_slot(
            "chat.pacer", BUILTIN_PROVIDER_ID, self.pacer,
            label="内置自然分段节奏器",
            description="结合群聊氛围的去模板化分段与拟人化打字节奏控制。",
            is_builtin=True,
        )
        self._restore_persisted_state()

    def _restore_persisted_state(self) -> None:
        if saved_cfg := self.store.load_config_override():
            self.apply_config(CoreConfig.from_mapping({**self.config.to_dict(), **saved_cfg}), persist=False)
        for slot_id, active in self.store.load_slot_selections().items():
            try:
                self.hub.slots.set_active(slot_id, active)
            except (KeyError, ValueError):
                pass

    def apply_config(self, config: CoreConfig, *, persist: bool = True) -> CoreConfig:
        self.config = config
        self.debounce.configure(base_cooldown=config.debounce_seconds, extended_cooldown=config.extended_debounce_seconds)
        self.budget.configure(capacity=config.max_concurrent_agents)
        self.decider.configure(backend=config.participation_backend, decision_provider=config.decision_provider)
        if persist:
            self.store.save_config_override(config.to_dict())
        return self.config

    def _get_or_create_session(
        self, umo: str, *, group_id: str, is_private: bool = False, persona_id: str = "", bot_id: str = "bot"
    ) -> UMOSession:
        sess = self._sessions.get(umo)
        if sess is None:
            if len(self._sessions) >= DEFAULT_SESSION_MAX_COUNT:
                oldest = min(self._sessions.values(), key=lambda s: s.last_activity)
                self._sessions.pop(oldest.umo, None)
            sess = UMOSession(umo=umo, group_id=group_id, is_private=is_private, persona_id=persona_id, bot_id=bot_id)
            if persisted := self.store.get_session(umo):
                sess.cooldown_until = float(persisted.get("cooldown_until", 0.0))
                sess.turn_count = int(persisted.get("turn_count", 0))
                sess.reply_count = int(persisted.get("reply_count", 0))
            self._sessions[umo] = sess
        return sess

    async def ingest_message(
        self,
        *,
        umo: str,
        group_id: str,
        user_id: str,
        sender_name: str,
        text: str,
        msg_id: str = "",
        reply_to_id: str = "",
        mentioned_users: list[str] | None = None,
        persona_id: str = "",
        bot_id: str = "bot",
        is_private: bool = False,
        event: Any = None,
        timestamp: float | None = None,
        immediate: bool = False,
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

        now = time.time() if timestamp is None else float(timestamp)
        mid = msg_id or f"m_{uuid.uuid4().hex[:12]}"
        mentions = list(mentioned_users or ())
        sess = self._get_or_create_session(
            umo, group_id=group_id, is_private=is_private, persona_id=persona_id, bot_id=bot_id
        )

        persona_changed: PersonaChangedEvent | None = None
        async with sess.lock:
            if persona_id and sess.persona_id and sess.persona_id != persona_id:
                persona_changed = PersonaChangedEvent(umo=umo, old_persona_id=sess.persona_id, new_persona_id=persona_id, timestamp=now)
            if persona_id:
                sess.persona_id = persona_id
            if bot_id:
                sess.bot_id = bot_id
            sess.last_activity = now
            sess.turn_count += 1
            self.vibe.record_message(umo, clean, timestamp=now, user_id=user_id)
            sess.dag.add_message(
                msg_id=mid, user_id=user_id, sender_name=sender_name, text=clean,
                timestamp=now, reply_to_id=reply_to_id, mentioned_users=mentions, is_bot=False,
            )

        if persona_changed is not None:
            await self.hub.bus.emit("on_persona_changed", persona_changed)

        explicit_mention = bool(bot_id and bot_id in mentions)
        turn_meta = {**extra_meta, "reply_to_id": reply_to_id, "is_private": is_private}
        await self.hub.bus.emit(
            "on_turn_ingested",
            TurnEvent(
                umo=umo, group_id=group_id, sender_id=user_id, sender_name=sender_name,
                text=clean, timestamp=now, message_id=mid, is_bot=False,
                mentions_bot=explicit_mention, persona_id=sess.persona_id,
                metadata=turn_meta,
            ),
        )

        await self.debounce.ingest(
            umo=umo, user_id=user_id, text=clean, event=event, on_flush=self._on_turn_flushed,
            msg_id=mid, reply_to_id=reply_to_id, mentioned_users=mentions,
            immediate=immediate or explicit_mention or is_private,
        )
        return True

    async def _on_turn_flushed(self, turn: DebounceResult) -> None:
        """Process a consolidated turn strictly out-of-lock for all model & SDK I/O."""
        sess = self._sessions.get(turn.umo)
        if sess is None or not turn.consolidated_text.strip():
            return

        now = time.time()
        async with sess.lock:
            if sess.cooldown_until > now:
                sess.last_decision = ParticipationDecision(
                    False, "ignore", "disengaging", "brief", "boundary_or_sensitive", 1.0, 0.0, turn.last_msg_id, "cooldown"
                )
                self._persist_session_locked(sess, self.vibe.get_mode(sess.umo, now=now))
                return
            node = sess.dag.nodes.get(turn.last_msg_id)
            if node is None:
                node = sess.dag.add_message(
                    msg_id=turn.last_msg_id or f"t_{uuid.uuid4().hex[:10]}",
                    user_id=turn.user_id, sender_name=turn.user_id, text=turn.consolidated_text, timestamp=now,
                )
            else:
                node.text = turn.consolidated_text
                merged_mentions = list(dict.fromkeys([*node.mentioned_users, *(u for it in turn.items for u in it.mentioned_users)]))
                node.mentioned_users = merged_mentions
            vibe_mode = self.vibe.get_mode(sess.umo, now=now)
            telemetrics = self.vibe.get_telemetrics(sess.umo, now=now)
            base_routing, candidates, history = self.router.route_deterministic(
                sess.dag, node, bot_id=sess.bot_id, bot_names=tuple(self.config.bot_names)
            )
            snap = (node.msg_id, node.sender_name, sess.persona_id, sess.bot_id, sess.previous_state, sess.is_private, sess.group_id)

        msg_id, sender_name, persona_id, bot_id, prev_state, is_private, group_id = snap
        routing: RoutingResult = await self.router.attribute_out_of_lock(
            base=base_routing, text=turn.consolidated_text, author_id=turn.user_id, bot_id=bot_id,
            candidates=candidates, history=history, backend=self.config.routing_backend, llm=self.hub.llm,
            rerank_provider=self.config.rerank_provider, chat_provider=self.config.decision_provider or self.config.reply_provider,
        )
        async with sess.lock:
            if routing.topic_id and msg_id in sess.dag.nodes:
                sess.dag.assign_topic(sess.dag.nodes[msg_id], routing.topic_id)

        group_profiles = self.store.get_kv("group_profiles", {})
        g_prof = group_profiles.get(group_id) if isinstance(group_profiles, dict) else None
        eff_presence = str(g_prof.get("presence_knob")) if isinstance(g_prof, dict) and g_prof.get("presence_knob") else self.config.presence_knob
        eff_shadow = bool(g_prof["shadow_mode"]) if isinstance(g_prof, dict) and "shadow_mode" in g_prof else self.config.shadow_mode

        dec_input = DecisionInput(
            umo=turn.umo, group_id=group_id, user_id=turn.user_id, sender_name=sender_name,
            text=turn.consolidated_text, msg_id=msg_id, persona_id=persona_id, vibe_mode=vibe_mode,
            telemetrics=telemetrics, routing=routing, recent_history=history,
            explicit_mention=routing.explicit_mention, explicit_reply_to_bot=routing.explicit_reply_to_bot,
            is_private=is_private, presence_knob=eff_presence, previous_state=prev_state,
            bot_names=tuple(self.config.bot_names),
        )
        decision = await self._invoke_decider(dec_input, msg_id)
        self.store.record_decision(
            umo=turn.umo, msg_id=msg_id, user_id=turn.user_id, should_reply=decision.should_reply,
            action=decision.action, reason=decision.reason, backend=decision.backend, confidence=decision.confidence,
        )
        async with sess.lock:
            sess.last_decision = decision
            sess.previous_state = decision.state
            self._persist_session_locked(sess, vibe_mode)

        if not decision.should_reply or eff_shadow or self._reply_generator is None:
            return
        peer_bots = set(self.runtime_tuning.get("peer_bot_ids") or ())
        if turn.user_id in peer_bots:
            pkey = (turn.umo, turn.user_id)
            used = self._peer_bot_rounds.get(pkey, 0)
            if used >= int(self.runtime_tuning.get("peer_bot_max_rounds", 3)):
                return
            self._peer_bot_rounds[pkey] = used + 1

        await self._generate_and_deliver(
            sess=sess, turn=turn, msg_id=msg_id, sender_name=sender_name, persona_id=persona_id,
            group_id=group_id, vibe_mode=vibe_mode, mpm=telemetrics.mpm, history=history,
            routing=routing, decision=decision,
        )

    async def _invoke_decider(self, dec_input: DecisionInput, msg_id: str) -> ParticipationDecision:
        cands = self.hub.slots.get_active_candidates("chat.decider")
        if cands and cands[0].provider_id != BUILTIN_PROVIDER_ID:
            cand = cands[0]
            try:
                res = cand.handler(dec_input)
                raw = await asyncio.wait_for(res, timeout=10.0) if inspect.isawaitable(res) else res
                decision = coerce_decision(raw, msg_id)
                self.hub.slots.record_success("chat.decider", cand.provider_id)
                return decision
            except Exception as exc:
                self.hub.slots.record_failure("chat.decider", cand.provider_id, exc)
                logger.warning("Slot 'chat.decider' provider '%s' failed (%s); falling back to builtin.", cand.provider_id, exc)
        return await self.decider(dec_input)

    async def _invoke_pacer(self, *, text: str, mode: GroupChatMode, **kwargs: Any) -> PacedPlan:
        cands = self.hub.slots.get_active_candidates("chat.pacer")
        if cands and cands[0].provider_id != BUILTIN_PROVIDER_ID:
            cand = cands[0]
            try:
                res = cand.handler(text=text, mode=mode, **kwargs)
                raw = await asyncio.wait_for(res, timeout=10.0) if inspect.isawaitable(res) else res
                plan = coerce_plan(raw, mode)
                self.hub.slots.record_success("chat.pacer", cand.provider_id)
                return plan
            except Exception as exc:
                self.hub.slots.record_failure("chat.pacer", cand.provider_id, exc)
                logger.warning("Slot 'chat.pacer' provider '%s' failed (%s); falling back to builtin.", cand.provider_id, exc)
        return self.pacer(text=text, mode=mode, **kwargs)

    async def _generate_and_deliver(
        self,
        *,
        sess: UMOSession,
        turn: DebounceResult,
        msg_id: str,
        sender_name: str,
        persona_id: str,
        group_id: str,
        vibe_mode: GroupChatMode,
        mpm: float,
        history: list[dict[str, Any]],
        routing: RoutingResult,
        decision: ParticipationDecision,
    ) -> None:
        ctx = ReplyContext(
            umo=turn.umo, group_id=group_id, persona_id=persona_id, trigger_text=turn.consolidated_text,
            sender_id=turn.user_id, sender_name=sender_name, history=history,
            extra={"vibe_mode": vibe_mode.value, "decision": decision.to_dict(), "routing": routing.to_dict()},
        )
        if decision.goal:
            ctx.add_block("dynamics_goal", f"action={decision.action} length={decision.length}\n{decision.goal}")
        if reply_prompt := str(self.runtime_tuning.get("reply_prompt") or "").strip():
            ctx.add_block("dynamics_style", reply_prompt[:2000])
        ctx = await self.hub.bus.run_middleware("before_reply_context", ctx)

        gen_started = time.monotonic()
        try:
            draft_text = await self.budget.run(
                "reply",
                lambda: self._reply_generator(ctx, decision),  # type: ignore[misc]
                provider_id=self.config.reply_provider or "host_default",
            )
        except Exception as exc:
            logger.warning("Reply generation failed for %s: %s", turn.umo, exc)
            return
        if not draft_text or not draft_text.strip():
            return

        draft = ReplyDraft(
            umo=turn.umo, group_id=group_id, persona_id=persona_id, text=draft_text.strip(),
            metadata={"decision": decision.to_dict(), "trigger_msg_id": msg_id},
        )
        draft = await self.hub.bus.run_middleware("after_reply_draft", draft)
        if draft.suppress or (not draft.text.strip() and not draft.attachments):
            return

        if draft.text.strip():
            plan = await self._invoke_pacer(
                text=draft.text, mode=vibe_mode, input_text=turn.consolidated_text,
                mpm=mpm, elapsed_gen_seconds=time.monotonic() - gen_started,
                delay_scale=decision.delay_scale, jitter_seed=f"{turn.umo}:{msg_id}",
            )
        else:
            plan = PacedPlan(segments=[PacedSegment(text="", delay_seconds=0.0)], mode=vibe_mode.value, backend="attachment_only")
        sent_segments: list[str] = []
        for idx, seg in enumerate(plan.segments):
            if seg.delay_seconds > 0:
                await self._sleep(seg.delay_seconds)
            if self._segment_sender is not None:
                meta = {
                    "segment_index": idx,
                    "segment_total": len(plan.segments),
                    "trigger_msg_id": msg_id,
                    "attachments": draft.attachments if idx == len(plan.segments) - 1 else [],
                }
                await self._segment_sender(turn.umo, group_id, seg.text, meta)
            sent_segments.append(seg.text)

        reply_ts = time.time()
        bot_msg_id = f"b_{uuid.uuid4().hex[:12]}"
        async with sess.lock:
            sess.reply_count += 1
            sess.last_reply_at = reply_ts
            sess.last_activity = reply_ts
            bot_node = sess.dag.add_message(
                msg_id=bot_msg_id, user_id=sess.bot_id, sender_name=sess.bot_id,
                text="\n".join(sent_segments), timestamp=reply_ts, reply_to_id=msg_id, is_bot=True,
            )
            if routing.topic_id:
                sess.dag.assign_topic(bot_node, routing.topic_id)
            self._persist_session_locked(sess, vibe_mode)

        await self.hub.bus.emit(
            "after_reply_sent",
            ReplySentEvent(
                umo=turn.umo, group_id=group_id, reply_text=draft.text, segments=sent_segments,
                persona_id=persona_id, timestamp=reply_ts,
                metadata={"bot_msg_id": bot_msg_id, "trigger_msg_id": msg_id, "attachments": draft.attachments},
            ),
        )

    def _persist_session_locked(self, sess: UMOSession, vibe_mode: GroupChatMode) -> None:
        self.store.upsert_session(
            sess.umo, group_id=sess.group_id, persona_id=sess.persona_id, vibe_mode=vibe_mode.value,
            cooldown_until=sess.cooldown_until, last_activity=sess.last_activity,
            turn_count=sess.turn_count, reply_count=sess.reply_count, state={"previous_state": sess.previous_state},
        )

    async def tick_idle(self, *, default_persona_id: str = "") -> int:
        now = time.time()
        fallback_pid = str(default_persona_id or "").strip()
        if not self._sessions:
            ev = IdleTickEvent(umo="", persona_id=fallback_pid or "default", now=now, idle_seconds=0.0, metadata={"heartbeat": True})
            await self.hub.bus.emit("on_idle_tick", ev)
            return 1
        emitted, seen_personas = 0, set()
        for sess in list(self._sessions.values()):
            if sess.persona_id:
                seen_personas.add(sess.persona_id)
            ev = IdleTickEvent(
                umo=sess.umo, persona_id=sess.persona_id, now=now,
                idle_seconds=max(0.0, now - sess.last_activity), metadata={"group_id": sess.group_id},
            )
            await self.hub.bus.emit("on_idle_tick", ev)
            emitted += 1
        if fallback_pid and fallback_pid not in seen_personas:
            hb = IdleTickEvent(umo="", persona_id=fallback_pid, now=now, idle_seconds=0.0, metadata={"heartbeat": True})
            await self.hub.bus.emit("on_idle_tick", hb)
            emitted += 1
        return emitted

    async def set_cooldown(self, umo: str, seconds: float) -> dict[str, Any]:
        if (sess := self._sessions.get(umo)) is None:
            raise KeyError(f"Unknown session '{umo}'.")
        async with sess.lock:
            sess.cooldown_until = (time.time() + float(seconds)) if seconds > 0 else 0.0
            self._persist_session_locked(sess, self.vibe.get_mode(umo))
        return self.session_summary(sess)

    async def reset_session(self, umo: str) -> None:
        await self.debounce.reset_session(umo)
        self.vibe.reset_session(umo)
        self._sessions.pop(umo, None)
        self.store.delete_session(umo)

    def session_summary(self, sess: UMOSession) -> dict[str, Any]:
        now = time.time()
        tm = self.vibe.get_telemetrics(sess.umo, now=now)
        profiles = self.store.get_kv("group_profiles", {})
        g_prof = profiles.get(sess.group_id) if isinstance(profiles, dict) else None
        return {
            "umo": sess.umo, "group_id": sess.group_id, "is_private": sess.is_private,
            "persona_id": sess.persona_id, "vibe_mode": self.vibe.get_mode(sess.umo, now=now).value,
            "mpm": tm.mpm, "unique_speakers": tm.unique_speakers,
            "cooldown_remaining": round(max(0.0, sess.cooldown_until - now), 1),
            "takeover_enabled": self.config.is_scope_enabled(sess.group_id, is_private=sess.is_private),
            "pending_debounce": self.debounce.pending_fragment_count(sess.umo),
            "rate_series": self.vibe.get_rate_series(sess.umo, buckets=12, now=now),
            "profile_override": g_prof,
            "turn_count": sess.turn_count, "reply_count": sess.reply_count,
            "active_topics": len(sess.dag.topics), "node_count": len(sess.dag.nodes),
            "last_activity": sess.last_activity,
            "last_decision": sess.last_decision.to_dict() if sess.last_decision else None,
        }

    def list_sessions(self) -> list[dict[str, Any]]:
        return [self.session_summary(s) for s in sorted(self._sessions.values(), key=lambda s: s.last_activity, reverse=True)]

    def get_session_detail(self, umo: str) -> dict[str, Any]:
        if (sess := self._sessions.get(umo)) is None:
            raise KeyError(f"Unknown session '{umo}'.")
        return {
            **self.session_summary(sess),
            "telemetrics": self.vibe.get_telemetrics(umo).to_dict(),
            "recent_nodes": [n.to_summary() for n in sess.dag.get_recent_nodes(30)],
            "topics": [t.to_dict() for t in sess.dag.topics.values()],
            "recent_decisions": self.store.recent_decisions(umo=umo, limit=20),
        }

    def overview_snapshot(self) -> dict[str, Any]:
        now = time.time()
        cooling = sum(1 for s in self._sessions.values() if s.cooldown_until > now)
        return {
            "enabled": self.config.enable, "shadow_mode": self.config.shadow_mode,
            "presence_knob": self.config.presence_knob,
            "participation_backend": self.config.participation_backend,
            "routing_backend": self.config.routing_backend,
            "debounce_seconds": self.config.debounce_seconds,
            "uptime_seconds": round(max(0.0, now - self._started_at), 1),
            "active_sessions": len(self._sessions),
            "cooling_sessions": cooling,
            "active_debounce_slots": self.debounce.active_slot_count(),
            "pending_fragments": self.debounce.pending_fragment_count(),
            "budget": self.budget.snapshot(), "gateway": self.hub.llm.stats(),
            "recent_decisions": self.store.recent_decisions(limit=15),
        }

    async def send_proactive_outreach(self, **kwargs: Any) -> dict[str, Any]:
        from .console_ops import dispatch_proactive_outreach

        return await dispatch_proactive_outreach(self, **kwargs)

    async def close(self) -> None:
        await self.debounce.close()
        await self.hub.llm.shutdown()
