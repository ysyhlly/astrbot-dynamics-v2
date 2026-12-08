"""QQ (OneBot v11 / aiocqhttp / NapCat) custom sticker delivery helpers (delegates to ``chat_dynamics.sdk``)."""

from __future__ import annotations

from typing import Any

from ..sdk.qq_sticker import (
    STICKER_SUMMARY,
    build_qq_sticker_segments,
    is_sticker_attachment,
    parse_aiocqhttp_umo,
    resolve_aiocqhttp_client,
    resolve_sticker_file_value,
    try_send_qq_sticker,
    try_send_qq_sticker_for_event,
)

__all__ = [
    "STICKER_SUMMARY",
    "build_qq_sticker_segments",
    "deliver_segment_with_attachments",
    "is_sticker_attachment",
    "parse_aiocqhttp_umo",
    "resolve_aiocqhttp_client",
    "resolve_sticker_file_value",
    "try_send_qq_sticker",
    "try_send_qq_sticker_for_event",
]


async def deliver_segment_with_attachments(
    context: Any,
    umo: str,
    text: str,
    attachments: list[dict[str, Any]] | None = None,
    *,
    reply_to_msg_id: str = "",
) -> None:
    """Send text and sticker/image attachments as separate bubbles (QQ stickers via OneBot ``sub_type=1``)."""
    sender = getattr(context, "send_message", None)
    clean_text = (text or "").strip()
    atts = [a for a in (attachments or ()) if isinstance(a, dict)]
    if not clean_text and not atts:
        return
    quote_id = str(reply_to_msg_id or "").strip()
    quoted = False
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

    if clean_text and callable(sender):
        if has_astrbot:
            chain = MessageChain()
            if quote_id and Reply is not None:
                chain.chain.append(Reply(id=quote_id))
            chain.message(text)
            await sender(umo, chain)
        else:
            await sender(umo, text)
        quoted = True

    for att in atts:
        att_quote = quote_id if (quote_id and not quoted) else ""
        if is_sticker_attachment(att) and await try_send_qq_sticker(context, umo, att, reply_to_msg_id=att_quote):
            if att_quote:
                quoted = True
            continue
        if not callable(sender):
            continue
        if has_astrbot:
            fp, url = str(att.get("file_path") or "").strip(), str(att.get("url") or "").strip()
            img = Image.fromFileSystem(fp) if fp else (Image.fromURL(url) if url else None)
            if img is not None:
                chain = MessageChain()
                if att_quote and Reply is not None:
                    chain.chain.append(Reply(id=att_quote))
                    quoted = True
                chain.chain.append(img)
                await sender(umo, chain)
        else:
            await sender(umo, {"text": "", "attachments": [att]})
            if att_quote:
                quoted = True
