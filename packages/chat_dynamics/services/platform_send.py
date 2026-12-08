"""Platform-aware segment delivery with real QQ/OneBot `message_id` receipt capture."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .qq_sticker import (
    STICKER_SUMMARY,
    build_qq_sticker_segments,
    is_sticker_attachment,
    parse_aiocqhttp_umo,
    resolve_aiocqhttp_client,
    resolve_sticker_file_value,
)

logger = logging.getLogger("chat_dynamics.platform_send")

__all__ = [
    "deliver_segment_with_receipts",
    "extract_receipt_msg_ids",
    "resolve_aiocqhttp_bot",
    "send_chain_with_receipt",
    "try_send_qq_sticker_with_receipt",
]


def _extend_unique(target: list[str], items: list[str]) -> None:
    seen = set(target)
    for item in items:
        if item and item not in seen:
            seen.add(item)
            target.append(item)


def extract_receipt_msg_ids(receipt: Any) -> list[str]:
    """Extract deduplicated platform `message_id` strings from a OneBot or sender receipt."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if val is None or isinstance(val, bool):
            return
        if isinstance(val, int):
            if val == 0:
                return
            text = str(val)
        elif isinstance(val, str):
            text = val.strip()
            if not text or text == "0":
                return
        else:
            return
        if text not in seen:
            seen.add(text)
            out.append(text)

    def _walk(obj: Any) -> None:
        if obj is None or isinstance(obj, bool):
            return
        if isinstance(obj, (int, str)):
            _add(obj)
            return
        if isinstance(obj, dict):
            if "message_id" in obj:
                _add(obj.get("message_id"))
            if "msg_id" in obj:
                _add(obj.get("msg_id"))
            if isinstance(data := obj.get("data"), (dict, list, tuple)):
                _walk(data)
            if isinstance(parts := obj.get("parts"), (list, tuple)):
                for part in parts:
                    if (
                        isinstance(part, (list, tuple))
                        and len(part) == 2
                        and isinstance(part[0], int)
                        and not isinstance(part[0], bool)
                    ):
                        _walk(part[1])
                    else:
                        _walk(part)
            for key in ("receipts", "results"):
                if isinstance(sub := obj.get(key), (list, tuple)):
                    _walk(sub)
            return
        if isinstance(obj, (list, tuple)):
            for item in obj:
                _walk(item)

    _walk(receipt)
    return out


def _get_platform_meta(platform: Any) -> Any:
    meta_attr = getattr(platform, "meta", None)
    if callable(meta_attr):
        try:
            return meta_attr()
        except Exception:
            return None
    return meta_attr


def resolve_aiocqhttp_bot(context: Any, platform_id: str) -> Any | None:
    """Resolve the matching `aiocqhttp` adapter's `bot` client from AstrBot `context`."""
    if context is None or not platform_id:
        return None
    platform = None
    get_inst = getattr(context, "get_platform_inst", None)
    if callable(get_inst):
        try:
            platform = get_inst(platform_id)
        except Exception:
            platform = None
    if platform is None and (pm := getattr(context, "platform_manager", None)) is not None:
        insts = getattr(pm, "platform_insts", None)
        if not insts and callable(get_insts := getattr(pm, "get_insts", None)):
            try:
                insts = get_insts()
            except Exception:
                insts = ()
        for candidate in insts or ():
            meta = _get_platform_meta(candidate)
            if str(getattr(meta, "id", "") or "").strip() == platform_id:
                platform = candidate
                break
    if platform is None:
        return None
    meta = _get_platform_meta(platform)
    if str(getattr(meta, "name", "") or "").strip().lower() != "aiocqhttp":
        return None
    bot = None
    get_client = getattr(platform, "get_client", None)
    if callable(get_client):
        try:
            bot = get_client()
        except Exception:
            bot = None
    if bot is None:
        bot = getattr(platform, "bot", None)
    return bot


def _import_aiocqhttp_message_event() -> Any | None:
    try:
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

        return AiocqhttpMessageEvent
    except ImportError:
        return None


async def _send_chain_or_fallback(context: Any, umo: str, chain: Any) -> tuple[bool, list[str]]:
    """Dispatch `chain` directly via `AiocqhttpMessageEvent.send_message` when available, else `context.send_message`."""
    parsed = parse_aiocqhttp_umo(umo)
    if parsed is not None:
        platform_id, is_group, target_id = parsed
        bot = resolve_aiocqhttp_bot(context, platform_id)
        event_cls = _import_aiocqhttp_message_event() if bot is not None else None
        send_fn = getattr(event_cls, "send_message", None) if event_cls is not None else None
        if bot is not None and callable(send_fn):
            # Direct OneBot call attempted: NEVER fall back to context.send_message if this raises (avoid double-send).
            receipt = await send_fn(
                bot=bot,
                message_chain=chain,
                event=None,
                is_group=is_group,
                session_id=str(target_id),
            )
            return True, extract_receipt_msg_ids(receipt)
    sender = getattr(context, "send_message", None)
    if not callable(sender):
        return False, []
    receipt = await sender(umo, chain)
    return True, extract_receipt_msg_ids(receipt)


async def send_chain_with_receipt(context: Any, umo: str, chain: Any) -> list[str]:
    """Send an AstrBot `MessageChain` and return any captured platform `message_id` strings."""
    _, ids = await _send_chain_or_fallback(context, umo, chain)
    return ids


async def try_send_qq_sticker_with_receipt(
    context: Any,
    umo: str,
    attachment: dict[str, Any],
    *,
    reply_to_msg_id: str = "",
    summary: str = STICKER_SUMMARY,
) -> tuple[bool, list[str]]:
    """Send a QQ sticker via OneBot v11 (`sub_type=1`) and return `(sent, platform_msg_ids)`."""
    parsed = parse_aiocqhttp_umo(umo)
    if parsed is None:
        return False, []
    platform_id, is_group, target_id = parsed
    bot = resolve_aiocqhttp_client(context, platform_id)
    if bot is None:
        return False, []
    file_val = await resolve_sticker_file_value(
        file_path=str(attachment.get("file_path") or ""),
        url=str(attachment.get("url") or ""),
        base64_data=str(attachment.get("base64") or ""),
    )
    if not file_val:
        return False, []
    segments = build_qq_sticker_segments(file_val, reply_to_msg_id=reply_to_msg_id, summary=summary)
    try:
        if is_group:
            receipt = await bot.call_action("send_group_msg", group_id=target_id, message=segments)
        else:
            receipt = await bot.call_action("send_private_msg", user_id=target_id, message=segments)
        return True, extract_receipt_msg_ids(receipt)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Direct QQ sticker send failed for %s (%s); falling back to normal image.", umo, exc)
        return False, []


async def deliver_segment_with_receipts(
    context: Any,
    umo: str,
    text: str,
    attachments: list[dict[str, Any]] | None = None,
    *,
    reply_to_msg_id: str = "",
) -> list[str]:
    """Send text and sticker/image attachments as separate bubbles, returning captured platform `message_id`s."""
    sender = getattr(context, "send_message", None)
    clean_text = (text or "").strip()
    atts = [a for a in (attachments or ()) if isinstance(a, dict)]
    if not clean_text and not atts:
        return []
    quote_id = str(reply_to_msg_id or "").strip()
    quoted = False
    msg_ids: list[str] = []
    try:
        from astrbot.api.event import MessageChain
        from astrbot.api.message_components import Image

        try:
            from astrbot.api.message_components import Reply
        except ImportError:
            Reply = None  # type: ignore[assignment]
        has_astrbot = True
    except ImportError:
        MessageChain = Image = Reply = None  # type: ignore[assignment]
        has_astrbot = False

    if clean_text:
        if has_astrbot:
            chain = MessageChain()
            if quote_id and Reply is not None:
                chain.chain.append(Reply(id=quote_id))
            chain.message(text)
            sent, ids = await _send_chain_or_fallback(context, umo, chain)
            if sent:
                _extend_unique(msg_ids, ids)
                quoted = True
        elif callable(sender):
            receipt = await sender(umo, text)
            _extend_unique(msg_ids, extract_receipt_msg_ids(receipt))
            quoted = True

    for att in atts:
        att_quote = quote_id if (quote_id and not quoted) else ""
        if is_sticker_attachment(att):
            sent, ids = await try_send_qq_sticker_with_receipt(context, umo, att, reply_to_msg_id=att_quote)
            if sent:
                _extend_unique(msg_ids, ids)
                if att_quote:
                    quoted = True
                continue
        if has_astrbot:
            fp, url = str(att.get("file_path") or "").strip(), str(att.get("url") or "").strip()
            img = Image.fromFileSystem(fp) if fp else (Image.fromURL(url) if url else None)
            if img is not None:
                chain = MessageChain()
                if att_quote and Reply is not None:
                    chain.chain.append(Reply(id=att_quote))
                chain.chain.append(img)
                sent, ids = await _send_chain_or_fallback(context, umo, chain)
                if sent:
                    _extend_unique(msg_ids, ids)
                    if att_quote:
                        quoted = True
        elif callable(sender):
            receipt = await sender(umo, {"text": "", "attachments": [att]})
            _extend_unique(msg_ids, extract_receipt_msg_ids(receipt))
            if att_quote:
                quoted = True

    return msg_ids
