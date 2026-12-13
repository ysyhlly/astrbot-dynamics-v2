"""Deterministic 2-profile tool router and 3-tier context budget selector (prefix-cache safe)."""

from __future__ import annotations

import re
from typing import Any, Literal

ToolProfile = Literal["lean", "full"]
ContextTier = Literal["minimal", "standard", "full"]

# Lightweight keyword rules ensuring any turn that may invoke an extension tool stays on `full`.
_TOOL_INTENT_RE = re.compile(
    r"(?:"
    # Image generation / editing
    r"画图|生图|画一张|画个|画只|画幅|改图|修图|p图|重画|重绘|图生图|文生图|切图|出图|画出来|画一下|换个背景|换成"
    r"|generate\s+image|edit\s+image|draw\s+(?:a|an|me)"
    # Sticker search / send
    r"|表情包|找表情|发个表情|发张表情|贴纸|斗图|sticker"
    # Game wiki / encyclopedia
    r"|wiki|百科|图鉴|攻略|词条|配装|出装|机制|技能数值|查一下|帮我查|搜一下|查查"
    # Steam monitor
    r"|steam|在玩|玩什么|玩啥|联机|游戏库|游玩时长|共同游戏|史低|打折|喜加一"
    # Memory / chronicle / social graph
    r"|记住|记一下|帮我记|别忘了|查记忆|记忆|群史|史记|关系图|小传|群梗|还记得|之前说过|以前说过|上次说|回忆"
    # World / cabin / snapshot / gift / weather / horizons
    r"|拍照|随手拍|自拍|拍一张|照片|送礼|送你|给你带|礼物|投递|天气|见闻|逛逛|附近|小屋|浇水|书架|手账|日程|安利|推荐看"
    r"|发语音|发条语音|语音|唱首歌|点歌|放首歌|听歌|提醒我|定个闹钟|帮我找|帮我查|帮我看|查下|搜下"
    r")",
    re.IGNORECASE,
)

_IMAGE_INSPECT_INTENT_RE = re.compile(
    r"(?:刚才那张|上面那张|前面那张|上一张|那张图|哪张图|发的那张|看下图|看看图|看图|识图|图里|图片里|画的啥|画的是啥|啥图|什么图|这图|这张图)",
    re.IGNORECASE,
)

def has_image_inspect_intent(trigger_text: str, reply_text: str = "") -> bool:
    combined = f"{trigger_text or ''}\n{reply_text or ''}".strip()
    return bool(combined and _IMAGE_INSPECT_INTENT_RE.search(combined))

_ACK_SHORT_MAX_CHARS = 16
_CASUAL_BANTER_MAX_CHARS = 120


_PERSONAL_RECALL = re.compile(
    r"我是谁|我叫什么|我喜欢|我说过|答应.{0,4}我|我.{0,8}(?:上次|之前|昨天|上回|前几天|上周)"
    r"|(?:上次|之前|昨天|上回|前几天|上周).{0,12}(?:我|你|约好|说的|答应)|还记得我"
)


def has_tool_intent(trigger_text: str, reply_text: str = "") -> bool:
    """Return True when trigger or quoted text signals likely tool usage."""
    combined = f"{trigger_text or ''}\n{reply_text or ''}".strip()
    if not combined:
        return False
    if re.fullmatch(r"(?:哈+|呵+|笑死了?|收到|嗯+|好[的吧啊]?|[!！。 ])+", trigger_text.strip()):
        return False
    return bool(_TOOL_INTENT_RE.search(combined))


def has_unattached_recent_images(ctx_extra: dict[str, Any] | None) -> bool:
    """Return True when `_image_context` exposes unattached image handles (`available_by_msg`)."""
    if not isinstance(ctx_extra, dict):
        return False
    img_ctx = ctx_extra.get("_image_context")
    if not isinstance(img_ctx, dict):
        return False
    avail = img_ctx.get("available_by_msg")
    return isinstance(avail, dict) and any(bool(v) for v in avail.values())


def select_tool_profile(
    *,
    action: str,
    state: str,
    length: str,
    is_private: bool,
    multi_speaker_ambient: bool = False,
    trigger_text: str = "",
    reply_text: str = "",
    has_unattached_images: bool = False,
    has_current_images: bool = False,
    tiered_enabled: bool = True,
) -> ToolProfile:
    """Select deterministic tool profile: `'lean'` (0 tools) or `'full'` (all active sorted tools).

    Strictly limited to 2 stable profiles so local KV/SSM prefix caches retain at most 2 tool schemas.
    """
    act = (action or "").strip().lower()
    st = (state or "").strip().lower()
    ln = (length or "").strip().lower()
    clean = (trigger_text or "").strip()

    # Security invariant (CORE-1): multi-speaker ambient turns NEVER expose full tools;
    # they only use `full` (which host_adapter still restricts to inspect_recent_images) when unattached images exist.
    # Images attached to the triggering message always keep the inspect-capable profile: the host
    # may need `inspect_recent_images` when the active chat model has no vision support.
    wants_img_inspect = has_current_images or (has_unattached_images and has_image_inspect_intent(clean, reply_text))
    if multi_speaker_ambient and not is_private:
        return "full" if wants_img_inspect else "lean"

    if not tiered_enabled:
        return "full"
    # Private chat also uses intent-gated lean/full so casual/sticker banter isn't drowned by 52 tool schemas (~8.5K tokens).
    if is_private and (has_tool_intent(clean, reply_text) or wants_img_inspect or st == "focused" or ln == "detailed" or act == "clarify"):
        return "full"
    if act == "close":
        return "lean"
    if wants_img_inspect:
        return "full"
    if has_tool_intent(clean, reply_text):
        return "full"
    if act == "acknowledge":
        return "lean"
    if st == "focused" or ln == "detailed" or act == "clarify":
        return "full"
    if st in {"casual", "playful"} and len(clean) <= _CASUAL_BANTER_MAX_CHARS:
        return "lean"
    return "full"


def select_context_tier(
    *,
    action: str,
    state: str,
    length: str,
    is_private: bool,
    trigger_text: str = "",
    reply_text: str = "",
    tiered_enabled: bool = True,
) -> ContextTier:
    """Select context injection tier (`minimal` | `standard` | `full`) for `ReplyContext.extra['context_tier']`."""
    if not tiered_enabled:
        return "full"
    if is_private:
        return "full"
    act = (action or "").strip().lower()
    st = (state or "").strip().lower()
    ln = (length or "").strip().lower()
    clean = (trigger_text or "").strip()

    if act == "close":
        return "minimal"
    if st == "focused" or ln == "detailed" or act == "clarify" or has_tool_intent(clean, reply_text):
        return "full"
    if _PERSONAL_RECALL.search(clean) or (act == "acknowledge" and re.search("[?？]", clean)):
        return "standard"
    if (
        act == "acknowledge"
        and len(clean) <= _ACK_SHORT_MAX_CHARS
        and "?" not in clean
        and "？" not in clean
        and not has_tool_intent(clean, reply_text)
    ):
        return "minimal"
    # Relaxed casual banter: force the leanest tier so short group chatter doesn't
    # drag in the full memory/world context (primary hallucination source).
    if st in {"casual", "playful"} and len(clean) <= _CASUAL_BANTER_MAX_CHARS and not has_tool_intent(clean, reply_text):
        return "minimal"
    return "standard"


def predict_prefetch_tier(
    *,
    is_private: bool,
    is_direct: bool,
    trigger_text: str = "",
    reply_text: str = "",
    tiered_enabled: bool = True,
) -> ContextTier:
    """Predict likely `context_tier` before decider runs so speculative prefetch hits cleanly.

    Predict cheap banter without constructing discarded memory and world blocks.
    """
    if not tiered_enabled or is_private:
        return "full"
    return select_context_tier(action="reply", state="casual", length="normal", is_private=False,
                               trigger_text=trigger_text, reply_text=reply_text)


def resolve_history_limit(configured_limit: int, context_tier: str) -> int:
    """Cap reply history message count according to `context_tier`."""
    base = max(1, int(configured_limit))
    tier = (context_tier or "full").strip().lower()
    if tier == "minimal":
        return min(base, 8)
    if tier == "standard":
        return min(base, 16)
    return base
