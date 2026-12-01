"""AstrBot host integration helpers (persona, provider, message extraction, attachments)."""

from __future__ import annotations

import inspect
import logging
from typing import Any

from ..sdk import ReplyContext
from .jev_adapter import bind_host_jev_evaluator, resolve_decision_provider

logger = logging.getLogger("chat_dynamics.host")

__all__ = [
    "bind_host_jev_evaluator",
    "bind_host_llm_gateway",
    "build_reply_inputs",
    "collect_host_providers",
    "extract_event_fields",
    "resolve_chat_provider_id",
    "resolve_decision_provider",
    "resolve_embedding_provider",
    "resolve_persona",
    "send_segment_with_attachments",
]


async def _maybe_await(val: Any) -> Any:
    return await val if inspect.isawaitable(val) else val


async def resolve_chat_provider_id(context: Any, umo: str, configured_provider_id: str = "") -> str:
    """Resolve explicit provider ID or fall back to AstrBot's active UMO provider."""
    if configured_provider_id and configured_provider_id.strip():
        return configured_provider_id.strip()
    getter = getattr(context, "get_current_chat_provider_id", None)
    if callable(getter):
        try:
            pid = await _maybe_await(getter(umo))
            if pid:
                return str(pid).strip()
        except Exception as exc:
            logger.debug("get_current_chat_provider_id(%s) failed: %s", umo, exc)
    get_using = getattr(context, "get_using_provider", None)
    if callable(get_using):
        try:
            prov = await _maybe_await(get_using(umo))
            meta_fn = getattr(prov, "meta", None)
            if callable(meta_fn):
                meta = meta_fn()
                if getattr(meta, "id", ""):
                    return str(meta.id)
        except Exception:
            pass
    return ""


def resolve_embedding_provider(context: Any, provider_id: str = "") -> Any:
    """Resolve an explicit embedding provider ID or fall back to AstrBot's default embedding provider."""
    pid = (provider_id or "").strip()
    if pid:
        getter = getattr(context, "get_provider_by_id", None)
        if callable(getter):
            prov = getter(pid)
            if prov is not None:
                return prov
    get_all = getattr(context, "get_all_embedding_providers", None)
    if callable(get_all):
        try:
            provs = list(get_all() or ())
            if provs:
                return provs[0]
        except Exception:
            pass
    prov_mgr = getattr(context, "provider_manager", None)
    if prov_mgr is not None:
        curr = getattr(prov_mgr, "curr_embedding_prov", None)
        if curr is not None:
            return curr
        provs = getattr(prov_mgr, "embedding_providers", None)
        if isinstance(provs, list) and provs:
            return provs[0]
    return None


async def resolve_persona(context: Any, umo: str) -> tuple[str, str]:
    """Resolve active `(persona_id, persona_system_prompt)` from AstrBot host managers."""
    persona_id = ""
    persona_prompt = ""

    conv_mgr = getattr(context, "conversation_manager", None)
    if conv_mgr is not None and umo:
        try:
            curr_cid_fn = getattr(conv_mgr, "get_curr_conversation_id", None)
            get_conv_fn = getattr(conv_mgr, "get_conversation", None)
            if callable(curr_cid_fn) and callable(get_conv_fn):
                cid = await _maybe_await(curr_cid_fn(umo))
                if cid:
                    conv = await _maybe_await(get_conv_fn(umo, cid))
                    if conv is not None:
                        persona_id = str(getattr(conv, "persona_id", "") or "").strip()
        except Exception as exc:
            logger.debug("Conversation persona lookup failed for %s: %s", umo, exc)

    persona_mgr = getattr(context, "persona_manager", None)
    if persona_mgr is not None:
        try:
            if not persona_id:
                get_default = getattr(persona_mgr, "get_default_persona_v3", None)
                if callable(get_default):
                    default_p = await _maybe_await(get_default(umo=umo))
                    if isinstance(default_p, dict):
                        persona_id = str(default_p.get("name") or default_p.get("persona_id") or "").strip()
                        persona_prompt = str(default_p.get("prompt") or "").strip()
            if persona_id and not persona_prompt:
                get_p = getattr(persona_mgr, "get_persona", None)
                if callable(get_p):
                    p_obj = await _maybe_await(get_p(persona_id))
                    if isinstance(p_obj, dict):
                        persona_prompt = str(p_obj.get("prompt") or p_obj.get("system_prompt") or "").strip()
                    elif p_obj is not None:
                        persona_prompt = str(getattr(p_obj, "system_prompt", "") or getattr(p_obj, "prompt", "") or "").strip()
        except Exception as exc:
            logger.debug("Persona manager lookup failed for %s: %s", umo, exc)

    if not persona_prompt:
        prov_mgr = getattr(context, "provider_manager", None)
        sel = getattr(prov_mgr, "selected_default_persona", None)
        if isinstance(sel, dict):
            persona_id = persona_id or str(sel.get("name") or "").strip()
            persona_prompt = str(sel.get("prompt") or "").strip()

    return persona_id, persona_prompt


def extract_event_fields(event: Any, *, bot_id: str) -> dict[str, Any]:
    """Extract msg_id, reply_to_id, mentions, and image_attachments from an AstrMessageEvent."""
    msg_obj = getattr(event, "message_obj", None)
    msg_id = str(getattr(msg_obj, "message_id", "") or getattr(event, "message_id", "") or "").strip()
    reply_to_id = ""
    mentioned: list[str] = []
    image_attachments: list[dict[str, Any]] = []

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
        elif cname == "at":
            target = getattr(comp, "qq", None) or getattr(comp, "user_id", None) or getattr(comp, "target_id", None)
            if target:
                tid = str(target).strip()
                if tid and tid not in mentioned:
                    mentioned.append(tid)
        elif cname == "image":
            item: dict[str, Any] = {}
            for attr, key in (("file", "file_path"), ("path", "file_path"), ("url", "url"), ("data", "bytes"), ("base64", "base64")):
                val = getattr(comp, attr, None)
                if val and key not in item:
                    item[key] = val
            if item:
                image_attachments.append(item)

    wake_fn = getattr(event, "is_at_or_wake_command", None)
    if callable(wake_fn) and wake_fn() and bot_id and bot_id not in mentioned:
        mentioned.append(bot_id)

    return {
        "msg_id": msg_id,
        "reply_to_id": reply_to_id,
        "mentioned_users": mentioned,
        "image_attachments": image_attachments,
    }


def build_reply_inputs(ctx: ReplyContext, *, persona_prompt: str = "") -> tuple[str, str]:
    """Assemble `(system_prompt, user_prompt)` preserving host persona, blocks, and history."""
    sys_parts: list[str] = []
    if persona_prompt.strip():
        sys_parts.append(persona_prompt.strip())
    sys_parts.extend(b for b in ctx.system_blocks if b and b.strip())
    system_prompt = "\n\n".join(sys_parts)

    lines: list[str] = []
    if ctx.history:
        lines.append("[Recent Conversation]")
        for row in ctx.history[-12:]:
            uid = str(row.get("user_id") or "user")
            txt = str(row.get("text") or "").strip()
            if txt:
                lines.append(f"{uid}: {txt}")
        lines.append("")
    speaker = ctx.sender_name or ctx.sender_id or "user"
    lines.append(f"[Current Turn] {speaker}: {ctx.trigger_text}")
    return system_prompt, "\n".join(lines).strip()


async def send_segment_with_attachments(
    context: Any, umo: str, text: str, attachments: list[dict[str, Any]] | None = None
) -> None:
    """Send text and sticker/image attachments via AstrBot's MessageChain (with clean fallback)."""
    sender = getattr(context, "send_message", None)
    if not callable(sender):
        return
    atts = [a for a in (attachments or ()) if isinstance(a, dict)]
    if not text.strip() and not atts:
        return

    try:
        from astrbot.api.event import MessageChain
        from astrbot.api.message_components import Image

        chain = MessageChain()
        if text.strip():
            chain = chain.message(text)
        for att in atts:
            fp = str(att.get("file_path") or "").strip()
            url = str(att.get("url") or "").strip()
            if fp:
                chain.chain.append(Image.fromFileSystem(fp))
            elif url:
                chain.chain.append(Image.fromURL(url))
        await sender(umo, chain)
        return
    except ImportError:
        pass

    payload: Any = text if not atts else {"text": text, "attachments": atts}
    await sender(umo, payload)


def bind_host_llm_gateway(context: Any, llm: Any, get_config: Any) -> None:
    """Bind AstrBot host chat, rerank, and embedding providers onto SDK `LLMGateway`."""
    async def _chat(prompt: str, *, system: str = "", provider_id: str = "", umo: str = "", **_kw: Any) -> str:
        gen = getattr(context, "llm_generate", None)
        if not callable(gen):
            raise RuntimeError("Host context has no llm_generate().")
        cfg = get_config()
        pid = await resolve_chat_provider_id(context, umo, provider_id or cfg.reply_provider)
        resp = await gen(chat_provider_id=pid, prompt=prompt, system_prompt=system)
        llm.capture_raw_response(resp)
        return str(getattr(resp, "completion_text", resp) or "")

    async def _rerank(query: str, documents: list[str], *, top_n: int | None = None, provider_id: str = "") -> list[dict[str, Any]]:
        getter = getattr(context, "get_provider_by_id", None)
        cfg = get_config()
        pid = provider_id or cfg.rerank_provider
        if not callable(getter) or not pid:
            raise RuntimeError("Rerank provider is not configured.")
        prov = getter(pid)
        rerank_fn = getattr(prov, "rerank", None)
        if not callable(rerank_fn):
            raise RuntimeError(f"Provider '{pid}' does not support rerank().")
        rows = await rerank_fn(query=query, documents=documents, top_n=top_n or len(documents))
        return [
            {"index": int(getattr(r, "index", 0)), "relevance_score": float(getattr(r, "relevance_score", 0.0))}
            for r in (rows or ())
        ]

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


def _extract_provider_entry(prov: Any, pool_type: str) -> dict[str, str] | None:
    if prov is None:
        return None
    cfg = getattr(prov, "provider_config", None)
    if isinstance(cfg, dict) and cfg.get("enable") is False:
        return None
    meta_fn = getattr(prov, "meta", None)
    meta = meta_fn() if callable(meta_fn) else None
    pid = str(
        getattr(meta, "id", "")
        or getattr(prov, "id", "")
        or (cfg.get("id", "") if isinstance(cfg, dict) else "")
        or ""
    ).strip()
    if not pid:
        return None

    model = ""
    for candidate in (
        getattr(prov, "model_name", None),
        getattr(prov, "model", None),
        getattr(meta, "model", None),
    ):
        if isinstance(candidate, str) and candidate.strip():
            model = candidate.strip()
            break
    if not model and callable(getattr(prov, "get_model", None)):
        try:
            gm = prov.get_model()
            if isinstance(gm, str) and gm.strip():
                model = gm.strip()
        except Exception:
            pass
    if not model and isinstance(cfg, dict):
        mc = cfg.get("model_config")
        raw_m = cfg.get("model") or (mc.get("model") if isinstance(mc, dict) else "")
        if isinstance(raw_m, str) and raw_m.strip():
            model = raw_m.strip()

    resolved_model = model or pid
    label = f"{pid} · {resolved_model}" if resolved_model != pid else pid
    return {"id": pid, "model": resolved_model, "type": pool_type, "label": label}


def _collect_pool(context: Any, pool_type: str, ctx_getters: tuple[str, ...], mgr_attrs: tuple[str, ...]) -> list[dict[str, str]]:
    if context is None:
        return []
    raw_items: list[Any] = []
    for getter_name in ctx_getters:
        fn = getattr(context, getter_name, None)
        if callable(fn):
            try:
                raw_items.extend(list(fn() or ()))
            except Exception:
                pass
    prov_mgr = getattr(context, "provider_manager", None)
    if prov_mgr is not None:
        for attr in mgr_attrs:
            val = getattr(prov_mgr, attr, None)
            if isinstance(val, (list, tuple, set)):
                raw_items.extend(val)
            elif val is not None:
                raw_items.append(val)

    by_id: dict[str, dict[str, str]] = {}
    for prov in raw_items:
        entry = _extract_provider_entry(prov, pool_type)
        if entry is None:
            continue
        prev = by_id.get(entry["id"])
        if prev is None or (prev["model"] == prev["id"] and entry["model"] != entry["id"]):
            by_id[entry["id"]] = entry
    return list(by_id.values())


def collect_host_providers(context: Any) -> dict[str, list[dict[str, str]]]:
    """Introspect AstrBot Context & ProviderManager across chat/decision/rerank/embedding/stt pools."""
    pools: dict[str, list[dict[str, str]]] = {
        "chat": _collect_pool(
            context,
            "chat",
            ("get_all_providers",),
            ("provider_insts", "curr_provider_inst"),
        ),
        "decision": _collect_pool(
            context,
            "decision",
            ("get_all_decision_providers",),
            ("decision_provider_insts", "curr_decision_provider_inst"),
        ),
        "rerank": _collect_pool(
            context,
            "rerank",
            ("get_all_rerank_providers",),
            ("rerank_provider_insts", "curr_rerank_prov", "curr_rerank_provider_inst"),
        ),
        "embedding": _collect_pool(
            context,
            "embedding",
            ("get_all_embedding_providers",),
            ("embedding_provider_insts", "embedding_providers", "curr_embedding_prov", "curr_embedding_provider_inst"),
        ),
        "stt": _collect_pool(
            context,
            "stt",
            ("get_all_stt_providers",),
            ("stt_provider_insts", "curr_stt_provider_inst"),
        ),
    }
    seen_all: set[str] = set()
    all_items: list[dict[str, str]] = []
    for key in ("chat", "decision", "rerank", "embedding", "stt"):
        for item in pools[key]:
            if item["id"] not in seen_all:
                seen_all.add(item["id"])
                all_items.append(item)
    pools["all"] = all_items
    return pools
