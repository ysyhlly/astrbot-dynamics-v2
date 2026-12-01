"""LLM tool wrappers and SDK v2 context/reply hooks for stickers and image generation."""

from __future__ import annotations

import re
from typing import Any

from chat_dynamics.sdk import ExtensionHandle, ReplyContext, ReplyDraft, TurnEvent

from .generation_service import GenerationService
from .sticker_library import StickerLibraryService

_MEME_TAG_RE = re.compile(r"\[\s*MEME\s*[:：]\s*([A-Za-z0-9_-]+)\s*\]", re.IGNORECASE)
_EXPLICIT_MEDIA_RE = re.compile(
    r"表情包|表情|贴纸|斗图|发张图|发个图|来张图|\bmeme\b|\bsticker\b|\bgif\b",
    re.IGNORECASE,
)
_SERIOUS_RE = re.compile(
    r"```|\b(?:traceback|exception|syntaxerror|stack\s*trace|http\s*[45]\d\d)\b|"
    r"(?:报错|堆栈|源码|数据库|命令行|葬礼|医院|紧急故障)",
    re.IGNORECASE,
)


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
    ) -> None:
        self.handle = handle
        self.library = library
        self.generation = generation
        self.auto_collect_default = auto_collect_default
        self._config_getter = config_getter

    def _cfg(self) -> dict[str, Any]:
        val = self._config_getter() if callable(self._config_getter) else None
        return val if isinstance(val, dict) else {}

    @staticmethod
    def _target_allowed(scope_key: str, *, mode: str, whitelist: list[Any], blacklist: list[Any]) -> bool:
        if not scope_key:
            return True
        wl = {str(x).strip() for x in whitelist if str(x).strip()}
        bl = {str(x).strip() for x in blacklist if str(x).strip()}
        if mode == "blacklist_first":
            if scope_key in bl:
                return False
            return not wl or scope_key in wl
        if wl:
            return scope_key in wl
        return scope_key not in bl

    def register_hooks(self) -> None:
        """Attach SDK v2 middleware and event listeners."""
        self.handle.use("before_reply_context", self.before_reply_context, priority=40)
        self.handle.use("after_reply_draft", self.after_reply_draft, priority=40)
        self.handle.on("on_turn_ingested", self.on_turn_ingested, priority=60)

    # ── SDK v2 Pipeline Hooks ─────────────────────────────────────────────

    async def before_reply_context(self, ctx: ReplyContext) -> ReplyContext:
        """Prefetch top candidate stickers and inject a compact prompt hint."""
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
        policy = self.library.get_policy(scope_key, ctx.persona_id)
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

        max_cand = max(1, int(cfg.get("joint_reply_max_preview_images", 3) or 3))
        top_k = min(max_cand, 5 if policy.frequency == "more" else (2 if policy.frequency == "less" else 3))
        results = await self.library.search_stickers(
            text,
            character=policy.preferred_character,
            scope_key=scope_key,
            persona_id=ctx.persona_id,
            limit=top_k,
        )
        if not results:
            return ctx

        lines = [
            f"Optional sticker candidates (frequency={policy.frequency}). "
            "To attach one, include [MEME:<id>] once in your reply:"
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
        matches = list(_MEME_TAG_RE.finditer(draft.text or ""))
        if not matches:
            return draft

        scope_key = draft.group_id or draft.umo
        policy = self.library.get_policy(scope_key, draft.persona_id)
        cleaned = _MEME_TAG_RE.sub("", draft.text).strip()
        draft.text = cleaned

        if not policy.allow_stickers or policy.frequency == "off":
            return draft

        # Resolve at most one sticker per reply turn to keep replies natural
        for match in matches:
            sticker_id = match.group(1).strip()
            entry = self.library.store.get_sticker(sticker_id)
            if entry is None:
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
            break
        return draft

    async def on_turn_ingested(self, event: TurnEvent) -> None:
        """Optionally collect inbound image stickers when policy/config enables auto_collect."""
        if event.is_bot:
            return
        attachments = event.metadata.get("image_attachments")
        if not isinstance(attachments, list) or not attachments:
            return
        cfg = self._cfg()
        scope_key = event.group_id or event.umo
        if not self._target_allowed(
            scope_key,
            mode=str(cfg.get("steal_target_filter_mode", "whitelist_first")),
            whitelist=list(cfg.get("steal_target_whitelist") or []),
            blacklist=list(cfg.get("steal_target_blacklist") or []),
        ):
            return
        policy = self.library.get_policy(scope_key, event.persona_id)
        if not (policy.auto_collect or self.auto_collect_default or bool(cfg.get("auto_collect_stickers", False))):
            return
        for item in attachments[:3]:
            if not isinstance(item, dict):
                continue
            try:
                await self.library.collect_sticker(
                    image_bytes=item.get("bytes"),
                    image_base64=str(item.get("base64") or ""),
                    file_path=item.get("file_path"),
                    category=str(item.get("category") or "general"),
                    description=str(item.get("description") or ""),
                    overlay_text=str(item.get("overlay_text") or ""),
                    scope_mode="group",
                    origin_scope=scope_key,
                )
            except Exception:
                continue

    # ── LLM Tool Wrappers ─────────────────────────────────────────────────

    async def tool_search_stickers(
        self,
        query: str,
        *,
        character: str = "",
        limit: int = 5,
        scope_key: str = "",
    ) -> dict[str, Any]:
        """Search sticker library using hybrid lexical + embedding matching."""
        results = await self.library.search_stickers(
            query,
            character=character,
            scope_key=scope_key,
            limit=max(1, min(int(limit), 12)),
        )
        return {
            "query": query,
            "count": len(results),
            "items": [
                {
                    "sticker_id": r.sticker.sticker_id,
                    "category": r.sticker.category,
                    "description": r.sticker.description,
                    "overlay_text": r.sticker.overlay_text,
                    "tags": r.sticker.tags,
                    "character": r.sticker.character,
                    "score": round(r.score, 4),
                }
                for r in results
            ],
        }

    async def tool_send_sticker(
        self,
        sticker_id: str,
        *,
        scope_key: str = "",
        persona_id: str = "",
    ) -> dict[str, Any]:
        """Resolve a sticker for sending and record a repetition-control receipt."""
        if scope_key:
            policy = self.library.get_policy(scope_key, persona_id)
            if not policy.allow_stickers or policy.frequency == "off":
                return {"ok": False, "error": "stickers_disabled_by_policy"}
        entry = self.library.store.get_sticker(sticker_id)
        if entry is None:
            return {"ok": False, "error": f"sticker_not_found:{sticker_id}"}
        self.library.record_sent(entry.sticker_id, scope_key=scope_key)
        return {
            "ok": True,
            "sticker_id": entry.sticker_id,
            "file_path": entry.file_path,
            "category": entry.category,
            "description": entry.description,
        }

    async def tool_generate_image(
        self,
        prompt: str,
        *,
        character_key: str = "",
        template_id: str = "",
        aspect_ratio: str = "",
        resolution: str = "",
        reference_ids: list[str] | None = None,
        scope_key: str = "",
        persona_id: str = "",
    ) -> dict[str, Any]:
        """Generate an image via the active ``visual.image_backend`` slot."""
        if scope_key:
            policy = self.library.get_policy(scope_key, persona_id)
            if not policy.allow_generation:
                return {"ok": False, "error": "generation_disabled_by_policy"}
        job = await self.generation.submit_job(
            prompt=prompt,
            mode="generate",
            character_key=character_key,
            template_id=template_id,
            reference_ids=reference_ids,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            requester_scope=scope_key,
        )
        return {"ok": job.status == "completed", "job": job.to_dict()}

    async def tool_edit_image(
        self,
        prompt: str,
        *,
        reference_ids: list[str] | None = None,
        character_key: str = "",
        aspect_ratio: str = "1:1",
        resolution: str = "1K",
        scope_key: str = "",
        persona_id: str = "",
    ) -> dict[str, Any]:
        """Edit one or more library reference images via ``visual.image_backend``."""
        if not reference_ids and not character_key:
            return {"ok": False, "error": "edit_requires_reference_or_character"}
        if scope_key:
            policy = self.library.get_policy(scope_key, persona_id)
            if not policy.allow_generation:
                return {"ok": False, "error": "generation_disabled_by_policy"}
        job = await self.generation.submit_job(
            prompt=prompt,
            mode="edit",
            character_key=character_key,
            reference_ids=reference_ids,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            requester_scope=scope_key,
        )
        return {"ok": job.status == "completed", "job": job.to_dict()}

    async def tool_list_characters(self) -> dict[str, Any]:
        """List saved character profiles and appearance cues for image generation."""
        chars = self.generation.list_characters()
        return {
            "count": len(chars),
            "items": [
                {
                    "key": c.key,
                    "name": c.name,
                    "appearance": c.appearance[:200],
                    "style": c.style[:120],
                    "reference_count": len(c.references),
                }
                for c in chars
            ],
        }

    async def tool_list_templates(self, *, category: str = "") -> dict[str, Any]:
        """List available image generation prompt templates."""
        tpls = self.generation.templates.list_templates(category=category) if self.generation.templates else []
        return {
            "count": len(tpls),
            "items": [
                {
                    "template_id": t["template_id"],
                    "name": t["name"],
                    "category": t["category"],
                    "aspect_ratio": t["aspect_ratio"],
                    "resolution": t["resolution"],
                }
                for t in tpls
            ],
        }

    def tool_definitions(self) -> list[dict[str, Any]]:
        """Return compact JSON-schema metadata for AstrBot LLM tool registration."""
        return [
            {
                "name": "visual_search_stickers",
                "description": "按情绪、图上文字、标签或角色检索表情包图库。",
                "handler": self.tool_search_stickers,
            },
            {
                "name": "visual_send_sticker",
                "description": "按 visual_search_stickers 返回的 sticker_id 发送表情包。",
                "handler": self.tool_send_sticker,
            },
            {
                "name": "visual_generate_image",
                "description": "根据提示词和可选角色参考形象或提示词模板生成图片。",
                "handler": self.tool_generate_image,
            },
            {
                "name": "visual_edit_image",
                "description": "根据自然语言指令编辑图库参考图片。",
                "handler": self.tool_edit_image,
            },
            {
                "name": "visual_list_characters",
                "description": "查询已保存的角色档案与参考形象列表。",
                "handler": self.tool_list_characters,
            },
            {
                "name": "visual_list_templates",
                "description": "查询可用的图像生成提示词模板列表。",
                "handler": self.tool_list_templates,
            },
        ]
