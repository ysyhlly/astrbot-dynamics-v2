"""AstrBot host integration helpers (persona, provider, message extraction, attachments)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import time
from typing import Any

from ..sdk import ReplyContext
from .command_guard import get_consumed_wake_prefix, is_symbolic_prefix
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

logger = logging.getLogger("chat_dynamics.host")

__all__ = [
    "bind_host_jev_evaluator", "bind_host_llm_gateway", "build_reply_inputs", "collect_host_providers",
    "extract_event_fields", "extract_image_urls", "generate_host_reply", "resolve_chat_provider_id",
    "resolve_decision_provider", "resolve_embedding_provider", "resolve_persona",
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


def build_reply_inputs(ctx: ReplyContext, *, persona_prompt: str = "") -> tuple[str, str]:
    """Assemble `(system_prompt, user_prompt)` honoring static prefix & explicit placement hints."""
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
    system_prompt = "\n\n".join(sys_parts)

    img_ctx = ctx.extra.get("_image_context") if isinstance(ctx.extra.get("_image_context"), dict) else {}
    att_by_msg = img_ctx.get("attached_by_msg") if isinstance(img_ctx.get("attached_by_msg"), dict) else {}
    avail_by_msg = img_ctx.get("available_by_msg") if isinstance(img_ctx.get("available_by_msg"), dict) else {}

    lines: list[str] = ["\n\n".join(dyn_parts), ""] if dyn_parts else []
    if ctx.history:
        lines.append("[Recent Conversation]")
        for row in ctx.history[-12:]:
            name = str(row.get("sender_name") or row.get("user_id") or "user").strip()
            if row.get("is_bot"):
                name = f"{name}(bot)"
            rid = str(row.get("id") or "").strip()
            txt = apply_image_tags(
                str(row.get("text") or "").strip(), anchors=att_by_msg.get(rid), handles=avail_by_msg.get(rid)
            )
            if txt:
                lines.append(f"{name}: {txt}")
        lines.append("")
    speaker = ctx.sender_name or ctx.sender_id or "user"
    q_anchors = img_ctx.get("quoted_anchors") if isinstance(img_ctx.get("quoted_anchors"), list) else []
    q_text = apply_image_tags(str(ctx.extra.get("reply_text") or "").strip()[:300], anchors=q_anchors)
    if q_text:
        q_who = str(ctx.extra.get("reply_sender_name") or ctx.extra.get("reply_sender_id") or "someone").strip()
        lines.append(f"[Quoted {q_who}] {q_text}")
    trig = apply_image_tags(
        (ctx.trigger_text or "").strip(),
        anchors=img_ctx.get("current_anchors") if isinstance(img_ctx.get("current_anchors"), list) else [],
    )
    first_line = trig.splitlines()[0] if trig else ""
    if trig.startswith("[") and "]: " in first_line:
        lines.append(f"[Current Turn]\n{trig}")
    else:
        lines.append(f"[Current Turn] {speaker}: {trig}")
    if img_note := format_image_context_note(img_ctx):
        lines.append(img_note)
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


def _resolve_tool_set(context: Any, *, allow_names: set[str] | None = None) -> Any:
    """Resolve an active-only AstrBot `ToolSet` (optionally filtered by `allow_names`) from `FunctionToolManager`."""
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
        active = [
            t for t in raw_tools
            if bool(getattr(t, "active", True)) and (allow_names is None or str(getattr(t, "name", "")) in allow_names)
        ]
        if not active:
            return None
        if len(active) < len(raw_tools) or allow_names is not None:
            try:
                return type(llm_tools)(active)
            except TypeError:
                return type(llm_tools)(tools=active)
    elif allow_names is not None:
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


async def _load_host_history(context: Any, umo: str, limit: int = 8) -> list[dict[str, Any]]:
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
    context: Any, llm: Any, ctx: ReplyContext, *, configured_provider_id: str = "", timeout: float = 60.0
) -> str:
    """Generate reply using AstrBot `tool_loop_agent` (preserving tools & multimodal) with clean `llm_generate` fallback."""
    _, persona_prompt = await resolve_persona(context, ctx.umo)
    if not ctx.history:
        ctx.history = await _load_host_history(context, ctx.umo)
    system_prompt, user_prompt = build_reply_inputs(ctx, persona_prompt=persona_prompt)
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
    image_urls = extract_image_urls(ctx.extra.get("image_attachments"))

    agent_fn = getattr(context, "tool_loop_agent", None)
    event_obj = ctx.extra.get("event")
    is_multi_ambient = bool(ctx.extra.get("multi_speaker_ambient"))
    resolved_tools = _resolve_tool_set(context, allow_names={INSPECT_IMAGES_TOOL_NAME} if is_multi_ambient else None)
    allow_agent_tools = (not is_multi_ambient) or (resolved_tools is not None)
    if callable(agent_fn) and allow_agent_tools:
        t0 = time.perf_counter()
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
                kwargs = {k: v for k, v in candidates.items() if v is not None and (has_varkw or k in params)}
                t0 = time.perf_counter()
                try:
                    resp = await asyncio.wait_for(agent_fn(**kwargs), timeout=max(1.0, float(timeout)))
                    _check_err_response(resp)
                except Exception as first_exc:
                    if image_urls and "image_urls" in kwargs and _is_image_bad_request(first_exc):
                        logger.warning("tool_loop_agent rejected image payload (%s); retrying text-only.", first_exc)
                        kwargs.pop("image_urls", None)
                        resp = await asyncio.wait_for(agent_fn(**kwargs), timeout=max(1.0, float(timeout)))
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
            logger.warning("Host tool_loop_agent failed (%s); falling back to llm_generate.", exc)

    extra_kw: dict[str, Any] = {"image_urls": image_urls} if image_urls else {}
    try:
        return await llm.chat(user_prompt, system=system_prompt, provider_id=pid, umo=ctx.umo, timeout=max(1.0, float(timeout)), **extra_kw)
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


def bind_host_llm_gateway(context: Any, llm: Any, get_config: Any) -> None:
    """Bind AstrBot host chat, rerank, and embedding providers onto SDK `LLMGateway`."""
    async def _chat(
        prompt: str, *, system: str = "", provider_id: str = "", umo: str = "", image_urls: list[str] | None = None, **_kw: Any
    ) -> str:
        gen = getattr(context, "llm_generate", None)
        if not callable(gen):
            raise RuntimeError("Host context has no llm_generate().")
        pid = await resolve_chat_provider_id(context, umo, provider_id or get_config().reply_provider)
        if pid and callable(cap_pid := getattr(llm, "capture_provider_id", None)):
            cap_pid(pid)
        gen_kwargs: dict[str, Any] = {"chat_provider_id": pid, "prompt": prompt, "system_prompt": system}
        if image_urls:
            with contextlib.suppress(TypeError, ValueError):
                sig = inspect.signature(gen)
                if "image_urls" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                    gen_kwargs["image_urls"] = image_urls
        resp = await gen(**gen_kwargs)
        _check_err_response(resp)
        llm.capture_raw_response(resp)
        return _extract_reply_text(resp)

    async def _rerank(query: str, documents: list[str], *, top_n: int | None = None, provider_id: str = "") -> list[dict[str, Any]]:
        getter = getattr(context, "get_provider_by_id", None)
        cfg = get_config()
        pid = provider_id or cfg.rerank_provider
        if not callable(getter) or not pid:
            raise RuntimeError("Rerank provider is not configured.")
        if callable(cap_pid := getattr(llm, "capture_provider_id", None)):
            cap_pid(pid)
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
