"""Chat command handlers and command/tool catalog for visual_media v2."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from .generation_service import GenerationService
from .sticker_library import StickerLibraryService
from .sticker_splitter import StickerSplitter

_GRID_RE = re.compile(r"^(\d{1,2})\s*[xX×*]\s*(\d{1,2})$")

VISUAL_COMMANDS_MANIFEST: tuple[dict[str, str], ...] = (
    {"command": "/视觉帮助", "usage": "/视觉帮助", "description": "查看群间视觉指令与工具帮助"},
    {"command": "/找表情", "usage": "/找表情 <关键词>", "description": "混合检索表情包图库并返回最佳匹配"},
    {"command": "/生图", "usage": "/生图 [模板:id] <画面描述>", "description": "调用当前多模态生图后端生成图片"},
    {"command": "/改图", "usage": "/改图 <修改指令>", "description": "基于本会话上一张生成图或参考图进行编辑"},
    {"command": "/角色生图", "usage": "/角色生图 <角色标识> <画面描述>", "description": "带角色参考形象生成一致性图片"},
    {"command": "/视觉角色", "usage": "/视觉角色", "description": "查看已保存的角色参考档案列表"},
    {"command": "/切图", "usage": "/切图 [行列如 2x2]", "description": "对消息附带的表情合图执行智能切分"},
)


def _scope_and_user(event: Any) -> tuple[str, str]:
    scope = str(getattr(event, "unified_msg_origin", "") or "").strip()
    user = ""
    getter = getattr(event, "get_sender_id", None)
    if callable(getter):
        try:
            user = str(getter() or "").strip()
        except Exception:
            user = ""
    return scope, user


class VisualCommandService:
    """Implements Chinese chat commands for AstrBot Star methods in main.py."""

    def __init__(
        self,
        library: StickerLibraryService,
        splitter: StickerSplitter,
        generation: GenerationService,
    ) -> None:
        self.library = library
        self.splitter = splitter
        self.generation = generation

    def help_text(self) -> str:
        lines = ["【群间视觉 · Visual Media v2 指令帮助】"]
        for item in VISUAL_COMMANDS_MANIFEST:
            lines.append(f"• {item['usage']} — {item['description']}")
        return "\n".join(lines)

    async def cmd_search_sticker(self, event: Any, query: str) -> dict[str, Any]:
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "text": "用法：/找表情 <关键词或情绪>"}
        scope, _ = _scope_and_user(event)
        hits = await self.library.search_stickers(q, scope_key=scope, limit=3)
        if not hits:
            return {"ok": False, "text": f"未找到与「{q}」匹配的表情包。"}
        best = hits[0].sticker
        self.library.record_sent(best.sticker_id, scope_key=scope)
        label = best.overlay_text or best.description or best.category
        return {
            "ok": True,
            "text": f"匹配表情：{label}（{best.sticker_id}）",
            "image_path": best.file_path,
            "sticker_id": best.sticker_id,
        }

    async def cmd_list_characters(self) -> dict[str, Any]:
        chars = self.generation.list_characters()
        if not chars:
            return {"ok": True, "text": "当前尚未配置角色参考档案，可在后台「视觉工坊 → 角色参考」添加。"}
        lines = [f"已配置 {len(chars)} 个角色参考档案："]
        for c in chars[:20]:
            lines.append(f"• {c.key}（{c.name}）— 参考图 {len(c.references)} 张")
        return {"ok": True, "text": "\n".join(lines), "count": len(chars)}

    async def cmd_generate(self, event: Any, prompt: str) -> dict[str, Any]:
        text = str(prompt or "").strip()
        if not text:
            return {"ok": False, "text": "用法：/生图 [模板:<id>] <画面描述>"}
        template_id = ""
        if text.startswith(("模板:", "模板：", "template:")):
            parts = text.split(None, 1)
            template_id = parts[0].split(":", 1)[-1].split("：", 1)[-1].strip()
            text = parts[1].strip() if len(parts) > 1 else ""
        scope, user = _scope_and_user(event)
        try:
            job = await self.generation.submit_job(
                prompt=text,
                mode="generate",
                template_id=template_id,
                requester_scope=scope,
                requester_user=user,
            )
        except (PermissionError, KeyError, ValueError) as exc:
            return {"ok": False, "text": f"生图被拒绝或参数无效：{exc}"}
        if job.status != "completed" or not job.output_paths:
            return {"ok": False, "text": f"生图失败：{job.error or '未知错误'}"}
        return {
            "ok": True,
            "text": f"生图完成（{job.job_id}）",
            "image_path": job.output_paths[0],
            "job_id": job.job_id,
        }

    async def cmd_character_generate(self, event: Any, character: str, prompt: str) -> dict[str, Any]:
        key = str(character or "").strip()
        desc = str(prompt or "").strip()
        if not key or not desc:
            listing = await self.cmd_list_characters()
            return {"ok": False, "text": f"用法：/角色生图 <角色标识> <画面描述>\n{listing['text']}"}
        scope, user = _scope_and_user(event)
        try:
            job = await self.generation.submit_job(
                prompt=desc,
                mode="generate",
                character_key=key,
                requester_scope=scope,
                requester_user=user,
            )
        except (PermissionError, KeyError, ValueError) as exc:
            return {"ok": False, "text": f"角色生图失败：{exc}"}
        if job.status != "completed" or not job.output_paths:
            return {"ok": False, "text": f"角色生图失败：{job.error or '未知错误'}"}
        return {
            "ok": True,
            "text": f"角色「{key}」生图完成（{job.job_id}）",
            "image_path": job.output_paths[0],
            "job_id": job.job_id,
        }

    async def cmd_edit(self, event: Any, prompt: str) -> dict[str, Any]:
        desc = str(prompt or "").strip()
        if not desc:
            return {"ok": False, "text": "用法：/改图 <修改指令>（自动引用本会话最近一张生成图）"}
        scope, user = _scope_and_user(event)
        recent = self.generation.store.list_jobs(status="completed", limit=20)
        ref_paths: list[str] = []
        for item in recent["items"]:
            if (not scope or item.get("requester_scope") == scope) and item.get("output_paths"):
                ref_paths = [str(item["output_paths"][0])]
                break
        if not ref_paths:
            return {"ok": False, "text": "当前会话暂无可修改的历史生成图，请先使用 /生图。"}
        try:
            job = await self.generation.submit_job(
                prompt=desc,
                mode="edit",
                reference_paths=ref_paths,
                requester_scope=scope,
                requester_user=user,
            )
        except (PermissionError, KeyError, ValueError) as exc:
            return {"ok": False, "text": f"改图失败：{exc}"}
        if job.status != "completed" or not job.output_paths:
            return {"ok": False, "text": f"改图失败：{job.error or '未知错误'}"}
        return {
            "ok": True,
            "text": f"改图完成（{job.job_id}）",
            "image_path": job.output_paths[0],
            "job_id": job.job_id,
        }

    async def cmd_split(self, event: Any, grid: str = "", image_bytes: bytes | None = None) -> dict[str, Any]:
        if not image_bytes:
            return {"ok": False, "text": "请在消息中附带待切分的表情合图，或前往后台「视觉工坊 → 智能切图」上传。"}
        rows = cols = None
        if grid and (m := _GRID_RE.match(grid.strip())):
            rows, cols = max(1, min(12, int(m.group(1)))), max(1, min(12, int(m.group(2))))
        pieces = await asyncio.to_thread(
            self.splitter.split,
            image_bytes=image_bytes,
            mode="grid" if (rows and cols) else "auto",
            rows=rows,
            cols=cols,
            transparent=True,
        )
        saved_ids: list[str] = []
        for piece in pieces:
            entry, _ = await self.library.collect_sticker(image_bytes=piece.image_bytes, allow_visual_dup=True)
            saved_ids.append(entry.sticker_id)
        return {"ok": True, "text": f"切图完成，已入库 {len(saved_ids)} 张表情。", "count": len(saved_ids)}
