"""Chat command handlers and command/tool catalog for visual_media v2."""

from __future__ import annotations

import asyncio
import base64
import re
import uuid
from pathlib import Path
from typing import Any

from chat_dynamics.sdk.qq_sticker import sticker_receipt_ids

from ..defaults import MAX_IMAGE_BYTES, scope_candidates
from .generation_service import GenerationService
from .qq_sticker import try_send_qq_sticker_for_event
from .sticker_library import StickerLibraryService
from .sticker_splitter import StickerSplitter
from .sticker_utils import sniff_image_mime
from .templates_limits import format_deny_reason
from .url_guard import UnsafeImageURLError, fetch_safe_image_bytes

_GRID_RE = re.compile(r"^(\d{1,2})\s*[xX×*]\s*(\d{1,2})$")

VISUAL_COMMANDS_MANIFEST: tuple[dict[str, str], ...] = (
    {"command": "/视觉帮助", "usage": "/视觉帮助", "description": "查看群间视觉指令与工具帮助"},
    {"command": "/找表情", "usage": "/找表情 <关键词>", "description": "混合检索表情包图库并返回最佳匹配"},
    {"command": "/生图", "usage": "/生图 [模板:id] <画面描述>", "description": "调用当前多模态生图后端生成图片"},
    {"command": "/改图", "usage": "/改图 <修改指令>", "description": "基于本会话上一张生成图或参考图进行编辑"},
    {"command": "/角色生图", "usage": "/角色生图 <角色标识> <画面描述>", "description": "带角色参考形象生成一致性图片"},
    {"command": "/视觉角色", "usage": "/视觉角色", "description": "查看已保存的角色参考档案列表"},
    {"command": "/视觉模板", "usage": "/视觉模板", "description": "查看可用的提示词模板列表与模板 ID"},
    {"command": "/切图", "usage": "/切图 [行列如 2x2]", "description": "对消息附带的表情合图执行智能切分"},
)


def scope_from_event(event: Any) -> str:
    return str(getattr(event, "unified_msg_origin", "") or "").strip()


def sender_from_event(event: Any) -> str:
    if callable(getter := getattr(event, "get_sender_id", None)):
        try:
            return str(getter() or "").strip()
        except Exception:
            return ""
    return ""


def _scope_and_user(event: Any) -> tuple[str, str]:
    return scope_from_event(event), sender_from_event(event)


def extract_after_cmd(event: Any, fallback: str = "") -> str:
    if (raw := str(getattr(event, "message_str", "") or "").strip()) and len(parts := raw.split(None, 1)) > 1:
        return parts[1].strip()
    return str(fallback or "").strip()


def _file_uri_to_path_str(raw_val: str) -> str:
    """Convert a `file://` URI to a local filesystem path preserving POSIX leading `/`."""
    val = str(raw_val or "").strip()
    if not val.startswith("file://"):
        return val
    from urllib.parse import unquote, urlsplit

    sp = urlsplit(val)
    path = unquote(sp.path or "")
    if sp.netloc and sp.netloc.lower() != "localhost":
        path = f"//{sp.netloc}{path}"
    # Strip leading `/` only for Windows drive letters like `/C:/foo`
    if len(path) >= 3 and path[0] == "/" and path[1].isalpha() and path[2] == ":":
        path = path[1:]
    return path


def _read_local_image(raw_val: str) -> bytes | None:
    if raw_val.startswith("base64://"):
        try:
            raw = base64.b64decode(raw_val[9:], validate=False)
            return raw if len(raw) <= MAX_IMAGE_BYTES else None
        except Exception:
            return None
    p = Path(_file_uri_to_path_str(raw_val))
    if not p.is_file():
        return None
    try:
        if p.stat().st_size > MAX_IMAGE_BYTES:
            return None
        return p.read_bytes()
    except OSError:
        return None


def _iter_image_segments(chain: Any, *, depth: int = 0) -> list[Any]:
    if depth > 3 or not isinstance(chain, (list, tuple)):
        return []
    found: list[Any] = []
    for seg in chain:
        cname = type(seg).__name__.lower()
        if cname == "image":
            found.append(seg)
        elif cname == "reply":
            for nested_attr in ("chain", "message"):
                nested = getattr(seg, nested_attr, None)
                if isinstance(nested, (list, tuple)):
                    found.extend(_iter_image_segments(nested, depth=depth + 1))
    return found


async def extract_first_image_bytes(event: Any) -> bytes | None:
    msg_obj = getattr(event, "message_obj", None)
    chain = getattr(msg_obj, "message", None) if msg_obj is not None else None
    if not isinstance(chain, (list, tuple)):
        return None
    for seg in _iter_image_segments(chain):
        for attr in ("file", "path", "url"):
            val = str(getattr(seg, attr, "") or "").strip()
            if not val:
                continue
            if local := await asyncio.to_thread(_read_local_image, val):
                return local
            if val.startswith(("http://", "https://")):
                try:
                    fetched = await fetch_safe_image_bytes(val, max_bytes=MAX_IMAGE_BYTES)
                    if fetched:
                        return fetched
                except (UnsafeImageURLError, Exception):
                    continue
    return None


def suppress_llm(event: Any) -> None:
    if callable(fn := getattr(event, "should_call_llm", None)):
        fn(True)
    elif hasattr(event, "call_llm"):
        event.call_llm = True


def stop_event(event: Any) -> None:
    suppress_llm(event)
    if callable(stop := getattr(event, "stop_event", None)):
        stop()


def _ext_from_mime(mime: str) -> str:
    low = (mime or "").lower()
    if "jpeg" in low or "jpg" in low:
        return "jpg"
    if "webp" in low:
        return "webp"
    if "gif" in low:
        return "gif"
    return "png"


def _try_stage_core_attachments(
    handle: Any,
    umo: str,
    paths: list[str],
    *,
    as_sticker: bool = False,
    sticker_id: str = "",
    metadata: dict[str, Any] | None = None,
) -> bool:
    """Stage tool-produced stickers/images into Core's active reply turn when running inside `tool_loop_agent`."""
    has_active = getattr(handle, "has_active_turn", None)
    stage_fn = getattr(handle, "stage_turn_attachment", None)
    if not callable(has_active) or not callable(stage_fn):
        try:
            from chat_dynamics.sdk import is_in_active_turn, stage_turn_attachment

            has_active, stage_fn = is_in_active_turn, stage_turn_attachment
        except ImportError:
            return False
    if not has_active(umo):
        return False
    staged_any = False
    extra = dict(metadata or {})
    for img_path in paths[:4]:
        att: dict[str, Any] = {
            "type": "sticker" if as_sticker else "image",
            "file_path": img_path,
            **extra,
        }
        if as_sticker and sticker_id:
            att["sticker_id"] = sticker_id
        if stage_fn(umo, att):
            staged_any = True
    return staged_any


async def send_tool_images(
    event: Any,
    paths: list[str],
    *,
    image_cls: Any = None,
    chain_cls: Any = None,
    context: Any = None,
    as_sticker: bool = False,
    handle: Any = None,
    sticker_id: str = "",
    metadata: dict[str, Any] | None = None,
    runtime: Any = None,
) -> bool:
    """Stage tool images into Core Pacer during an active turn, else fall back to direct chat delivery."""
    valid = [p for p in paths if p and await asyncio.to_thread(Path(p).is_file)]
    if not valid:
        return False
    umo = scope_from_event(event)
    if _try_stage_core_attachments(
        handle, umo, valid, as_sticker=as_sticker, sticker_id=sticker_id, metadata=metadata,
    ):
        return True
    sent = False
    send_fn = getattr(event, "send", None)
    ctx_send = getattr(context, "send_message", None)
    for img_path in valid[:4]:
        receipts = []
        if as_sticker and await try_send_qq_sticker_for_event(event, img_path, context=context, receipts=receipts):
            _confirm(runtime, event, sticker_id, receipts)
            sent = True
            continue
        payload: Any = None
        if chain_cls is not None and image_cls is not None:
            payload = chain_cls([image_cls.fromFileSystem(img_path)])
        elif callable(getattr(event, "image_result", None)):
            payload = event.image_result(img_path)
        elif callable(getattr(event, "chain_result", None)) and image_cls is not None:
            payload = event.chain_result([image_cls.fromFileSystem(img_path)])
        if payload is None:
            continue
        try:
            if callable(send_fn):
                res = send_fn(payload)
                if asyncio.iscoroutine(res):
                    res = await res
                if as_sticker:
                    _confirm(runtime, event, sticker_id, sticker_receipt_ids(res))
                sent = True
            elif callable(ctx_send) and umo:
                res = ctx_send(umo, payload)
                if asyncio.iscoroutine(res):
                    res = await res
                if as_sticker:
                    _confirm(runtime, event, sticker_id, sticker_receipt_ids(res))
                sent = True
        except Exception:
            continue
    return sent


def sanitize_tool_result(res: dict[str, Any], *, delivered: bool, staged: bool = False) -> dict[str, Any]:
    """Strip local server filesystem paths from LLM tool return dicts and report delivery status."""
    out = {k: v for k, v in res.items() if k != "file_path"}
    out["delivered"] = delivered
    if staged:
        out["delivery_mode"] = "staged_core_pacer"
    if isinstance(out.get("job"), dict):
        job_copy = dict(out["job"])
        outs = job_copy.pop("output_paths", None)
        job_copy.pop("reference_paths", None)
        if isinstance(outs, list):
            job_copy["output_count"] = len(outs)
        out["job"] = job_copy
    return out


def _confirm(runtime, event, sid, receipts):
    umo = scope_from_event(event)
    if runtime and umo and sid and receipts:
        runtime.feedback_store.confirm_once(umo, receipts, lambda: runtime.library.record_sent(sid, scope_key=umo))


async def try_deliver_sticker_result(event: Any, res: dict[str, Any], *, context: Any = None, runtime=None) -> bool:
    """Deliver a sticker-only command result directly as a QQ 动画表情; return False to fall back."""
    if not isinstance(res, dict) or not res.get("ok") or not res.get("as_sticker"):
        return False
    if str(res.get("text") or "").strip():
        return False
    img_path = str(res.get("image_path") or "").strip()
    if not img_path:
        return False
    receipts = []
    sent = await try_send_qq_sticker_for_event(event, img_path, context=context, receipts=receipts)
    if sent:
        _confirm(runtime, event, res.get("sticker_id"), receipts)
    return sent


def reply_result(event: Any, res: dict[str, Any], *, image_cls: Any = None, plain_cls: Any = None) -> Any:
    suppress_llm(event)
    img_path = str(res.get("image_path") or "").strip()
    text = str(res.get("text") or "").strip()
    fallback_text = str(res.get("fallback_text") or text).strip()
    if img_path and Path(img_path).is_file():
        if callable(getattr(event, "chain_result", None)) and image_cls is not None and plain_cls is not None and text:
            return event.chain_result([plain_cls(text), image_cls.fromFileSystem(img_path)])
        if callable(getattr(event, "image_result", None)):
            return event.image_result(img_path)
        if callable(getattr(event, "chain_result", None)) and image_cls is not None:
            return event.chain_result([image_cls.fromFileSystem(img_path)])
    if img_path and not Path(img_path).is_file() and callable(getattr(event, "plain_result", None)):
        return event.plain_result(f"{fallback_text}\n（图片文件已失效，暂无法发送）".strip())
    if callable(getattr(event, "plain_result", None)):
        return event.plain_result(text)
    return res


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
        label = best.overlay_text or best.description or best.category
        return {
            "ok": True,
            "text": "",
            "fallback_text": f"匹配表情：{label}",
            "image_path": best.file_path,
            "sticker_id": best.sticker_id,
            "as_sticker": True,
        }

    async def cmd_list_characters(self) -> dict[str, Any]:
        chars = self.generation.list_characters()
        if not chars:
            return {"ok": True, "text": "当前尚未配置角色参考档案，可在后台「视觉工坊 → 角色参考」添加。"}
        lines = [f"已配置 {len(chars)} 个角色参考档案："]
        for c in chars[:20]:
            lines.append(f"• {c.key}（{c.name}）— 参考图 {len(c.references)} 张")
        return {"ok": True, "text": "\n".join(lines), "count": len(chars)}

    async def cmd_list_templates(self) -> dict[str, Any]:
        tpls = self.generation.templates.list_templates() if getattr(self.generation, "templates", None) else []
        if not tpls:
            return {"ok": True, "text": "当前暂无可用提示词模板，可在后台「视觉工坊 → 模板库」创建。"}
        lines = [f"可用提示词模板（共 {len(tpls)} 个，用法：/生图 模板:<ID> <画面描述>）："]
        for t in tpls[:20]:
            lines.append(f"• {t['template_id']} — {t['name']}（{t['aspect_ratio']} / {t['resolution']}）")
        return {"ok": True, "text": "\n".join(lines), "count": len(tpls)}

    def _check_backend_ready(self) -> str | None:
        backend = getattr(self.generation, "backend", None)
        handle = getattr(self.generation, "handle", None)
        active = handle.slots.get_active("visual.image_backend") if handle is not None else "builtin"
        if active == "builtin" and backend is not None:
            if getattr(backend, "provider", "google") != "mock" and not str(getattr(backend, "api_key", "") or "").strip():
                return "missing_api_key"
        return None

    def _find_recent_editable_path(self, scope: str) -> str:
        store = getattr(self.generation, "store", None)
        if store is None:
            return ""
        recent = store.list_jobs(status="completed", requester_scope=scope, limit=10)
        for item in recent.get("items") or []:
            for raw_p in item.get("output_paths") or []:
                if raw_p and Path(str(raw_p)).is_file():
                    return str(raw_p)
        return ""

    def _check_generation_policy(self, scope: str) -> str | None:
        if scope:
            policy = self.library.get_policy(scope)
            if not policy.allow_generation:
                return format_deny_reason("generation_disabled_by_policy")
        return None

    def _check_quota(self, scope: str, user: str) -> str | None:
        if getattr(self.generation, "limits", None) is not None:
            allowed, deny_reason = self.generation.limits.check_allowed(group_id=scope, user_id=user)
            if not allowed:
                return format_deny_reason(deny_reason)
        return None

    def precheck_generate(self, event: Any, prompt: str) -> str | None:
        text = str(prompt or "").strip()
        if not text:
            return "empty"
        template_id = ""
        if text.startswith(("模板:", "模板：", "template:", "template：")):
            parts = text.split(None, 1)
            template_id = parts[0].split(":", 1)[-1].split("：", 1)[-1].strip()
            text = parts[1].strip() if len(parts) > 1 else ""
        if not text and not template_id:
            return "empty"
        if template_id and self.generation.templates is not None:
            if self.generation.templates.get_template(template_id) is None:
                return f"template_not_found:{template_id}"
        scope, user = _scope_and_user(event)
        return self._check_generation_policy(scope) or self._check_quota(scope, user) or self._check_backend_ready()

    def precheck_character_generate(self, event: Any, character: str, prompt: str) -> str | None:
        key, desc = str(character or "").strip(), str(prompt or "").strip()
        if not key or not desc:
            return "empty"
        scope, user = _scope_and_user(event)
        if denied := (self._check_generation_policy(scope) or self._check_quota(scope, user) or self._check_backend_ready()):
            return denied
        if self.generation.get_character(key) is None:
            return f"character_not_found:{key}"
        return None

    def precheck_edit(self, event: Any, prompt: str, *, has_image: bool = False) -> str | None:
        if not str(prompt or "").strip():
            return "empty"
        scope, user = _scope_and_user(event)
        if denied := (self._check_generation_policy(scope) or self._check_quota(scope, user) or self._check_backend_ready()):
            return denied
        if not has_image and not self._find_recent_editable_path(scope):
            return "no_recent_image"
        return None

    async def cmd_generate(self, event: Any, prompt: str) -> dict[str, Any]:
        text = str(prompt or "").strip()
        if not text:
            return {"ok": False, "text": "用法：/生图 [模板:<id>] <画面描述>"}
        template_id = ""
        if text.startswith(("模板:", "模板：", "template:", "template：")):
            parts = text.split(None, 1)
            template_id = parts[0].split(":", 1)[-1].split("：", 1)[-1].strip()
            text = parts[1].strip() if len(parts) > 1 else ""
        scope, user = _scope_and_user(event)
        if denied := self._check_generation_policy(scope):
            return {"ok": False, "text": denied}
        try:
            job = await self.generation.submit_job(
                prompt=text,
                mode="generate",
                template_id=template_id,
                requester_scope=scope,
                requester_user=user,
            )
        except (PermissionError, KeyError, ValueError) as exc:
            return {"ok": False, "text": f"生图未能执行：{format_deny_reason(str(exc))}"}
        if job.status != "completed" or not job.output_paths:
            return {"ok": False, "text": f"生图失败：{format_deny_reason(job.error) if job.error else '未知错误'}"}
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
        if denied := self._check_generation_policy(scope):
            return {"ok": False, "text": denied}
        try:
            job = await self.generation.submit_job(
                prompt=desc,
                mode="generate",
                character_key=key,
                requester_scope=scope,
                requester_user=user,
            )
        except (PermissionError, KeyError, ValueError) as exc:
            return {"ok": False, "text": f"角色生图未能执行：{format_deny_reason(str(exc))}"}
        if job.status != "completed" or not job.output_paths:
            return {"ok": False, "text": f"角色生图失败：{format_deny_reason(job.error) if job.error else '未知错误'}"}
        return {
            "ok": True,
            "text": f"角色「{key}」生图完成（{job.job_id}）",
            "image_path": job.output_paths[0],
            "job_id": job.job_id,
        }

    async def cmd_edit(self, event: Any, prompt: str, *, image_bytes: bytes | None = None) -> dict[str, Any]:
        desc = str(prompt or "").strip()
        if not desc:
            return {"ok": False, "text": "用法：/改图 <修改指令>（支持附带/引用图片，或自动引用本会话最近一张生成图）"}
        scope, user = _scope_and_user(event)
        if denied := self._check_generation_policy(scope):
            return {"ok": False, "text": denied}
        ref_paths: list[str] = []
        temp_ref = None
        if image_bytes:
            if len(image_bytes) > MAX_IMAGE_BYTES:
                return {"ok": False, "text": f"附带图片体积超过上限（{MAX_IMAGE_BYTES // (1024 * 1024)} MB）。"}
            ext = _ext_from_mime(sniff_image_mime(image_bytes))
            temp_ref = self.generation.output_dir / f".edit_in_{uuid.uuid4().hex[:10]}.{ext}"
            await asyncio.to_thread(temp_ref.write_bytes, bytes(image_bytes))
            ref_paths = [str(temp_ref)]
        else:
            if recent_path := await asyncio.to_thread(self._find_recent_editable_path, scope):
                ref_paths = [recent_path]
        if not ref_paths:
            return {"ok": False, "text": "当前会话暂无可修改的历史生成图，请在消息中附带图片或先使用 /生图。"}
        try:
            job = await self.generation.submit_job(
                prompt=desc,
                mode="edit",
                reference_paths=ref_paths,
                requester_scope=scope,
                requester_user=user,
            )
        except (PermissionError, KeyError, ValueError) as exc:
            return {"ok": False, "text": f"改图未能执行：{format_deny_reason(str(exc))}"}
        finally:
            if temp_ref is not None:
                await asyncio.to_thread(temp_ref.unlink, True)
        if job.status != "completed" or not job.output_paths:
            return {"ok": False, "text": f"改图失败：{format_deny_reason(job.error) if job.error else '未知错误'}"}
        return {
            "ok": True,
            "text": f"改图完成（{job.job_id}）",
            "image_path": job.output_paths[0],
            "job_id": job.job_id,
        }

    async def cmd_split(self, event: Any, grid: str = "", image_bytes: bytes | None = None) -> dict[str, Any]:
        cfg = self.library._cfg()
        if not bool(cfg.get("enable_sticker_split", True)):
            return {"ok": False, "text": "当前已关闭表情包自动切图功能，可在后台「视觉工坊 → 智能切图参数」重新启用。"}
        scope, user = _scope_and_user(event)
        if scope and callable(getattr(self.library, "get_policy", None)):
            policy = self.library.get_policy(scope)
            if not policy.allow_stickers or policy.frequency == "off":
                return {"ok": False, "text": "当前群聊已关闭表情包权限，暂不可使用 /切图。"}
            cands = scope_candidates(scope)
            wl = {str(x).strip() for x in (cfg.get("steal_target_whitelist") or []) if str(x).strip()}
            bl = {str(x).strip() for x in (cfg.get("steal_target_blacklist") or []) if str(x).strip()}
            mode_f = str(cfg.get("steal_target_filter_mode", "whitelist_first"))
            blocked = bool(cands & bl) if mode_f == "blacklist_first" else (bool(wl) and not bool(cands & wl)) or bool(cands & bl)
            if blocked:
                return {"ok": False, "text": "当前群聊未开放表情切图入库权限。"}
        if denied := self._check_quota(scope, user):
            return {"ok": False, "text": f"切图未能执行：{denied}"}
        if not image_bytes:
            return {"ok": False, "text": "请在消息中附带待切分的表情合图，或前往后台「视觉工坊 → 智能切图」上传。"}
        max_grid = max(2, min(12, int(cfg.get("split_max_grid", 6) or 6)))
        rows = cols = None
        if grid and (m := _GRID_RE.match(grid.strip())):
            rows, cols = max(1, min(max_grid, int(m.group(1)))), max(1, min(max_grid, int(m.group(2))))
        try:
            raw_tol = cfg.get("split_bg_tolerance")
            raw_pad = cfg.get("split_padding_px")
            pieces = await asyncio.to_thread(
                self.splitter.split,
                image_bytes=image_bytes,
                mode="grid" if (rows and cols) else str(cfg.get("default_split_mode") or "auto"),
                rows=rows,
                cols=cols,
                transparent=bool(cfg.get("split_transparent_default", True)),
                tolerance=max(0, 24 if raw_tol is None or raw_tol == "" else int(raw_tol)),
                padding=max(0, 4 if raw_pad is None or raw_pad == "" else int(raw_pad)),
                max_grid=max_grid,
                min_area_ratio=float(cfg.get("split_min_area_ratio", 0.004) or 0.004),
            )
        except Exception as exc:
            return {"ok": False, "text": f"切图失败：{format_deny_reason(str(exc))}"}
        raw_audit = cfg.get("audit_required")
        audit_req = True if raw_audit is None else bool(raw_audit)
        target_scope_mode = "pending" if audit_req else "group"
        max_pieces = max_grid * max_grid
        saved_ids: list[str] = []
        for piece in pieces[:max_pieces]:
            entry, _ = await self.library.collect_sticker(
                image_bytes=piece.image_bytes,
                scope_mode=target_scope_mode,
                origin_scope=scope,
                allow_visual_dup=True,
            )
            saved_ids.append(entry.sticker_id)
        if saved_ids and getattr(self.generation, "limits", None) is not None:
            self.generation.limits.record_job(group_id=scope, user_id=user, job_id=f"split_{uuid.uuid4().hex[:10]}")
        hint = "（待管理员在后台审核后启用）" if target_scope_mode == "pending" else "（已归属本群图库）"
        return {"ok": True, "text": f"切图完成，已入库 {len(saved_ids)} 张表情{hint}。", "count": len(saved_ids)}
