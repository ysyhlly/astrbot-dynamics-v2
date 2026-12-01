"""Runtime orchestration for DynamicsMemoryPlugin (stores, slots, hooks, access control, maintenance)."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import (
    BUILTIN_PROVIDER_ID,
    DynamicsHub,
    ExtensionHandle,
    IdleTickEvent,
    PersonaChangedEvent,
    ReplyContext,
    ReplySentEvent,
    TurnEvent,
    get_hub,
)

from ..api import get_config_manager, register_memory_api
from ..defaults import API_PREFIX, DEFAULT_CONFIG, PLUGIN_ID, PLUGIN_VERSION
from ..models import EvidenceTurn
from ..store import ChronicleStore, UnifiedMemoryStore
from .chronicle import ChronicleService
from .commands import MemoryCommandSuite
from .extraction import UnifiedExtractionService
from .learning import LearningService
from .recall import HybridRecallService
from .text_utils import index_text

logger = logging.getLogger("dynamics_memory.runtime")

_MAINTENANCE_INTERVAL_S = 3600.0
_EXTRACT_FAILURE_COOLDOWN_S = 300.0
_EXTRACT_BG_TIMEOUT_S = 50.0
_MAX_EXTRACT_PER_TICK = 2


def _parse_id_set(raw: Any) -> set[str]:
    if not raw:
        return set()
    if isinstance(raw, (list, tuple, set)):
        return {str(x).strip() for x in raw if str(x).strip()}
    parts = str(raw).replace("，", ",").replace("\n", ",").split(",")
    return {p.strip() for p in parts if p.strip()}


class DynamicsMemoryRuntime:
    """Owns unified SQLite stores, services, SDK hooks/slots, and REST registration."""

    def __init__(
        self,
        db_path: Path,
        config: dict[str, Any] | None = None,
        *,
        hub: DynamicsHub | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self._hub: DynamicsHub = hub if hub is not None else get_hub()
        mgr = get_config_manager()
        self.config: dict[str, Any] = mgr.normalize({**DEFAULT_CONFIG, **(config or {})})

        self.store = UnifiedMemoryStore(self.db_path)
        self.store.init()
        saved_cfg = self.store.get_setting("plugin_config", {})
        if isinstance(saved_cfg, dict) and saved_cfg:
            self.config.update(mgr.normalize({**self.config, **saved_cfg}))

        self.chronicle_store = ChronicleStore(self.store)
        self.relation_store = self.store.relations

        self.handle: ExtensionHandle = self._hub.register_extension(
            PLUGIN_ID,
            PLUGIN_VERSION,
            title="群间记忆",
            description="统一混合召回记忆、社交与表达学习及群史记。",
            official=True,
            api_prefix=API_PREFIX,
        )

        self.recall_service = HybridRecallService(self.store, self.handle, self.config)
        self.learning_service = LearningService(self.store)
        self.chronicle_service = ChronicleService(self.store, self.chronicle_store, self.handle, self.config)
        self.extraction_service = UnifiedExtractionService(
            self.store, self.learning_service, self.chronicle_service, self.handle, self.config
        )
        self.commands = MemoryCommandSuite(
            self.store,
            self.chronicle_store,
            self.recall_service,
            self.learning_service,
            self.chronicle_service,
            self.config,
        )
        self._inflight_extractions: set[str] = set()
        self._extract_cooldown_until: dict[str, float] = {}
        self._last_maintenance: dict[str, float] = {}

        self._register_slots_and_hooks()
        register_memory_api(
            self.handle,
            self.store,
            self.chronicle_store,
            self.recall_service,
            self.learning_service,
            self.chronicle_service,
            self.extraction_service,
        )

    def _is_umo_allowed(self, umo: str, group_id: str = "") -> bool:
        disabled = _parse_id_set(self.config.get("access_control_disabled_ids"))
        if umo in disabled or (group_id and group_id in disabled):
            return False
        if self.config.get("access_control_whitelist_enabled", False):
            allowed = _parse_id_set(self.config.get("access_control_allowed_ids"))
            if allowed and umo not in allowed and (not group_id or group_id not in allowed):
                return False
        return True

    def _register_slots_and_hooks(self) -> None:
        self.handle.register_slot(
            "memory.retriever",
            BUILTIN_PROVIDER_ID,
            self.recall_service.builtin_retrieve,
            label="内置混合召回（BM25 + 向量）",
            description="基于 SQLite FTS5 BM25 与延迟加载向量余弦融合，支持原文证据溯源与冲突检测。",
        )
        self.handle.register_slot(
            "memory.reranker",
            BUILTIN_PROVIDER_ID,
            self.recall_service.builtin_rerank,
            label="内置语境重排器",
            description="通过 SDK 重排网关对保留限定词的摘录重排，未配置重排模型时自动降级本地重排。",
        )
        self.handle.on("on_turn_ingested", self._on_turn_ingested, priority=20)
        self.handle.on("after_reply_sent", self._on_reply_sent, priority=50)
        self.handle.on("on_idle_tick", self._on_idle_tick, priority=50)
        self.handle.on("on_persona_changed", self._on_persona_changed, priority=50)
        self.handle.use("before_reply_context", self._before_reply_context, priority=20)

    async def _on_turn_ingested(self, event: TurnEvent) -> None:
        if not event.umo or not event.text.strip():
            return
        if not self._is_umo_allowed(event.umo, event.group_id):
            return
        hidden = await self.store.arun(lambda: self.chronicle_store.is_hidden(event.umo, "member", event.sender_id))
        tokenizer = str(self.config.get("tokenizer", "builtin"))
        turn = EvidenceTurn(
            umo=event.umo,
            group_id=event.group_id,
            persona_id=event.persona_id,
            sender_id=event.sender_id,
            sender_name=event.sender_name,
            role="assistant" if event.is_bot else "user",
            text=event.text[:4000],
            message_id=event.message_id,
            timestamp=event.timestamp,
            hidden=hidden,
            metadata=dict(event.metadata),
        )
        await self.store.arun(
            lambda: self.store.add_evidence(turn, indexed_tokens=index_text(turn.text, tokenizer=tokenizer))
        )
        if not event.is_bot and not hidden and self.config.get("learning_group_relations_enabled", True):
            meta = event.metadata if isinstance(event.metadata, dict) else {}
            await self.store.arun(
                lambda: self.relation_store.record_turn_interaction(
                    event.umo,
                    event.sender_id,
                    event.sender_name,
                    event.timestamp,
                    adjacency_window_s=float(self.config.get("learning_relation_adjacency_window_seconds", 90) or 90),
                    adjacency_weight=float(self.config.get("learning_relation_adjacency_weight", 1.5) or 1.5),
                    reply_to_id=str(meta.get("reply_to_sender_id", "") or ""),
                    reply_weight=float(self.config.get("learning_relation_reply_weight", 8.0) or 8.0),
                    mentioned_ids=list(meta.get("mentioned_ids") or []),
                    at_weight=float(self.config.get("learning_relation_at_weight", 5.0) or 5.0),
                )
            )

    async def _on_reply_sent(self, event: ReplySentEvent) -> None:
        if not event.umo or not event.reply_text.strip() or not self._is_umo_allowed(event.umo, event.group_id):
            return
        tokenizer = str(self.config.get("tokenizer", "builtin"))
        turn = EvidenceTurn(
            umo=event.umo,
            group_id=event.group_id,
            persona_id=event.persona_id,
            sender_id="bot",
            sender_name="Bot",
            role="assistant",
            text=event.reply_text[:4000],
            timestamp=event.timestamp,
            extracted=True,
            metadata=dict(event.metadata),
        )
        await self.store.arun(
            lambda: self.store.add_evidence(turn, indexed_tokens=index_text(turn.text, tokenizer=tokenizer))
        )

    def _find_ready_extraction_umos(self, event_umo: str, min_turns: int) -> list[str]:
        if event_umo:
            row = self.store.fetchone(
                "SELECT COUNT(*) AS c FROM evidence WHERE umo = ? AND extracted = 0 AND hidden = 0",
                (event_umo,),
            )
            return [event_umo] if (row and int(row["c"] or 0) >= min_turns) else []
        rows = self.store.fetchall(
            """
            SELECT umo FROM evidence
            WHERE extracted = 0 AND hidden = 0
            GROUP BY umo
            HAVING COUNT(*) >= ?
            ORDER BY MAX(timestamp) DESC
            LIMIT 8
            """,
            (min_turns,),
        )
        return [str(r["umo"]) for r in rows if r["umo"]]

    async def _on_idle_tick(self, event: IdleTickEvent) -> None:
        now = time.time()
        min_turns = max(1, int(self.config.get("extraction_min_turns", 6) or 6))
        ready_umos = await self.store.arun(lambda: self._find_ready_extraction_umos(event.umo, min_turns))

        submitted = 0
        for umo in ready_umos:
            if submitted >= _MAX_EXTRACT_PER_TICK:
                break
            if not self._is_umo_allowed(umo) or umo in self._inflight_extractions:
                continue
            if now < self._extract_cooldown_until.get(umo, 0.0):
                continue
            self._inflight_extractions.add(umo)

            async def _run_extract(u: str = umo, p: str = event.persona_id) -> None:
                failed = False
                try:
                    res = await self.extraction_service.extract_pending_turns(u, persona_id=p)
                    failed = bool(res.get("error"))
                except BaseException:
                    failed = True
                    raise
                finally:
                    if failed:
                        self._extract_cooldown_until[u] = time.time() + _EXTRACT_FAILURE_COOLDOWN_S
                    else:
                        self._extract_cooldown_until.pop(u, None)
                    self._inflight_extractions.discard(u)

            ok = self.handle.llm.submit_background(
                _run_extract,
                name=f"memory-extract:{umo}",
                timeout=_EXTRACT_BG_TIMEOUT_S,
            )
            if ok:
                submitted += 1
            else:
                self._inflight_extractions.discard(umo)

        # Hourly pure-SQLite maintenance runs staggered (at most 1 UMO per tick, zero LLM queue slots).
        maint_pool = [event.umo] if event.umo else await self.store.arun(self.store.list_active_umos)
        for umo in maint_pool:
            if not self._is_umo_allowed(umo) or umo in self._inflight_extractions:
                continue
            if (now - self._last_maintenance.get(umo, 0.0)) >= _MAINTENANCE_INTERVAL_S:
                await self.store.arun(lambda u=umo: self.extraction_service.run_maintenance(u))
                self._last_maintenance[umo] = time.time()
                break

    async def _on_persona_changed(self, event: PersonaChangedEvent) -> None:
        logger.info("Persona switched in %s: %s -> %s", event.umo, event.old_persona_id, event.new_persona_id)

    async def _before_reply_context(self, ctx: ReplyContext) -> ReplyContext:
        if not ctx.umo or not ctx.trigger_text.strip() or not self._is_umo_allowed(ctx.umo, ctx.group_id):
            return ctx
        eff_persona = ctx.persona_id if self.config.get("filtering_settings_use_persona_filtering", True) else ""
        hits = await self.recall_service.recall(ctx.umo, ctx.trigger_text, persona_id=eff_persona)
        if mem_block := self.recall_service.format_context_block(hits):
            ctx.add_block("memory", mem_block)
        learning_block = await self.store.arun(
            lambda: self.learning_service.build_reply_context_block(
                ctx.umo, persona_id=eff_persona, sender_id=ctx.sender_id, query=ctx.trigger_text, config=self.config
            )
        )
        if learning_block:
            ctx.add_block("learning", learning_block)
        ctx.extra["memory_hits"] = [h.to_dict() for h in hits]
        return ctx

    def dispose(self) -> None:
        if not self.handle.disposed:
            self.handle.dispose()
        self.store.close()
