"""LLM tool wrappers and SDK v2 context/reply hooks for stickers and image generation."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from chat_dynamics.sdk import ExtensionHandle, ReplyContext, ReplyDraft, ReplySentEvent, TurnEvent

from ..defaults import MAX_IMAGE_BYTES, scopes_match
from .generation_service import GenerationService
from .sticker_library import StickerLibraryService
from .templates_limits import _scope_candidates, format_deny_reason
from .url_guard import UnsafeImageURLError, fetch_safe_image_bytes

logger = logging.getLogger("visual_media.llm_tools")

_MEME_TAG_RE = re.compile(r"\[\s*MEME\s*[:：]\s*([A-Za-z0-9_-]+)\s*\]", re.IGNORECASE)
_ANY_MEME_TAG_RE = re.compile(r"\[\s*MEME(?:\s*[:：][^\]\n]{0,80})?\s*\]", re.IGNORECASE)
_EXPLICIT_MEDIA_RE = re.compile(
    r"表情包|表情|贴纸|斗图|发张图|发个图|来张图|\bmeme\b|\bsticker\b|\bgif\b",
    re.IGNORECASE,
)
_SERIOUS_RE = re.compile(
    r"```|\b(?:traceback|exception|syntaxerror|stack\s*trace|http\s*[45]\d\d)\b|"
    r"(?:报错|堆栈|源码|数据库|命令行|葬礼|医院|紧急故障)",
    re.IGNORECASE,
)
_POS_REACTION_RE = re.compile(r"哈哈|笑死|好可爱|可爱|好图|偷了|收了|草|绝了|👍|😂|🤣|❤️|😍", re.IGNORECASE)
_NEG_REACTION_RE = re.compile(r"什么鬼|看不懂|发错|别发图|别发表情|闭嘴|刷屏", re.IGNORECASE)


class VisualToolSuite:
    """Provides LLM tool functions and SDK v2 pipeline hooks for visual_media."""

    def __init__(
        self,
        handle: ExtensionHandle,
        library: StickerLibraryService,
        generation: GenerationService,
        *,
        auto_collect_default: bool = False,
        config_getter: Any = None,
        feedback_store: Any = None,
    ) -> None:
        self.handle = handle
        self.library = library
        self.generation = generation
        self.auto_collect_default = auto_collect_default
        self._config_getter = config_getter
        self.feedback_store = feedback_store
        self._bg_collect_tasks: set[asyncio.Task[Any]] = set()
        self._bg_collect_events: set[asyncio.Event] = set()

    def _cfg(self) -> dict[str, Any]:
        val = self._config_getter() if callable(self._config_getter) else None
        return val if isinstance(val, dict) else {}

    @staticmethod
    def _target_allowed(scope_key: str, *, mode: str, whitelist: list[Any], blacklist: list[Any]) -> bool:
        cands = _scope_candidates(scope_key)
        if not cands:
            return True
        wl = {str(x).strip() for x in whitelist if str(x).strip()}
        bl = {str(x).strip() for x in blacklist if str(x).strip()}
        if mode == "blacklist_first":
            if cands & bl:
                return False
            return not wl or bool(cands & wl)
        if wl:
            return bool(cands & wl)
        return not bool(cands & bl)

    @staticmethod
    def _sticker_visible_in_scope(entry: Any, scope_key: str) -> bool:
        if entry.scope_mode not in {"public", "group"}:
            return False
        if entry.scope_mode == "group" and entry.origin_scope:
            if not scope_key:
                return False
            return scopes_match(entry.origin_scope, scope_key)
        return True

    def register_hooks(self) -> None:
        """Attach SDK v2 middleware and event listeners."""
        self.handle.use("before_reply_context", self.before_reply_context, priority=40)
        self.handle.use("after_reply_draft", self.after_reply_draft, priority=40)
        self.handle.on("after_reply_sent", self.after_reply_sent, priority=50)
        self.handle.on("on_turn_ingested", self.on_turn_ingested, priority=60)

    # ── SDK v2 Pipeline Hooks ─────────────────────────────────────────────

    async def before_reply_context(self, ctx: ReplyContext) -> ReplyContext:
        """Prefetch top candidate stickers and inject a compact prompt hint."""
        tier = str(ctx.extra.get("context_tier") or "full").strip().lower()
        decision = ctx.extra.get("decision")
        decision_action = str(decision.get("action") or "").strip().lower() if isinstance(decision, dict) else ""
        playful = any(word in ctx.trigger_text for word in ("哈哈", "笑死", "呜呜", "绷不住", "好耶", "贴贴"))
        if decision_action == "close" or (tier == "minimal" and not playful):
            return ctx
        cfg = self._cfg()
        if not bool(cfg.get("llm_joint_reply", True)) or not bool(cfg.get("auto_send_meme", True)):
            return ctx
        scope_key = ctx.group_id or ctx.umo
        if not self._target_allowed(
            scope_key,
            mode=str(cfg.get("send_target_filter_mode", "whitelist_first")),
            whitelist=list(cfg.get("send_target_whitelist") or []),
            blacklist=list(cfg.get("send_target_blacklist") or []),
        ):
            return ctx
        policy = await asyncio.to_thread(self.library.get_policy, scope_key, ctx.persona_id)
        if not policy.allow_stickers or policy.frequency == "off":
            return ctx

        text = ctx.trigger_text.strip()
        if not text:
            return ctx
        if (
            bool(cfg.get("joint_reply_preview_context_gate", True))
            and _SERIOUS_RE.search(text)
            and not _EXPLICIT_MEDIA_RE.search(text)
        ):
            return ctx

        raw_max = cfg.get("joint_reply_max_preview_images", 3)
        max_cand = int(3 if raw_max is None else raw_max)
        if max_cand <= 0:
            return ctx
        top_k = min(max_cand, 5 if policy.frequency == "more" else (2 if policy.frequency == "less" else 3))
        if tier == "minimal":
            top_k = 1
        results = await self.library.search_stickers(
            text,
            character=policy.preferred_character,
            scope_key=scope_key,
            persona_id=ctx.persona_id,
            limit=top_k,
            use_embeddings=(tier != "minimal" and decision_action != "acknowledge"),
        )
        if not results:
            return ctx

        lines = [
            f"Optional sticker candidates (frequency={policy.frequency}). "
            "To attach one, include [MEME:<id>] once in your reply (never write literal [图片]/[表情]):"
        ]
        candidate_map: dict[str, dict[str, Any]] = {}
        for item in results:
            stk = item.sticker
            label = stk.overlay_text or stk.description or ",".join(stk.tags) or stk.category
            lines.append(f"- {stk.sticker_id}: {label[:80]} (cat={stk.category})")
            candidate_map[stk.sticker_id] = stk.to_dict()

        ctx.add_block("visual_stickers", "\n".join(lines))
        ctx.extra["visual_sticker_candidates"] = candidate_map
        return ctx

    async def after_reply_draft(self, draft: ReplyDraft) -> ReplyDraft:
        """Resolve [MEME:<id>] control tag into a structured sticker attachment."""
        original_text = draft.text or ""
        matches = list(_MEME_TAG_RE.finditer(original_text))
        if not matches and not _ANY_MEME_TAG_RE.search(original_text):
            return draft

        cfg = self._cfg()
        scope_key = draft.group_id or draft.umo
        policy = self.library.get_policy(scope_key, draft.persona_id)
        cleaned = re.sub(r"\n{3,}", "\n\n", _ANY_MEME_TAG_RE.sub("", original_text)).strip()
        target_ok = self._target_allowed(
            scope_key,
            mode=str(cfg.get("send_target_filter_mode", "whitelist_first")),
            whitelist=list(cfg.get("send_target_whitelist") or []),
            blacklist=list(cfg.get("send_target_blacklist") or []),
        )

        if not bool(cfg.get("auto_send_meme", True)) or not target_ok or not policy.allow_stickers or policy.frequency == "off":
            draft.text = cleaned
            if not cleaned and not draft.attachments:
                draft.suppress = True
            return draft

        # Resolve at most one sticker per reply turn to keep replies natural
        attached = False
        for match in matches:
            sticker_id = match.group(1).strip()
            entry = self.library.store.get_sticker(sticker_id)
            if (
                entry is None
                or not self._sticker_visible_in_scope(entry, scope_key)
                or not entry.file_path
                or not await asyncio.to_thread(Path(entry.file_path).is_file)
            ):
                continue
            draft.attachments.append(
                {
                    "type": "sticker",
                    "sticker_id": entry.sticker_id,
                    "file_path": entry.file_path,
                    "description": entry.description,
                    "overlay_text": entry.overlay_text,
                }
            )
            self.library.record_sent(entry.sticker_id, scope_key=scope_key)
            draft.metadata["visual_sticker_sent"] = entry.sticker_id
            attached = True
            break
        draft.text = cleaned
        if not cleaned and not attached and not draft.attachments:
            draft.suppress = True
        return draft

    @staticmethod
    def _resolve_file_uri(raw_val: str) -> str:
        val = str(raw_val or "").strip()
        if not val.startswith("file://"):
            return val
        sp = urlsplit(val)
        path = unquote(sp.path or "")
        if sp.netloc and sp.netloc.lower() != "localhost":
            path = f"//{sp.netloc}{path}"
        if len(path) >= 3 and path[0] == "/" and path[1].isalpha() and path[2] == ":":
            path = path[1:]
        return path

    async def _load_attachment_bytes(self, item: dict[str, Any], *, proxy: str = "", max_bytes: int = MAX_IMAGE_BYTES) -> bytes | None:
        raw_b = item.get("bytes")
        if isinstance(raw_b, (bytes, bytearray, memoryview)) and raw_b:
            return bytes(raw_b)
        if str(item.get("base64") or "").strip():
            return None
        for key in ("file_path", "url"):
            val = str(item.get(key) or "").strip()
            if not val:
                continue
            if val.startswith(("http://", "https://")):
                try:
                    fetched = await fetch_safe_image_bytes(val, proxy=proxy, max_bytes=max_bytes)
                    if fetched:
                        return fetched
                except UnsafeImageURLError as exc:
                    logger.warning("Blocked unsafe image URL %s: %s", val[:80], exc)
                    continue
                except Exception as exc:
                    logger.debug("Auto-collect download failed for %s: %s", val[:80], exc)
                    continue
            else:
                def _read_local(p_str: str) -> bytes | None:
                    p = Path(p_str)
                    if not p.is_file() or p.stat().st_size > max_bytes:
                        return None
                    return p.read_bytes()

                local = await asyncio.to_thread(_read_local, self._resolve_file_uri(val))
                if local:
                    return local
        return None

    async def after_reply_sent(self, event: ReplySentEvent) -> None:
        """Capture Core Pacer `platform_msg_ids` and sticker delivery outcomes for effectiveness tracking."""
        if self.feedback_store is None:
            return
        meta = event.metadata if isinstance(event.metadata, dict) else {}
        sticker_ids: list[str] = []
        for raw_key in ("staged_sticker_ids", "sticker_ids"):
            vals = meta.get(raw_key)
            if isinstance(vals, (list, tuple)):
                for s in vals:
                    if clean := str(s or "").strip():
                        if clean not in sticker_ids:
                            sticker_ids.append(clean)
        if single := str(meta.get("visual_sticker_sent") or "").strip():
            if single not in sticker_ids:
                sticker_ids.append(single)
        if not sticker_ids:
            return

        scope_key = str(event.group_id or event.umo or "").strip()
        platform_msg_ids = [str(m).strip() for m in (meta.get("platform_msg_ids") or []) if str(m).strip()]
        cancelled = bool(meta.get("barge_in_cancelled") or meta.get("cancelled"))
        delivery_status = str(meta.get("delivery_status") or ("cancelled" if cancelled else "sent")).strip()
        outcomes_map = meta.get("sticker_outcomes") if isinstance(meta.get("sticker_outcomes"), dict) else {}
        default_label = str(meta.get("sticker_outcome") or ("barge_in_cancelled" if cancelled else "delivered")).strip()
        default_score = float(meta.get("reaction_score") or (-0.5 if cancelled else 0.0))

        for sid in sticker_ids:
            per_out = outcomes_map.get(sid) if isinstance(outcomes_map.get(sid), dict) else {}
            label = str(per_out.get("label") or per_out.get("outcome") or default_label).strip()
            score = float(per_out.get("score", default_score))
            mode = "core_pacer" if sid in (meta.get("staged_sticker_ids") or ()) else "meme_tag"
            self.feedback_store.record_delivery(
                scope_key,
                sid,
                umo=event.umo,
                persona_id=event.persona_id,
                platform_msg_ids=platform_msg_ids,
                delivery_mode=mode,
                delivery_status=str(per_out.get("status") or delivery_status),
                reaction_score=score,
                outcome_label=label,
                outcome_meta={k: v for k, v in per_out.items() if k not in {"label", "outcome", "score", "status"}},
                now=event.timestamp,
            )

    def _track_turn_sticker_reaction(self, event: TurnEvent, scope_key: str) -> None:
        if self.feedback_store is None or event.is_bot:
            return
        meta = event.metadata if isinstance(event.metadata, dict) else {}
        explicit = meta.get("sticker_reaction") or meta.get("sticker_outcome")
        if isinstance(explicit, dict):
            self.feedback_store.record_reaction_feedback(
                scope_key,
                sticker_id=str(explicit.get("sticker_id") or ""),
                reply_to_msg_id=str(explicit.get("reply_to_id") or meta.get("reply_to_id") or ""),
                reaction_score=float(explicit.get("score") or 0.0),
                outcome_label=str(explicit.get("label") or explicit.get("outcome") or "explicit_feedback"),
                outcome_meta={"sender_id": event.sender_id},
                now=event.timestamp,
            )
            return
        reply_to_id = str(meta.get("reply_to_id") or "").strip()
        text = str(event.text or "").strip()
        has_images = isinstance(meta.get("image_attachments"), list) and bool(meta.get("image_attachments"))
        score, label = 0.0, ""
        if _NEG_REACTION_RE.search(text):
            score, label = -1.0, "negative_reaction"
        elif _POS_REACTION_RE.search(text):
            score, label = 1.0, "positive_reaction"
        elif reply_to_id and has_images:
            score, label = 0.75, "sticker_reply_back"
        elif reply_to_id:
            score, label = 0.4, "replied_to_sticker"
        if score != 0.0:
            self.feedback_store.record_reaction_feedback(
                scope_key,
                reply_to_msg_id=reply_to_id,
                reaction_score=score,
                outcome_label=label,
                outcome_meta={"sender_id": event.sender_id, "text_preview": text[:60]},
                now=event.timestamp,
            )

    async def _collect_inbound_attachments(
        self, items: list[dict[str, Any]], *, scope_key: str, target_scope_mode: str, proxy: str, max_bytes: int
    ) -> None:
        for item in items:
            try:
                img_bytes = await self._load_attachment_bytes(item, proxy=proxy, max_bytes=max_bytes)
                img_b64 = str(item.get("base64") or "")
                if not img_bytes and not img_b64.strip():
                    continue
                await self.library.collect_sticker(
                    image_bytes=img_bytes, image_base64="" if img_bytes else img_b64,
                    category=str(item.get("category") or "general"), description=str(item.get("description") or ""),
                    overlay_text=str(item.get("overlay_text") or ""), scope_mode=target_scope_mode, origin_scope=scope_key,
                )
            except Exception as exc:
                logger.debug("Auto-collect sticker skipped in %s: %s", scope_key, exc)

    async def wait_pending_auto_collect(self, timeout: float = 5.0) -> None:
        """Await any in-flight background auto-collect jobs (for graceful shutdown / tests)."""
        events = list(self._bg_collect_events)
        if events:
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in events), return_exceptions=True), timeout=timeout)
        tasks = [t for t in self._bg_collect_tasks if not t.done()]
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)

    async def on_turn_ingested(self, event: TurnEvent) -> None:
        """Track human sticker reaction feedback and asynchronously collect inbound image stickers."""
        if event.is_bot:
            return
        scope_key = event.group_id or event.umo
        self._track_turn_sticker_reaction(event, scope_key)
        attachments = event.metadata.get("image_attachments")
        if not isinstance(attachments, list) or not attachments:
            return
        cfg = self._cfg()
        if not self._target_allowed(
            scope_key,
            mode=str(cfg.get("steal_target_filter_mode", "whitelist_first")),
            whitelist=list(cfg.get("steal_target_whitelist") or []),
            blacklist=list(cfg.get("steal_target_blacklist") or []),
        ):
            return
        if not (self.auto_collect_default or bool(cfg.get("auto_collect_stickers", False))):
            policy = await asyncio.to_thread(self.library.get_policy, scope_key, event.persona_id)
            if not policy.auto_collect:
                return
        items = [dict(it) for it in attachments[:3] if isinstance(it, dict)]
        if not items:
            return
        raw_audit = cfg.get("audit_required")
        target_scope_mode = "pending" if (True if raw_audit is None else bool(raw_audit)) else "group"
        proxy = str(cfg.get("proxy") or "").strip()
        max_bytes = max(1, min(64, int(cfg.get("upload_max_mb", 20) or 20))) * 1024 * 1024
        done_evt = asyncio.Event()
        self._bg_collect_events.add(done_evt)

        def _finish() -> None:
            done_evt.set()
            self._bg_collect_events.discard(done_evt)

        async def _run_collect() -> None:
            try:
                await self._collect_inbound_attachments(
                    items, scope_key=scope_key, target_scope_mode=target_scope_mode, proxy=proxy, max_bytes=max_bytes
                )
            finally:
                _finish()

        submit_bg = getattr(getattr(self.handle, "llm", None), "submit_background", None)
        if callable(submit_bg):
            try:
                try:
                    accepted = bool(submit_bg(_run_collect, name=f"visual:auto_collect:{scope_key}", timeout=45.0, on_drop=_finish))
                except TypeError:
                    accepted = bool(submit_bg(_run_collect, name=f"visual:auto_collect:{scope_key}", timeout=45.0))
                if not accepted:
                    _finish()
                return
            except Exception as exc:
                logger.debug("Auto-collect submit_background fallback: %s", exc)
        if len(self._bg_collect_tasks) >= 16:
            _finish()
            return
        task = asyncio.create_task(_run_collect(), name=f"visual:auto_collect:{scope_key}")
        self._bg_collect_tasks.add(task)
        task.add_done_callback(self._bg_collect_tasks.discard)

    # ── LLM Tool Wrappers ─────────────────────────────────────────────────

    async def tool_search_stickers(self, query: str, *, character: str = "", limit: int = 5, scope_key: str = "") -> dict[str, Any]:
        """Search sticker library using hybrid lexical + embedding matching."""
        results = await self.library.search_stickers(query, character=character, scope_key=scope_key, limit=max(1, min(int(limit), 12)))
        return {
            "query": query,
            "count": len(results),
            "items": [
                {
                    "sticker_id": r.sticker.sticker_id, "category": r.sticker.category,
                    "description": r.sticker.description, "overlay_text": r.sticker.overlay_text,
                    "tags": r.sticker.tags, "character": r.sticker.character, "score": round(r.score, 4),
                }
                for r in results
            ],
        }

    async def tool_send_sticker(self, sticker_id: str, *, scope_key: str = "", persona_id: str = "") -> dict[str, Any]:
        """Resolve a sticker for sending and record a repetition-control receipt."""
        cfg = self._cfg()
        if not bool(cfg.get("auto_send_meme", True)):
            return {"ok": False, "error": "stickers_disabled_by_config"}
        if scope_key:
            if not self._target_allowed(
                scope_key,
                mode=str(cfg.get("send_target_filter_mode", "whitelist_first")),
                whitelist=list(cfg.get("send_target_whitelist") or []),
                blacklist=list(cfg.get("send_target_blacklist") or []),
            ):
                return {"ok": False, "error": "stickers_blocked_by_target_filter"}
            policy = self.library.get_policy(scope_key, persona_id)
            if not policy.allow_stickers or policy.frequency == "off":
                return {"ok": False, "error": "stickers_disabled_by_policy"}
        entry = self.library.store.get_sticker(sticker_id)
        if entry is None:
            return {"ok": False, "error": f"sticker_not_found:{sticker_id}"}
        if not self._sticker_visible_in_scope(entry, scope_key):
            return {"ok": False, "error": f"sticker_not_accessible:{sticker_id}"}
        if not entry.file_path or not await asyncio.to_thread(Path(entry.file_path).is_file):
            return {"ok": False, "error": f"sticker_file_missing:{sticker_id}"}
        self.library.record_sent(entry.sticker_id, scope_key=scope_key)
        return {
            "ok": True, "sticker_id": entry.sticker_id, "file_path": entry.file_path,
            "category": entry.category, "description": entry.description,
        }

    async def tool_generate_image(
        self, prompt: str, *, character_key: str = "", template_id: str = "", aspect_ratio: str = "",
        resolution: str = "", reference_ids: list[str] | None = None, scope_key: str = "",
        persona_id: str = "", requester_user: str = "",
    ) -> dict[str, Any]:
        """Generate an image via the active ``visual.image_backend`` slot."""
        if scope_key and not self.library.get_policy(scope_key, persona_id).allow_generation:
            return {"ok": False, "error": "generation_disabled_by_policy"}
        try:
            job = await self.generation.submit_job(
                prompt=prompt, mode="generate", character_key=character_key, template_id=template_id,
                reference_ids=reference_ids, aspect_ratio=aspect_ratio, resolution=resolution,
                requester_scope=scope_key, requester_user=requester_user,
            )
        except (PermissionError, KeyError, ValueError) as exc:
            return {"ok": False, "error": format_deny_reason(str(exc))}
        return {"ok": job.status == "completed", "job": job.to_dict()}

    async def tool_edit_image(
        self, prompt: str, *, reference_ids: list[str] | None = None, character_key: str = "",
        aspect_ratio: str = "1:1", resolution: str = "1K", scope_key: str = "",
        persona_id: str = "", requester_user: str = "",
    ) -> dict[str, Any]:
        """Edit one or more library reference images via ``visual.image_backend``."""
        if not reference_ids and not character_key:
            return {"ok": False, "error": "edit_requires_reference_or_character"}
        if scope_key and not self.library.get_policy(scope_key, persona_id).allow_generation:
            return {"ok": False, "error": "generation_disabled_by_policy"}
        try:
            job = await self.generation.submit_job(
                prompt=prompt, mode="edit", character_key=character_key, reference_ids=reference_ids,
                aspect_ratio=aspect_ratio, resolution=resolution, requester_scope=scope_key, requester_user=requester_user,
            )
        except (PermissionError, KeyError, ValueError) as exc:
            return {"ok": False, "error": format_deny_reason(str(exc))}
        return {"ok": job.status == "completed", "job": job.to_dict()}

    async def tool_list_characters(self) -> dict[str, Any]:
        """List saved character profiles and appearance cues for image generation."""
        chars = self.generation.list_characters()
        return {
            "count": len(chars),
            "items": [
                {"key": c.key, "name": c.name, "appearance": c.appearance[:200], "style": c.style[:120], "reference_count": len(c.references)}
                for c in chars
            ],
        }

    async def tool_list_templates(self, *, category: str = "") -> dict[str, Any]:
        """List available image generation prompt templates."""
        tpls = self.generation.templates.list_templates(category=category) if self.generation.templates else []
        return {
            "count": len(tpls),
            "items": [
                {"template_id": t["template_id"], "name": t["name"], "category": t["category"], "aspect_ratio": t["aspect_ratio"], "resolution": t["resolution"]}
                for t in tpls
            ],
        }

    def tool_definitions(self) -> list[dict[str, Any]]:
        """Return compact JSON-schema metadata for AstrBot LLM tool registration."""
        return [
            {"name": "visual_search_stickers", "description": "按情绪、图上文字、标签或角色检索表情包图库。", "handler": self.tool_search_stickers},
            {"name": "visual_send_sticker", "description": "按 visual_search_stickers 返回的 sticker_id 发送表情包。", "handler": self.tool_send_sticker},
            {"name": "visual_generate_image", "description": "根据提示词和可选角色参考形象或提示词模板生成图片。", "handler": self.tool_generate_image},
            {"name": "visual_edit_image", "description": "根据自然语言指令编辑图库参考图片。", "handler": self.tool_edit_image},
            {"name": "visual_list_characters", "description": "查询已保存的角色档案与参考形象列表。", "handler": self.tool_list_characters},
            {"name": "visual_list_templates", "description": "查询可用的图像生成提示词模板列表。", "handler": self.tool_list_templates},
        ]
