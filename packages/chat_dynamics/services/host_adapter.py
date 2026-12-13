"""AstrBot host integration helpers (persona, provider, message extraction, attachments)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import time
from typing import Any

from ..defaults import (
    DEFAULT_HOST_HISTORY_MESSAGES,
    DEFAULT_PERSONA_CACHE_TTL_SECONDS,
    DEFAULT_QUOTE_MAX_CHARS,
    DEFAULT_REPLY_HISTORY_MESSAGES,
)
from ..sdk import ReplyContext
from . import host_providers as hp
from . import group_interaction as gi
from . import comfort
from .command_guard import get_consumed_wake_prefix, is_symbolic_prefix
from .decider import private_topic_closed
from .host_providers import collect_host_providers, resolve_chat_provider_id, resolve_embedding_provider
from .image_context import (
    INSPECT_IMAGES_TOOL_NAME,
    apply_image_tags,
    extract_chain_images,
    format_image_context_note,
    resolve_attachment_ref,
)
from .jev_adapter import bind_host_jev_evaluator, resolve_decision_provider
from .platform_send import deliver_segment_with_receipts
from .reply_clock import direct_clock_reply, format_clock_context
from .tool_profiles import resolve_history_limit

logger = logging.getLogger("chat_dynamics.host")

__all__ = [
    "bind_host_budget_locality", "bind_host_jev_evaluator", "bind_host_llm_gateway", "build_reply_inputs",
    "collect_host_providers", "extract_event_fields", "extract_image_urls", "generate_host_reply",
    "resolve_chat_provider_id", "resolve_decision_provider", "resolve_embedding_provider", "resolve_persona",
    "send_segment_with_attachments", "suppress_native_llm",
]


async def _maybe_await(val: Any) -> Any:
    return await val if inspect.isawaitable(val) else val


def _extract_persona_prompt(obj: Any) -> str:
    if isinstance(obj, dict):
        return str(obj.get("prompt") or obj.get("system_prompt") or "").strip()
    return str(getattr(obj, "system_prompt", "") or getattr(obj, "prompt", "") or "").strip() if obj is not None else ""


async def resolve_persona(context: Any, umo: str) -> tuple[str, str]:
    """Resolve active `(persona_id, persona_system_prompt)` from AstrBot host managers."""
    persona_id, persona_prompt = "", ""
    if (conv_mgr := getattr(context, "conversation_manager", None)) is not None and umo:
        try:
            curr_cid_fn, get_conv_fn = getattr(conv_mgr, "get_curr_conversation_id", None), getattr(conv_mgr, "get_conversation", None)
            if callable(curr_cid_fn) and callable(get_conv_fn):
                cid = await _maybe_await(curr_cid_fn(umo))
                if cid and (conv := await _maybe_await(get_conv_fn(umo, cid))) is not None:
                    raw_pid = str(getattr(conv, "persona_id", "") or "").strip()
                    if raw_pid and raw_pid != "[%None]":
                        persona_id = raw_pid
        except Exception as exc:
            logger.debug("Conversation persona lookup failed for %s: %s", umo, exc)

    if (persona_mgr := getattr(context, "persona_manager", None)) is not None:
        if persona_id:
            lookup_fn = getattr(persona_mgr, "get_persona", None) or getattr(persona_mgr, "get_persona_v3_by_id", None)
            if callable(lookup_fn):
                try:
                    p_obj = await _maybe_await(lookup_fn(persona_id))
                    persona_id, persona_prompt = ("", "") if p_obj is None else (persona_id, _extract_persona_prompt(p_obj))
                except Exception as exc:
                    logger.debug("Persona '%s' lookup failed (%s); falling back to default.", persona_id, exc)
                    persona_id = ""
            elif isinstance(pv3 := getattr(persona_mgr, "personas_v3", None), list):
                matched = next((p for p in pv3 if isinstance(p, dict) and str(p.get("name") or "") == persona_id), None)
                persona_id, persona_prompt = ("", "") if matched is None else (persona_id, _extract_persona_prompt(matched))
        if not persona_id and callable(get_default := getattr(persona_mgr, "get_default_persona_v3", None)):
            try:
                default_p = await _maybe_await(get_default(umo=umo))
                if isinstance(default_p, dict):
                    persona_id = str(default_p.get("name") or default_p.get("persona_id") or "").strip()
                    persona_prompt = _extract_persona_prompt(default_p)
            except Exception as exc:
                logger.debug("Default persona lookup failed for %s: %s", umo, exc)

    if not persona_prompt:
        if isinstance(sel := getattr(getattr(context, "provider_manager", None), "selected_default_persona", None), dict):
            persona_id = persona_id or str(sel.get("name") or "").strip()
            persona_prompt = _extract_persona_prompt(sel)
    return persona_id, persona_prompt


_REPLY_CHAIN_LABELS = {
    "image": "[图片]", "face": "[表情]", "forward": "[转发消息]", "node": "[转发消息]",
    "record": "[语音]", "video": "[视频]", "file": "[文件]",
}


def _summarize_reply_chain(chain: Any) -> str:
    parts: list[str] = []
    for seg in chain or ():
        cname = type(seg).__name__.lower()
        if cname == "plain":
            if txt := str(getattr(seg, "text", "") or "").strip():
                parts.append(txt)
        elif label := _REPLY_CHAIN_LABELS.get(cname):
            parts.append(label)
    return " ".join(parts).strip()


def extract_event_fields(event: Any, *, bot_id: str, is_private: bool = False) -> dict[str, Any]:
    """Extract msg_id, reply_to_id, mentions, and image_attachments from an AstrMessageEvent."""
    msg_obj = getattr(event, "message_obj", None)
    msg_id = str(getattr(msg_obj, "message_id", "") or getattr(event, "message_id", "") or "").strip()
    reply_to_id = reply_sender_id = reply_sender_name = reply_text = ""
    mentioned: list[str] = []
    image_attachments: list[dict[str, Any]] = []
    reply_image_attachments: list[dict[str, Any]] = []
    has_at_all = False

    components: list[Any] = []
    get_msgs = getattr(event, "get_messages", None)
    if callable(get_msgs):
        try:
            components = list(get_msgs() or ())
        except Exception:
            components = []
    elif msg_obj is not None and hasattr(msg_obj, "message"):
        components = list(getattr(msg_obj, "message", ()) or ())

    for comp in components:
        cname = type(comp).__name__.lower()
        if cname == "reply":
            rid = getattr(comp, "id", None) or getattr(comp, "message_id", None)
            if rid and not reply_to_id:
                reply_to_id = str(rid).strip()
            if not reply_sender_id:
                reply_sender_id = str(getattr(comp, "sender_id", None) or getattr(comp, "qq", None) or "").strip()
            if not reply_sender_name:
                reply_sender_name = str(getattr(comp, "sender_nickname", None) or getattr(comp, "sender_name", None) or "").strip()
            if not reply_text:
                reply_text = str(getattr(comp, "message_str", None) or getattr(comp, "text", None) or "").strip() or _summarize_reply_chain(getattr(comp, "chain", None))
            if not reply_image_attachments:
                reply_image_attachments.extend(extract_chain_images(getattr(comp, "chain", None)))
        elif cname == "atall":
            has_at_all = True
        elif cname == "at":
            target = getattr(comp, "qq", None) or getattr(comp, "user_id", None) or getattr(comp, "target_id", None)
            if target:
                tid = str(target).strip()
                if tid.lower() == "all":
                    has_at_all = True
                elif tid and tid not in mentioned:
                    mentioned.append(tid)
        elif cname == "image":
            image_attachments.extend(extract_chain_images([comp]))

    wake_attr = getattr(event, "is_at_or_wake_command", None)
    is_wake = bool(wake_attr()) if callable(wake_attr) else bool(wake_attr)
    consumed_wake = get_consumed_wake_prefix(event)
    has_reply_to_bot = bool(reply_sender_id and bot_id and reply_sender_id == bot_id)
    if (
        is_wake and not is_symbolic_prefix(consumed_wake) and not is_private
        and not has_at_all and not has_reply_to_bot and bot_id and bot_id not in mentioned
    ):
        mentioned.append(bot_id)

    return {
        "msg_id": msg_id, "reply_to_id": reply_to_id,
        "reply_sender_id": reply_sender_id, "reply_sender_name": reply_sender_name, "reply_text": reply_text,
        "reply_to_sender_id": reply_sender_id, "reply_to_sender_name": reply_sender_name, "reply_to_text": reply_text,
        "mentioned_users": mentioned, "mentioned_ids": list(mentioned), "image_attachments": image_attachments,
        "reply_image_attachments": reply_image_attachments,
    }


def suppress_native_llm(event: Any, *, allow_stop_fallback: bool = False) -> None:
    """Suppress AstrBot's default LLM pipeline (`event.call_llm = True`) without stopping sibling plugins."""
    if callable(suppress_fn := getattr(event, "should_call_llm", None)):
        with contextlib.suppress(Exception):
            suppress_fn(True)
            return
    if hasattr(event, "call_llm"):
        with contextlib.suppress(Exception):
            event.call_llm = True
            return
    if allow_stop_fallback and callable(stop_fn := getattr(event, "stop_event", None)):
        stop_fn()


def extract_image_urls(attachments: Any) -> list[str]:
    """Extract normalized image URLs / local cached file paths from extracted event image attachments."""
    urls: list[str] = []
    for item in attachments or ():
        val = resolve_attachment_ref(item)
        if val and val not in urls:
            urls.append(val)
    return urls


# Only truly turn-invariant blocks enter system_prompt so Qwen4/llama.cpp SSM+KV prefix cache stays reusable.
_STATIC_BLOCK_TAGS = frozenset({"dynamics_style", "world_card"})


def _is_redundant_world_card(persona_prompt: str, card_block: str) -> bool:
    """Skip `[world_card]` when host `persona_prompt` already carries overlapping character definition."""
    p = "".join(persona_prompt.split())
    c = "".join(card_block.removeprefix("[world_card]").split())
    if len(p) < 120 or len(c) < 120:
        return False
    p_shingles = {p[i : i + 4] for i in range(0, min(len(p), 2400) - 3, 2)}
    c_shingles = {c[i : i + 4] for i in range(0, min(len(c), 2400) - 3, 2)}
    if not c_shingles:
        return False
    return (len(p_shingles & c_shingles) / len(c_shingles)) >= 0.25


def build_reply_inputs(
    ctx: ReplyContext,
    *,
    persona_prompt: str = "",
    history_messages: int = DEFAULT_REPLY_HISTORY_MESSAGES,
    quote_max_chars: int = DEFAULT_QUOTE_MAX_CHARS,
) -> tuple[str, str]:
    """Assemble `(system_prompt, user_prompt)` honoring static prefix & explicit placement hints."""
    history_limit = resolve_history_limit(history_messages, str(ctx.extra.get("context_tier") or "full"))
    quote_limit = max(50, int(quote_max_chars))
    sys_parts: list[str] = [persona_prompt.strip()] if persona_prompt.strip() else []
    dyn_parts: list[str] = []
    wc_place = str(ctx.extra.get("world_card_placement") or "").strip().lower()
    wb_place = str(ctx.extra.get("worldbook_placement") or "").strip().lower()
    for raw in ctx.system_blocks:
        if not (block := (raw or "").strip()):
            continue
        end = block.find("]") if block.startswith("[") else -1
        tag = block[1:end].strip() if 1 < end <= 48 and "\n" not in block[:end] else ""
        if tag == "world_card" and persona_prompt.strip() and _is_redundant_world_card(persona_prompt, block):
            continue
        if tag == "world_card":
            to_sys = wc_place not in {"extra", "user"}
        elif tag == "worldbook":
            to_sys = wb_place == "system"
        else:
            to_sys = bool(tag and tag in _STATIC_BLOCK_TAGS)
        (sys_parts if to_sys else dyn_parts).append(block)
    if not ctx.extra.get("is_private") and ctx.extra.get("expression_mode") in {"reaction", "brief"}:
        if ctx.extra["expression_mode"] == "reaction":
            sys_parts.append("本轮例外，像群里秒回一样，只发1～6个字的短反应，不用逗号，不追问。不要猜对方找你有事。不必凑满平时字数。")
        else:
            sys_parts.append("本轮是短接话，可低于平常字数，保留角色口吻。说到意思就停。")
    if ctx.group_id and not ctx.extra.get("is_private"):
        mode = ctx.extra.get("expression_mode")
        if mode in gi.SCENE_RULES or mode == "comfort":
            # The role card ends with sample answers including unsolicited advice.
            # Keep its identity and boundaries, omit only the known demonstration list.
            head, marker, demos = persona_prompt.partition("【群聊语感示范（只学节奏与分寸，不照抄）】")
            if marker and head.strip() and demos.strip().endswith("安安：[SKIP]") and sys_parts:
                sys_parts[0] = head.strip()
            if mode == "comfort":
                sys_parts.append(comfort.instruction(ctx.extra["comfort_kind"]))
            else:
                sys_parts.append(gi.SCENE_RULES[mode])
        elif mode == "reaction" and gi.CALL.fullmatch(ctx.trigger_text.strip()):
            sys_parts.append("被叫到时用一两个字应声，可以带疑问语气，不用接着说。")
    system_prompt = "\n\n".join(sys_parts)

    img_ctx = ctx.extra.get("_image_context") or {}
    text_takes_priority = bool(img_ctx.get("text_takes_priority"))
    if text_takes_priority:
        img_ctx = {}
    att_by_msg = img_ctx.get("attached_by_msg") if isinstance(img_ctx.get("attached_by_msg"), dict) else {}
    avail_by_msg = img_ctx.get("available_by_msg") if isinstance(img_ctx.get("available_by_msg"), dict) else {}

    lines: list[str] = ["\n\n".join(dyn_parts), ""] if dyn_parts else []
    history = ctx.history[-history_limit:]
    if text_takes_priority and not ctx.extra.get("is_private"):
        speaker_msg_ids = {row["id"] for row in history if row.get("user_id") == ctx.sender_id and row.get("id")}
        history = [
            row for row in history
            if row.get("user_id") == ctx.sender_id
            or (row.get("is_bot") and row.get("reply_to_id") in speaker_msg_ids)
        ]
    if ctx.extra.get("is_private"):
        for index in range(len(history) - 1, -1, -1):
            row = history[index]
            if (
                not row.get("is_bot")
                and row.get("user_id") == ctx.sender_id
                and private_topic_closed(str(row.get("text") or ""))
            ):
                history = history[index:]
                break
    if history:
        lines.append("[Recent Conversation]")
        for row in history:
            name = str(row.get("sender_name") or row.get("user_id") or "user").strip()
            if row.get("is_bot"):
                name = f"{name}(bot)"
            rid = str(row.get("id") or "").strip()
            raw_text = str(row.get("text") or "").strip()
            if text_takes_priority:
                raw_text = raw_text.replace("[图片]", "").strip()
            txt = apply_image_tags(raw_text, anchors=att_by_msg.get(rid), handles=avail_by_msg.get(rid))
            if txt:
                lines.append(f"{name}: {txt}")
        lines.append("")
    speaker = ctx.sender_name or ctx.sender_id or "user"
    q_anchors = img_ctx.get("quoted_anchors") if isinstance(img_ctx.get("quoted_anchors"), list) else []
    q_text = apply_image_tags(str(ctx.extra.get("reply_text") or "").strip()[:quote_limit], anchors=q_anchors)
    if q_text:
        q_who = str(ctx.extra.get("reply_sender_name") or ctx.extra.get("reply_sender_id") or "someone").strip()
        lines.append(f"[Quoted {q_who}] {q_text}")
    lines.append(format_clock_context(ctx))
    trigger_text = (ctx.trigger_text or "").strip()
    if text_takes_priority:
        trigger_text = trigger_text.replace("[图片]", "").strip()
    trig = apply_image_tags(
        trigger_text,
        anchors=img_ctx.get("current_anchors") if isinstance(img_ctx.get("current_anchors"), list) else [],
    )
    first_line = trig.splitlines()[0] if trig else ""
    if trig.startswith("[") and "]: " in first_line:
        lines.append(f"[Current Turn]\n{trig}")
    else:
        lines.append(f"[Current Turn] {speaker}: {trig}")
    if img_note := format_image_context_note(img_ctx):
        lines.append(img_note)
    if text_takes_priority and not ctx.extra.get("is_private"):
        lines.append(
            "[Reply Guidance] 接 [Current Turn] 这位群友文字里的意思和语气。"
            "按原文理解括号和标点。对方在调侃时，轻松接一句，省掉复述和辩解。"
        )
    if ctx.extra.get("is_private"):
        turn_guidance = (
            "私聊中把 [Current Turn] 当作对方这一轮发言。历史只作背景，"
            "对方叫停的话题就到此为止。被打趣时自然接梗，省掉反问和辩解。"
        )
        if q_text:
            routing = ctx.extra.get("routing") or {}
            quote_origin = (
                "引用框的原作者是你，其中「我」「吾辈」等第一人称指你自己。"
                if ctx.extra.get("reply_to_bot") or routing.get("explicit_reply_to_bot")
                else "引用框是旧消息，其中第一人称指原发言人。"
            )
            lines.append("[Quote Attribution] " + quote_origin)
        elif history:
            turn_guidance += "历史中标为 (bot) 的是你自己的发言。"
        if img_ctx.get("attached_count"):
            turn_guidance += (
                "对方请你辨认或读图中文字时，准确回答所问，原样引用所问的文字。"
                "随手发表情包属于聊天，接住它的语气、情绪或梗，用一句话回应发图的人。"
                "比如收到表示委屈的表情时可以回「好嘛，算你赢」。"
                "省略主动解说画面和汇报自己的状态。遇到带文字的消息就接对方的文字。"
            )
        system_prompt = "\n\n".join(filter(None, (system_prompt, turn_guidance)))
    return system_prompt, "\n".join(lines).strip()


def _extract_reply_text(resp: Any) -> str:
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp
    structured = False
    for attr in ("completion_text", "text", "content"):
        if hasattr(resp, attr):
            structured = True
            val = getattr(resp, attr, None)
            if isinstance(val, str) and val.strip():
                return val
    llm_resp = getattr(resp, "llm_response", None)
    if llm_resp is not None:
        structured = True
        val = getattr(llm_resp, "completion_text", None)
        if isinstance(val, str) and val.strip():
            return val
    return "" if structured else str(resp or "")


def _resolve_tool_set(context: Any, *, allow_names: set[str] | None = None, omit_image_inspector: bool = False) -> Any:
    """Resolve the active AstrBot tools available to this turn."""
    prov_mgr = getattr(context, "provider_manager", None)
    llm_tools = getattr(prov_mgr, "llm_tools", None)
    if llm_tools is None:
        getter = getattr(context, "get_llm_tool_manager", None)
        llm_tools = getter() if callable(getter) else None
    if llm_tools is None:
        return None
    full_fn = getattr(llm_tools, "get_full_tool_set", None)
    if callable(full_fn):
        llm_tools = full_fn()
    if not callable(getattr(llm_tools, "get_tool", None)):
        return None
    raw_tools = getattr(llm_tools, "tools", None)
    if isinstance(raw_tools, list):
        active = sorted(
            (
                t for t in raw_tools
                if bool(getattr(t, "active", True))
                and (allow_names is None or str(getattr(t, "name", "")) in allow_names)
                and (not omit_image_inspector or getattr(t, "name", "") != INSPECT_IMAGES_TOOL_NAME)
            ),
            key=lambda t: str(getattr(t, "name", "") or ""),
        )
        if not active:
            return None
        if len(active) < len(raw_tools) or allow_names is not None or active != raw_tools:
            try:
                return type(llm_tools)(active)
            except TypeError:
                return type(llm_tools)(tools=active)
    elif allow_names is not None or omit_image_inspector:
        return None
    return llm_tools


def _is_image_bad_request(exc: BaseException) -> bool:
    low = f"{type(exc).__name__}: {exc}".lower()
    return any(k in low for k in ("badrequest", "400", "invalid_request")) and any(
        k in low for k in ("image", "png", "jpeg", "webp", "gif", "multimodal", "vision", "base64", "content[")
    )


def _check_err_response(resp: Any) -> None:
    if getattr(resp, "role", None) == "err":
        detail = str(getattr(resp, "completion_text", "") or "LLM returned error response").strip()
        raise RuntimeError(detail[:300])


async def _load_host_history(context: Any, umo: str, limit: int = DEFAULT_HOST_HISTORY_MESSAGES) -> list[dict[str, Any]]:
    """Best-effort load recent AstrBot conversation history when in-memory DAG is cold (e.g. after restart)."""
    if (conv_mgr := getattr(context, "conversation_manager", None)) is None or not umo:
        return []
    try:
        curr_fn, get_fn = getattr(conv_mgr, "get_curr_conversation_id", None), getattr(conv_mgr, "get_conversation", None)
        if not (callable(curr_fn) and callable(get_fn)) or not (cid := await _maybe_await(curr_fn(umo))):
            return []
        raw_hist = getattr(await _maybe_await(get_fn(umo, cid)), "history", None)
        if isinstance(raw_hist, str):
            raw_hist = json.loads(raw_hist) if raw_hist.strip() else []
        if not isinstance(raw_hist, list):
            return []
        return [
            {"user_id": role, "sender_name": role, "is_bot": role == "assistant", "text": text[:300]}
            for entry in raw_hist[-limit:]
            if isinstance(entry, dict)
            and isinstance(text := entry.get("content"), str)
            and text.strip()
            and (role := str(entry.get("role") or "user"))
        ]
    except Exception:
        return []


async def generate_host_reply(
    context: Any, llm: Any, ctx: ReplyContext, *, configured_provider_id: str = "", timeout: float = 60.0,
    history_messages: int = DEFAULT_REPLY_HISTORY_MESSAGES,
    quote_max_chars: int = DEFAULT_QUOTE_MAX_CHARS,
    host_history_messages: int = DEFAULT_HOST_HISTORY_MESSAGES,
) -> str:
    """Generate reply using AstrBot `tool_loop_agent` (preserving tools & multimodal) with clean `llm_generate` fallback."""
    history_messages = max(1, min(200, int(history_messages)))
    quote_max_chars = max(50, min(4000, int(quote_max_chars)))
    host_history_messages = max(0, min(100, int(host_history_messages)))
    cached_p = str(ctx.extra.get("_cached_persona_prompt") or "")
    cached_at = float(ctx.extra.get("_cached_persona_at") or 0.0)
    if cached_p and (cached_at <= 0.0 or (time.monotonic() - cached_at) <= DEFAULT_PERSONA_CACHE_TTL_SECONDS):
        persona_prompt = cached_p
    else:
        _, persona_prompt = await resolve_persona(context, ctx.umo)
    if not ctx.history:
        ctx.history = await _load_host_history(context, ctx.umo, limit=host_history_messages)
    if clock_reply := direct_clock_reply(ctx):
        return clock_reply
    system_prompt, user_prompt = build_reply_inputs(
        ctx, persona_prompt=persona_prompt,
        history_messages=history_messages, quote_max_chars=quote_max_chars,
    )
    ctx.extra["_prompt_chars"] = len(system_prompt) + len(user_prompt)
    pid = await resolve_chat_provider_id(context, ctx.umo, configured_provider_id)
    prov = None
    if pid and callable(getter := getattr(context, "get_provider_by_id", None)):
        with contextlib.suppress(Exception):
            prov = getter(pid)
    mc = getattr(prov, "model_config", None)
    m_raw = getattr(prov, "model_name", "") or (mc.get("model", "") if isinstance(mc, dict) else getattr(mc, "model", "")) or getattr(prov, "model", "")
    ctx.extra["_rl_rollout"] = {
        "provider_id": pid, "model_name": str(m_raw or "").strip(),
        "persona_prompt": persona_prompt, "system_prompt": system_prompt, "user_prompt": user_prompt,
    }
    image_context = ctx.extra.get("_image_context") or {}
    text_takes_priority = bool(image_context.get("text_takes_priority"))
    image_urls = [] if text_takes_priority else extract_image_urls(ctx.extra.get("image_attachments"))

    agent_fn = getattr(context, "tool_loop_agent", None)
    event_obj = ctx.extra.get("event")
    tool_profile = str(ctx.extra.get("tool_profile") or "").strip().lower()
    is_multi_ambient = bool(ctx.extra.get("multi_speaker_ambient"))
    if tool_profile == "lean":
        resolved_tools = None
        allow_agent_tools = False
        ctx.extra["_tool_profile"] = "lean"
        ctx.extra["_tool_count"] = 0
    else:
        resolved_tools = _resolve_tool_set(
            context, allow_names={INSPECT_IMAGES_TOOL_NAME} if is_multi_ambient else None,
            omit_image_inspector=text_takes_priority,
        )
        allow_agent_tools = (not is_multi_ambient) or (resolved_tools is not None)
        raw_t = getattr(resolved_tools, "tools", None) if resolved_tools is not None else None
        ctx.extra["_tool_profile"] = tool_profile or "full"
        ctx.extra["_tool_count"] = len(raw_t) if isinstance(raw_t, list) else (1 if resolved_tools is not None else 0)
    if callable(agent_fn) and allow_agent_tools:
        t0 = time.perf_counter()
        agent_kwargs: dict[str, Any] = {}
        try:
            params = inspect.signature(agent_fn).parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            event_required = "event" in params and params["event"].default is inspect.Parameter.empty
            if event_obj is not None or not event_required:
                candidates: dict[str, Any] = {
                    "event": event_obj, "chat_provider_id": pid, "prompt": user_prompt, "system_prompt": system_prompt,
                    "image_urls": image_urls or None, "tools": resolved_tools,
                    "tool_call_timeout": max(5, int(min(float(timeout), 120.0))),
                }
                agent_kwargs = {k: v for k, v in candidates.items() if v is not None and (has_varkw or k in params)}
                t0 = time.perf_counter()
                try:
                    resp = await asyncio.wait_for(agent_fn(**agent_kwargs), timeout=max(1.0, float(timeout)))
                    _check_err_response(resp)
                except Exception as first_exc:
                    if image_urls and "image_urls" in agent_kwargs and _is_image_bad_request(first_exc):
                        logger.warning("tool_loop_agent rejected image payload (%s); retrying text-only.", first_exc)
                        agent_kwargs.pop("image_urls", None)
                        resp = await asyncio.wait_for(agent_fn(**agent_kwargs), timeout=max(1.0, float(timeout)))
                        _check_err_response(resp)
                    else:
                        raise
                text = _extract_reply_text(resp)
                llm.record_usage(
                    plugin_id="chat_dynamics", call_type="chat", provider_id=pid, umo=ctx.umo,
                    raw_resp=getattr(resp, "llm_response", resp),
                    prompt_text=f"{system_prompt}\n{user_prompt}", output_text=text,
                    latency_ms=(time.perf_counter() - t0) * 1000.0, ok=True,
                )
                return text
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            llm.record_usage(
                plugin_id="chat_dynamics", call_type="chat", provider_id=pid, umo=ctx.umo,
                prompt_tokens=0, completion_tokens=0, total_tokens=0, estimated=False,
                latency_ms=(time.perf_counter() - t0) * 1000.0, ok=False,
                error=f"TimeoutError (timeout={max(1.0, float(timeout))}s)",
            )
            raise exc
        except Exception as exc:
            has_sent_or_staged = bool(getattr(event_obj, "_has_send_oper", False)) or bool(ctx.extra.get("_staged_attachments"))
            if "did not produce a final llm response" in str(exc).lower() and has_sent_or_staged:
                llm.record_usage(
                    plugin_id="chat_dynamics", call_type="chat", provider_id=pid, umo=ctx.umo,
                    prompt_text=f"{system_prompt}\n{user_prompt}", output_text="",
                    latency_ms=(time.perf_counter() - t0) * 1000.0, ok=True,
                )
                return ""
            llm.record_usage(
                plugin_id="chat_dynamics", call_type="chat", provider_id=pid, umo=ctx.umo,
                prompt_tokens=0, completion_tokens=0, total_tokens=0, estimated=False,
                latency_ms=(time.perf_counter() - t0) * 1000.0, ok=False,
                error=f"tool_loop_agent:{type(exc).__name__}: {str(exc)[:180]}",
            )
            if has_sent_or_staged:
                return ""
            # A failed agent may already have executed a tool. Never replay the tool loop.
            logger.warning("Tool loop failed; retrying without tools: %s", exc)
            fallbacks = hp.read_host_fallback_provider_ids(context, ctx.umo)
            pid = next((f for f in fallbacks if f != pid), pid)

    extra_kw: dict[str, Any] = {"image_urls": image_urls} if image_urls else {}
    try:
        trace: dict[str, str] = {}
        if hasattr(llm, "capture_provider_id"):
            extra_kw["reply_trace"] = trace
            if not image_urls and (profile := gi.sampling_mode(ctx)):
                extra_kw["group_sampling"] = profile
        answer = await llm.chat(user_prompt, system=system_prompt, provider_id=pid, umo=ctx.umo, timeout=max(1.0, float(timeout)), **extra_kw)
        actual = trace.get("provider_id", pid)
        if trace.get("sampling"):
            ctx.extra["_rl_rollout"]["sampling"] = trace["sampling"]
        if actual != ctx.extra["_rl_rollout"]["provider_id"]:
            ctx.extra["_rl_rollout"].update(provider_id=actual, model_name="")
        return gi.guard_short_reply(ctx, answer)
    except Exception as exc:
        if image_urls and _is_image_bad_request(exc):
            logger.warning("Host llm_generate rejected image payload (%s); retrying text-only.", exc)
            return await llm.chat(user_prompt, system=system_prompt, provider_id=pid, umo=ctx.umo, timeout=max(1.0, float(timeout)))
        raise


async def send_segment_with_attachments(
    context: Any, umo: str, text: str, attachments: list[dict[str, Any]] | None = None, *, reply_to_msg_id: str = ""
) -> list[str]:
    """Send text and sticker/image attachments as separate bubbles, returning captured platform message IDs."""
    return await deliver_segment_with_receipts(context, umo, text, attachments, reply_to_msg_id=reply_to_msg_id)


def bind_host_budget_locality(context: Any, budget: Any) -> bool:
    """Bind `host_providers.resolve_provider_locality` onto `budget` when both sides support it."""
    resolver = getattr(hp, "resolve_provider_locality", None)
    binder = getattr(budget, "bind_locality_resolver", None)
    if callable(resolver) and callable(binder):
        binder(lambda pid: resolver(context, pid))
        return True
    return False


def bind_host_llm_gateway(context: Any, llm: Any, get_config: Any, *, budget: Any = None) -> None:
    """Bind AstrBot host chat, rerank, and embedding providers onto SDK `LLMGateway`."""
    if budget is not None:
        bind_host_budget_locality(context, budget)

    def _register_bg(pid: str) -> None:
        if not pid:
            return
        eff_budget = budget if budget is not None else getattr(llm, "_budget", None)
        if eff_budget is not None and callable(reg := getattr(eff_budget, "register_bg_provider", None)):
            reg(pid)

    async def _chat(
        prompt: str, *, system: str = "", provider_id: str = "", umo: str = "", image_urls: list[str] | None = None, **_kw: Any
    ) -> str:
        gen = getattr(context, "llm_generate", None)
        if not callable(gen):
            raise RuntimeError("Host context has no llm_generate().")
        chain = await hp.resolve_chat_provider_chain(context, umo, provider_id or get_config().reply_provider)
        if not chain:
            # Hosts without provider introspection (older AstrBot) resolve nothing. Keep the previous
            # contract: an empty ID delegates to the host's active chat provider instead of failing.
            logger.debug("No chat provider resolved for %s; delegating to host default provider.", umo)
            chain = [""]
        last_exc: BaseException | None = None
        for idx, cand in enumerate(chain):
            if isinstance(trace := _kw.get("reply_trace"), dict):
                trace["provider_id"] = cand
            if idx:
                logger.info("Host chat falling back to provider '%s'.", cand)
            if callable(cap_pid := getattr(llm, "capture_provider_id", None)):
                cap_pid(cand)
            _register_bg(cand)
            gen_kwargs: dict[str, Any] = {"chat_provider_id": cand, "prompt": prompt, "system_prompt": system}
            if image_urls:
                with contextlib.suppress(TypeError, ValueError):
                    sig = inspect.signature(gen)
                    if "image_urls" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                        gen_kwargs["image_urls"] = image_urls
            try:
                if isinstance(trace, dict):
                    trace.pop("sampling", None)
                resp = await gi.generate(context, gen, gen_kwargs, _kw.get("group_sampling"), trace)
                _check_err_response(resp)
                llm.capture_raw_response(resp)
                return _extract_reply_text(resp)
            except Exception as exc:
                last_exc = exc
                if image_urls and "image_urls" in gen_kwargs and _is_image_bad_request(exc):
                    logger.warning("Host llm_generate rejected image payload (%s); retrying text-only.", exc)
                    gen_kwargs.pop("image_urls", None)
                    try:
                        resp = await gen(**gen_kwargs)
                        _check_err_response(resp)
                        llm.capture_raw_response(resp)
                        return _extract_reply_text(resp)
                    except Exception as exc2:
                        last_exc = exc2
                else:
                    logger.warning("Host llm_generate failed on '%s': %s", cand, exc)
        raise last_exc if last_exc is not None else RuntimeError("Host chat failed.")

    async def _rerank(query: str, documents: list[str], *, top_n: int | None = None, provider_id: str = "") -> list[dict[str, Any]]:
        getter = getattr(context, "get_provider_by_id", None)
        cfg = get_config()
        pid = provider_id or cfg.rerank_provider
        if not callable(getter) or not pid:
            raise RuntimeError("Rerank provider is not configured.")
        if callable(cap_pid := getattr(llm, "capture_provider_id", None)):
            cap_pid(pid)
        _register_bg(pid)
        prov = getter(pid)
        rerank_fn = getattr(prov, "rerank", None)
        if not callable(rerank_fn):
            raise RuntimeError(f"Provider '{pid}' does not support rerank().")
        rows = await rerank_fn(query=query, documents=documents, top_n=top_n or len(documents))
        return [{"index": int(getattr(r, "index", 0)), "relevance_score": float(getattr(r, "relevance_score", 0.0))} for r in (rows or ())]

    async def _embed(texts: list[str], *, provider_id: str = "") -> list[list[float]]:
        prov = resolve_embedding_provider(context, provider_id)
        if prov is None:
            raise RuntimeError("No embedding provider configured or available on host.")
        fn = getattr(prov, "get_embeddings", None) or getattr(prov, "embed", None)
        if not callable(fn):
            raise RuntimeError("Resolved embedding provider does not support embeddings.")
        return list(await fn(texts))

    llm.bind_chat(_chat)
    llm.bind_rerank(_rerank)
    llm.bind_embed(_embed)
