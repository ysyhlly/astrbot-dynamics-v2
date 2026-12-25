"""Short-lived, reply-only tone cues. No mood, history, persistence or scheduling writes."""
from __future__ import annotations

import math
import re
from collections import OrderedDict
from dataclasses import dataclass

from chat_dynamics.sdk import ReplyContext
from chat_dynamics.sdk.growth import group_scope
from chat_dynamics.sdk.member_preferences import get_preferences

_HURT = re.compile(r"你(?:就是|真是|真是个|是个|这个|就是个|真|太)?(?:废物|垃圾|没用|恶心|令人讨厌)(?:了)?|我(?:真的|最)?讨厌你|你怎么这么没用")
_TAUNT = re.compile(r"我(?:偏要|就要|还要|偏偏要)(?:继续|再)?(?:嘲笑你|笑话你|拿你开玩笑|捉弄你|气你)")
_REPAIR = re.compile(
    r"(?:真的?|刚才)?(?:对不起|抱歉|不好意思|我向你道歉)(?:啊|了)?"
    r"(?:[，,。 ]*(?:我)?(?:刚才|刚刚)?(?:说重了|说过头了|不该那样说|不该那么说|玩笑开过了|错了|以后不会了|不闹了))?"
    r"|我(?:刚才|刚刚)(?:说重了|说过头了|不该那样说|不该那么说|玩笑开过了)"
)
_SKIP = re.compile(r"[\r\n@“”「」『』\"<>]|转述|他说|她说|有人说|帮|请问|求助|求救|救命|教我|如何|怎么办|别|不要|闭嘴|停下|到此为止|够了|^[/!！]")
_TAG = "world_social_aftereffect"
_LIMIT = 256
_Key = tuple[str, str, str, str]


@dataclass(frozen=True, slots=True)
class _Trace:
    at: float
    until: float
    message: str
    phase: str

    def cue(self, now: float) -> str:
        if self.phase == "pending":
            return ""
        if self.phase == "repair":
            return "对方已道歉或收回重话，可以放松些，顺着当下的话题聊，无需表态原谅或亲近。"
        if now - self.at >= (self.until - self.at) / 2:
            return "刚才的不快已经淡了，照常接话就好，不翻旧账。"
        if self.phase == "repeated":
            return "刚才接连有针对你的重话或挑衅。可以简短说明自己的界限，不反击、不评价对方。"
        return "刚才有针对你的重话，语气可以稍微收一点，无需勉强玩笑或追究。"


def _direct(ctx: ReplyContext) -> bool:
    extra = ctx.extra
    route = extra.get("routing") or {}
    decision = extra.get("decision") or {}
    if not isinstance(route, dict) or not isinstance(decision, dict):
        return False
    if decision.get("should_reply") is not True or decision.get("action") != "reply":
        return False
    if any(extra.get(k) for k in (
        "multi_speaker_ambient", "allow_ambient_skip", "speculative_prefetch", "is_bot", "shadow_mode",
        "suppress_optional_media", "comfort_kind", "image_attachments", "reply_image_attachments", "trigger_is_sticker",
    )):
        return False
    targets = route.get("addressee_ids")
    if not route.get("bot_is_addressee") or not isinstance(targets, (list, tuple)) or len(targets) != 1:
        return False
    bot = targets[0]
    if not bot or bot == ctx.sender_id or extra.get("bot_id", bot) != bot:
        return False
    mentions = extra.get("mentioned_ids") or []
    if mentions and (mentions not in ([bot], (bot,)) or not route.get("explicit_mention")):
        return False
    authors = [extra[k] for k in ("reply_sender_id", "reply_to_sender_id") if extra.get(k)]
    if route.get("explicit_reply_to_bot") or authors or extra.get("reply_to_id") or extra.get("reply_text") or extra.get("reply_to_text"):
        if not route.get("explicit_reply_to_bot") or not authors or any(uid != bot for uid in authors):
            return False
    return bool((mentions and route.get("explicit_mention")) or (authors and route.get("explicit_reply_to_bot")))


class SocialAftereffects:
    """Run synchronously on the final group context, after Core has selected a recipient."""

    def __init__(self) -> None:
        self._items: OrderedDict[_Key, _Trace] = OrderedDict()

    def clear(self) -> None:
        self._items.clear()

    def prune(self, now: float) -> None:
        for key, trace in list(self._items.items()):
            if trace.until <= now:
                del self._items[key]

    def apply(self, ctx: ReplyContext, persona: str, *, now: float) -> None:
        extra = ctx.extra
        key = (ctx.umo, ctx.group_id, persona, ctx.sender_id)
        if (extra.get("is_private") or not all(key) or not group_scope(ctx.umo, ctx.group_id)
                or not math.isfinite(now) or not ctx.sender_id.strip() or persona == "[%None]"):
            return
        if not get_preferences(ctx.umo, ctx.sender_id).get("remember"):
            self._items.pop(key, None)
            return
        if extra.get("no_learning") or not _direct(ctx):
            return
        text = ctx.trigger_text.strip()
        if not text or len(text) > 128 or _SKIP.search(text):
            return
        decision = extra["decision"]
        mid = str(decision.get("target_msg_id") or "")
        stamp = decision.get("timestamp", now)
        if not isinstance(stamp, (float, int)) or not 0 < stamp <= now:
            return
        trace = self._items.get(key)
        if trace and stamp < trace.at:
            return
        if trace and trace.until <= now:
            self._items.pop(key)
            trace = None
        # A normal follow-up never refreshes the lifetime. Re-finalizing a turn
        # cannot turn one taunt into a pattern or extend an existing repair.
        if mid and len(mid) <= 256 and (not trace or mid != trace.message):
            body = text.rstrip("。.!！… ")
            new = None
            if _REPAIR.fullmatch(body) and trace and trace.phase != "repair":
                new = _Trace(stamp, min(stamp + 120, trace.until), mid, "repair")
            elif _HURT.fullmatch(body) or _TAUNT.fullmatch(body):
                repeated = trace and trace.phase != "repair" and stamp - trace.at < 180
                phase = "repeated" if repeated else "hurt" if _HURT.fullmatch(body) else "pending"
                new = _Trace(stamp, stamp + {"pending": 180, "hurt": 360, "repeated": 600}[phase], mid, phase)
            if new and new.until > now:
                self._items[key] = trace = new
                self._items.move_to_end(key)
                if len(self._items) > _LIMIT:
                    self._items.popitem(last=False)
        if trace and (cue := trace.cue(now)) and not any(b.startswith(f"[{_TAG}]\n") for b in ctx.system_blocks):
            ctx.add_block(_TAG, cue + "只影响与当前发言人的语气，求助和叫停优先，不主动提起前情。")
