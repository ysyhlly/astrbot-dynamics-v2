"""Member-scoped, read-only context for short turns. Return categories, never old message text."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from chat_dynamics.sdk.growth import group_scope

from .growth_sources import _SENSITIVE

log = logging.getLogger(__name__)
_STOP = re.compile(r"不想聊|别再|别提|别说了|别闹|别开玩笑|别拿我|不喜欢这样|不好笑|到此为止|忘了这件事|不要记|别记")
_CORRECT = re.compile(r"我明明|我一直在|你记错|我说的是|我指的是|你搞错|我不是说|你误会|不是这个|没说过|不是这个意思")
_PLEASED = re.compile(r"好耶|哈哈|好开心|太好了|好诶|笑死|高兴|好喜欢|嘿嘿|好得意")
_ASKED = re.compile(r"[?？]|后来呢|结果呢|接下来呢|想知道|讲讲|给吾辈看")
_UPDATE = re.compile(
    r"^(?:后来|结果|刚才那个|终于|接着说|搞定了|搞好了|做完了|写完了|改好了|过了|猜对了|猜错了|给你看|你猜怎么着|有后续了)"
)
_REPAIR = re.compile(r"对不起|抱歉|不好意思|别生气|不闹了|说开了|和好")
_AMBIGUOUS = re.compile(r"(?:^|\n)\[[^\]\n]{1,60}\][：:]|[「『“\"]|\b(?:bot|AI)说", re.I)
# Only shared, harmless topics. A subject can be recalled only if it was in a
# matched, delivered exchange and either recurs or answers a recent question.
_TOPICS = {
    "解谜": r"谜题|解谜|谜底|谜面|谜语|密室|线索",
    "写作": r"稿子|写稿|写作|书名|小说|开头|结局|伏笔|写到|章节|大纲",
    "画画": r"画完|画画|画稿|画了|线稿|上色|画到|草图",
    "通关": r"通关|卡关|打过了|卡在|隐藏关|打完|过关",
    "抽卡": r"抽卡|抽到|卡池|出货|保底|十连|抽歪",
    "吃的": r"蛋糕|奶茶|午饭|早餐|早饭|夜宵|甜点|吃饭",
}


def _state(turns, text: str, now: float) -> dict[str, Any]:
    """Newest first. Stop, apology and correction supersede older tone."""
    signals = {}
    for index, row in enumerate(turns):
        age = now - row["at"]
        prompt, answer = row["prompt"], row["answer"]
        if _STOP.search(prompt):
            break
        if _SENSITIVE.search(prompt) or _AMBIGUOUS.search(prompt) or "</think>" in answer.lower():
            continue
        signals["exchanged"] = True
        if _REPAIR.search(prompt + answer) or _CORRECT.search(prompt):
            if age <= 300 and "tone" not in signals:
                signals["tone"] = "reset"
            break
        if age <= 480 and "tone" not in signals:
            if _PLEASED.search(answer) and not re.search('不开心|不高兴|别笑|没笑|笑死你|对不起|[「“"]', answer):
                signals["tone"] = "glad"
            elif _ASKED.search(answer):
                signals["tone"] = "interested"
        if "subject" in signals:
            continue
        for topic, pattern in _TOPICS.items():
            if not re.search(pattern, prompt):
                continue
            same = bool(re.search(pattern, text))
            linked = (
                index == 0
                and age <= 600
                and _ASKED.search(answer)
                and _UPDATE.search(text)
                and not any(re.search(other, text) for other in _TOPICS.values())
            )
            if same or linked:
                signals["subject"] = topic
                if _ASKED.search(answer):
                    signals["asked"] = True
                break
    return signals


def lookup(runtime, ctx, pid: str, *, now: float | None = None) -> dict[str, Any]:
    uid, gid, umo = ctx.sender_id, ctx.group_id, ctx.umo
    if (
        not pid
        or pid != ctx.persona_id
        or not uid
        or uid == "bot"
        or not gid
        or not group_scope(umo, gid)
        or ctx.extra.get("is_private")
        or ctx.extra.get("multi_speaker_ambient")
        or _STOP.search(ctx.trigger_text)
        or runtime.chronicle_store.is_hidden(umo, "member", uid)
    ):
        return {}
    now = time.time() if now is None else now
    # Exclude this turn and its debounce tail. Recent speech is enough to rule
    # out an absence, never enough to infer a friendship or a long absence.
    seen = runtime.store.fetchone(
        """SELECT 1 FROM evidence WHERE umo=? AND sender_id=? AND hidden=0 AND persona_id=? AND group_id=?
           AND role='user' AND timestamp BETWEEN ? AND ? LIMIT 1""",
        (umo, uid, pid, gid, now - 86400, now - 60),
    )
    out = {"seen": True} if seen else {}
    route = ctx.extra.get("routing") or {}
    if (route.get("addressee_ids") and not route.get("bot_is_addressee")) or not any(
        route.get(key)
        for key in (
            "bot_is_addressee",
            "explicit_mention",
            "explicit_reply_to_bot",
            "vocative_mention",
            "ongoing_bot_thread",
        )
    ):
        return out
    # Start with a bounded set of real receipts. Point-read the bot row by its
    # primary key, then verify the source in a narrow window of the same room.
    # An unbounded self-join on evidence is expensive in an active room.
    pairs = runtime.store.fetchall(
        """SELECT f.bot_evidence_id AS id,f.trigger_msg_id AS mid,f.replied_at AS at
           FROM utterance_feedback f WHERE f.umo=? AND f.group_id=? AND f.persona_id=?
           AND f.target_member_id=? AND f.is_private=0 AND f.replied_at BETWEEN ? AND ?
           AND (f.is_direct=1 OR f.is_ongoing=1) AND f.trigger_msg_id<>''
           AND json_valid(f.platform_msg_ids_json) AND json_array_length(f.platform_msg_ids_json)>0
           AND trim(coalesce(json_extract(f.platform_msg_ids_json,'$[0]'),''))<>''
           ORDER BY f.replied_at DESC,f.id DESC LIMIT 6""",
        (umo, gid, pid, uid, now - 86400, now),
    )
    rows = []
    for pair in pairs:
        b = runtime.store.fetchone(
            """SELECT timestamp AS at,text AS answer,json_extract(metadata_json,'$.trigger_text') AS prompt
               FROM evidence WHERE id=? AND umo=? AND group_id=? AND persona_id=? AND hidden=0
               AND role='assistant' AND sender_id='bot' AND json_valid(metadata_json)
               AND json_extract(metadata_json,'$.trigger_msg_id')=? AND json_extract(metadata_json,'$.trigger_sender_id')=?
               AND (json_extract(metadata_json,'$.is_direct')=1 OR json_extract(metadata_json,'$.is_ongoing')=1)
               AND trim(coalesce(json_extract(metadata_json,'$.platform_msg_ids[0]'),''))<>''
               AND coalesce(json_extract(metadata_json,'$.is_private'),0)=0 AND timestamp BETWEEN ? AND ?""",
            (pair["id"], umo, gid, pid, pair["mid"], uid, max(now - 86400, pair["at"] - 1), min(now, pair["at"] + 1)),
        )
        if not b or not b["prompt"] or not b["answer"]:
            continue
        u = runtime.store.fetchone(
            """SELECT 1 FROM evidence WHERE umo=? AND sender_id=? AND hidden=0 AND persona_id=? AND group_id=?
               AND role='user' AND message_id=? AND timestamp BETWEEN ? AND ? AND text=? LIMIT 1""",
            (umo, uid, pid, gid, pair["mid"], b["at"] - 300, b["at"], b["prompt"]),
        )
        if u:
            rows.append(b)
    out.update(_state(rows, ctx.trigger_text.strip(), now))
    return out


async def attach(runtime, ctx, pid: str) -> None:
    if not ctx.extra.get("natural_group") or ctx.extra.get("multi_speaker_ambient") or ctx.extra.get("is_private"):
        return
    try:
        facts = await runtime.store.arun(lambda: lookup(runtime, ctx, pid))
        if facts:
            ctx.extra["conversation_trace"] = facts
    except Exception:
        log.warning("Short conversation context unavailable, using current turn only", exc_info=True)
