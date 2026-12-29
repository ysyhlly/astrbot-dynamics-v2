"""Find related unread material for a persona without polling, fetching or asking an LLM."""

from __future__ import annotations

import re
import time
from typing import Any

from .horizons_helpers import day_start_ts
from .life_threads import LifeThreadService

_WORDS = re.compile(r"[a-z0-9][a-z0-9+.-]*|[\u3400-\u9fff]+", re.I)
_GENERIC = frozenset("视频 游戏 一个 这个 什么 分享 相关 作品 有趣 讨论 观众 介绍 今天 这次 原来 故事 角色 看看".split())


def _tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for word in _WORDS.findall(text.lower()):
        if word.isascii():
            if len(word) >= 3 and not word.isdigit():
                tokens.add(word)
        else:
            tokens.update(word[i:i + 2] for i in range(len(word) - 1))
    return tokens - _GENERIC


def _score(terms: set[str], title: str, candidate: dict[str, Any], anchors: set[str]) -> float:
    if not terms:
        return 0.0
    name = str(candidate["title"] or "").strip().lower()
    in_name = terms & _tokens(name)
    exact = len(title) >= 2 and title in name
    if not exact and not in_name:
        return 0.0
    context = _tokens(name + " " + str(candidate.get("summary") or "")[:160])
    shared = terms & context
    # A common two-character word alone is too weak for a long, specific topic.
    if not exact and len(shared) < 2 and not any(len(t) >= 4 for t in in_name):
        return 0.0
    coverage = len(shared) / len(terms)
    if not exact and coverage < 0.30:
        return 0.0
    return (2.0 if exact else 0.0) + coverage + len(in_name) * 0.25 + min(4, len(anchors & context)) * 0.05


def match_unread(store: Any, persona_id: str, threads: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Rank only this persona's queued entries. Keep the bounded scan off the event loop."""
    if not threads:
        return {}
    rows = store.fetchall(
        "SELECT candidate_id,title,substr(summary,1,160) AS summary FROM horizon_candidates "
        "WHERE persona_id=? AND status='new' AND source_id!='anli' ORDER BY published_at DESC LIMIT 1500", (persona_id,),
    )
    matches = {}
    for thread in threads:
        if thread.get("persona_id") != persona_id or thread.get("status") != "active":
            continue
        title = str(thread.get("title") or "").lower().strip()
        terms = _tokens(title)
        if not terms:
            continue
        anchor = str(thread.get("note") or "")
        if thread.get("origin") == "horizons":
            refs = list(thread.get("source_refs") or [])
            refs.extend(
                e["evidence_ref"] for e in (thread.get("progress") or {}).get("entries", [])
                if isinstance(e, dict) and e.get("evidence_ref") and str(e.get("stage")).startswith(("reading:", "pursue"))
            )
            if refs:
                # Historical thread text may be from a withdrawn first note.
                approved = store.fetchone(
                    "SELECT digest FROM reading_notes LEFT JOIN reading_visibility USING(note_id,persona_id) "
                    "WHERE persona_id=? AND review_state='approved' AND coalesce(visibility,'public')='public' "
                    f"AND note_id IN ({','.join('?' for _ in refs)}) ORDER BY created_at DESC LIMIT 1",
                    (persona_id, *refs),
                )
                if not approved:
                    continue
                anchor = str(approved["digest"])
        anchors = _tokens(anchor[:180])
        best_score = 0.0
        for row in rows:
            score = _score(terms, title, row, anchors)
            if score > best_score:
                matches[thread["thread_id"]] = {"candidate_id": row["candidate_id"], "title": str(row["title"])[:90]}
                best_score = score
    return matches


def reading_block(horizons: Any, persona_id: str, *, now: float | None = None, idle_only: bool = False) -> str:
    if not horizons.autonomous_reading_enabled:
        return "reading_disabled"
    ts = time.time() if now is None else float(now)
    clock = horizons.clock_service.get_state(persona_id)
    if idle_only and clock.state != "idle":
        return f"clock_state={clock.state}"
    if clock.state not in {"awake", "idle"}:
        return "clock_unavailable"
    if persona_id in horizons._inflight:
        return "inflight"
    if clock.last_idle_read_at and ts - clock.last_idle_read_at < horizons.min_read_interval_seconds:
        return "min_read_interval"
    if horizons.store.count_reads_since(persona_id, day_start_ts(ts, clock.timezone)) >= horizons.daily_read_limit:
        return "daily_limit_reached"
    return ""


async def read_for_autonomy(horizons: Any, persona_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """Never fall back to the head of the general queue for a selected thread."""
    blocked = reading_block(horizons, persona_id)
    if blocked:
        return {"status": "skipped", "reason": blocked}
    tid = str(body.get("thread_id") or "")
    cid = ""
    if tid:
        thread = LifeThreadService(horizons.store).get(tid)
        if not thread or thread.get("origin") == "self_goal" or thread["persona_id"] != persona_id or thread["status"] != "active":
            return {"status": "skipped", "reason": "thread_unavailable"}
        candidates = await horizons.store.arun(lambda: match_unread(horizons.store, persona_id, [thread]))
        cid = str(candidates.get(tid, {}).get("candidate_id") or "")
        if not cid or cid != str(body.get("candidate_id") or ""):
            return {"status": "skipped", "reason": "no_related_material"}
    return await horizons.run_idle_reading_cycle(persona_id, candidate_id=cid, autonomous=True)
