"""Attribution for proactive group messages. No chat text is copied into the outcome journal."""

from __future__ import annotations

import re
from typing import Any

from ..sdk.growth import SCHEDULER_RECEIPT
from .autonomy_decision import normalize_utterance
from .autonomy_gate import local_day

_STOP = re.compile(r"别再(?:发|说|问|提|分享)|不要再(?:发|问|提|分享)|别刷屏|别吵了|别烦我了|别打扰|闭嘴|"
                   r"^(?:麻烦|请)?(?:别发了|别发这个了|不要发了|别再来了|不要再来了|别提了|别说了|别提这件事了)[了！!。啊呀\s]*$")


async def stop_on_quote(service: Any, event: Any) -> None:
    """An exact receipt can retract a work or silence a life theme in this one room."""
    meta = event.metadata or {}
    reply_to = str(meta.get("reply_to_id") or "")
    if (not reply_to or not event.group_id or event.is_bot or meta.get("is_private")
            or not event.sender_id or not _STOP.search(event.text) or service.mode() != "live"
            or event.sender_id in set(service.tuning.get("peer_bot_ids") or ())):
        return
    from . import growth_context as gc
    pid = event.persona_id or "default"
    if event.umo not in gc.rooms(service, pid):
        return
    records = service.store.fetchall(
        "SELECT o.*,c.persona_id,json_extract(c.decision_json,'$.life_event') AS life_event "
        "FROM autonomy_outcomes o JOIN autonomy_cycles c USING(cycle_id) "
        "WHERE o.umo=? AND c.persona_id=? AND c.mode='live' AND c.action='speak' AND o.sent_at<=? "
        "AND o.sent_at>=? AND json_valid(c.decision_json) AND (json_extract(c.decision_json,'$.work_sent')=1 "
        "OR json_extract(c.decision_json,'$.life_event') IS NOT NULL) "
        "ORDER BY o.sent_at DESC LIMIT 100", (event.umo, pid, event.timestamp, event.timestamp-30*86400))
    for row in records:
        detail = service.store.loads_json(row["detail_json"], {})
        if reply_to not in {str(x) for x in detail.get("platform_msg_ids", [])}:
            continue
        if event.sender_id in {"bot", str(detail.get("bot_id") or "")} or row["outcome"] == "negative":
            return
        if not row.get("life_event"):
            answer = await service._call("POST", gc.GOALS, receipt=SCHEDULER_RECEIPT, body={
                "action":"outcome", "persona_id":pid, "umo":event.umo, "intent_id":row["intent_id"], "outcome":"negative"})
            if not (answer and answer.get("ok")):
                return
        detail.update(signal="quoted_id",delay_seconds=round(event.timestamp-row["sent_at"],1))
        service.store.execute("UPDATE autonomy_outcomes SET outcome='negative',outcome_at=?,detail_json=? "
                              "WHERE cycle_id=? AND outcome!='negative'",
                              (event.timestamp,service.store.dumps_json(detail),row["cycle_id"]))
        day = local_day("Asia/Shanghai", event.timestamp)
        current = service.repo.quota(event.umo, day)
        limit = int(service.tuning.get("autonomy_ignore_streak_limit", 2))
        service.repo.bump_quota(event.umo, day, now=event.timestamp, ignore_streak=max(limit,current["ignore_streak"]))
        service.store.execute("UPDATE autonomy_group_profile SET updated_at=0 WHERE umo=?",(event.umo,))
        return


def _topic_match(left: str, right: str) -> bool:
    """A near-term mention still needs a content anchor in the proactive message."""
    a, b = normalize_utterance(left), normalize_utterance(right)
    if min(len(a), len(b)) < 3:
        return False
    simple = {"我觉得", "你觉得", "怎么了", "有没有", "是不是", "不知道", "你们都", "要不要", "什么事", "好像是"}
    return any(a[i:i+3] not in simple and a[i:i+3] in b for i in range(len(a) - 2))


def attribute(store: Any, row: dict[str, Any], cycle: dict[str, Any], *, peer_bots: set[str], anchors: list | None = None) -> dict[str, Any]:
    detail = store.loads_json(row.get("detail_json"), {}) or {}
    sent_at = float(row["sent_at"])
    end = float(row["window_ends_at"])
    ids = {str(mid) for mid in detail.get("platform_msg_ids", []) if mid}
    text = str(cycle.get("draft_text") or "")
    originals = {normalize_utterance(t) for t in [text, *text.splitlines()] if t.strip()}
    users = store.fetchall(
        "SELECT user_id,msg_id,created_at,reply_to_id,reply_to_text,explicit_reply_to_bot,explicit_mention,"
        "trigger_text,mentioned_ids_json FROM decision_snapshots WHERE umo=? AND created_at>? AND created_at<=? "
        "ORDER BY created_at,decision_id",
        (row["umo"], sent_at, end),
    )
    # Decision snapshots sample low-priority chatter. Include the complete decision log
    # when deciding whether a mention was the first response after the opener.
    first = True
    matched = None
    excluded = {"", "bot", str(detail.get("bot_id") or ""), *peer_bots}
    first_log = store.fetchone(
        "SELECT msg_id,created_at FROM decision_log WHERE umo=? AND created_at>? AND created_at<=? "
        "AND user_id NOT IN (SELECT value FROM json_each(?)) ORDER BY created_at,id LIMIT 1",
        (row["umo"], sent_at, end, store.dumps_json(sorted(excluded))),
    )
    for msg in users:
        uid = str(msg["user_id"] or "")
        if uid in excluded:
            continue
        mid = str(msg.get("reply_to_id") or "")
        quoted = normalize_utterance(msg.get("reply_to_text") or "")
        delay = float(msg["created_at"]) - sent_at
        match = ""
        if mid and mid in ids:
            match = "quoted_id"
        elif (not ids or not mid) and msg["explicit_reply_to_bot"] and quoted and quoted in originals:
            match = "quoted_text"
        elif (first and delay <= 120 and msg["explicit_mention"] and not mid and not quoted
              and (not first_log or first_log["msg_id"] == msg["msg_id"] or first_log["created_at"] > msg["created_at"])
              and len(store.loads_json(msg["mentioned_ids_json"], []) or []) <= 1
              and _topic_match(text, str(msg.get("trigger_text") or ""))):
            match = "direct_topic"
        first = False
        if match:
            negative = _STOP.search(str(msg["trigger_text"] or ""))
            result = {**detail, "signal": match, "delay_seconds": round(delay, 1),
                      "outcome": "negative" if negative else "replied"}
            # A later attributed stop takes precedence even for ordinary openers.
            if negative:
                return result
            matched = matched or result
            if anchors is not None and len(anchors) < 4 and msg["msg_id"]:
                anchors.append({"message_id": str(msg["msg_id"]), "sender_id": uid, "timestamp": msg["created_at"]})
    if matched:
        return matched
    # Both are unconfirmed for the World receipt and the daily safety streak.
    # The signal determines whether we have evidence for social learning.
    return {**detail, "signal": "no_activity" if first and not first_log else "no_direct_response", "outcome": "ignored"}


async def resolve_due(service: Any, now: float) -> None:
    repo = service.repo
    peers = {str(x) for x in service.tuning.get("peer_bot_ids") or ()}
    for row in repo.due_outcomes(now):
        cycle_id = str(row["cycle_id"])
        cyc = repo.get_cycle(cycle_id) or {}
        umo = str(row["umo"])
        anchors: list = []
        work = (cyc.get("decision") or {}).get("work_sent")
        detail = attribute(service.store, row, cyc, peer_bots=peers, anchors=anchors if work else None)
        outcome = detail.pop("outcome")
        if (cyc.get("decision") or {}).get("work_sent") and cyc.get("mode") == "live" and service.mode() == "live":
            from . import growth_context as gc
            from .agency_context import materials
            refs = []
            if (outcome == "replied" and service.tuning.get("autonomy_agency_enabled") and gc.enabled(service)
                    and umo in gc.rooms(service, cyc["persona_id"])):
                for anchor in anchors:
                    packet = await materials(service, cyc["persona_id"], umo, "response", response=anchor)
                    refs.extend(packet.get("refs", []))
            ack = await service._call("POST", "/api/dynamics/world/autonomy/goals", receipt=SCHEDULER_RECEIPT, body={
                "action": "outcome", "persona_id": cyc["persona_id"], "umo": umo,
                "intent_id": row["intent_id"], "outcome": outcome, "refs": refs,
            })
            # A temporary reload must not lose the only opportunity to record the response.
            if not ack or "ok" not in ack:
                continue
        if not repo.finish_outcome(cycle_id, outcome, now=now, detail=detail):
            continue
        # Settle only the send day's quota. Late resolution never clears a newer day's streak.
        day = str(detail.get("day") or local_day("Asia/Shanghai", float(row["sent_at"])))
        q = repo.quota(umo, day)
        if outcome == "replied":
            streak, delta = 0, {"social_drive": -5.0, "boredom": -4.0}
        elif outcome == "negative":
            limit = int(service.tuning.get("autonomy_ignore_streak_limit", 2))
            streak = max(limit, int(q.get("ignore_streak") or 0) + 1)
            delta = {"social_drive": -10.0, "boredom": 1.0}
        else:
            streak = int(q.get("ignore_streak") or 0) + 1
            delta = {} if detail.get("signal") == "no_activity" else {"social_drive": -2.0}
        repo.bump_quota(umo, day, now=now, ignore_streak=streak)
        service.store.execute("UPDATE autonomy_group_profile SET updated_at=0 WHERE umo=?", (umo,))
        if delta:
            await service._adjust_state(str(cyc.get("persona_id") or ""), delta, now)
