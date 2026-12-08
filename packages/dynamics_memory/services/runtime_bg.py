"""Background task scheduling helpers for DynamicsMemoryRuntime (extraction, feedback, impression, correction)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from chat_dynamics.sdk import IdleTickEvent, TurnEvent

from .command_helpers import normalize_persona_id

MAINTENANCE_INTERVAL_S = 3600.0
EXTRACT_FAILURE_COOLDOWN_S = 300.0
EXTRACT_BG_TIMEOUT_S = 110.0
MAX_EXTRACT_PER_TICK = 1
IMPRESSION_BG_TIMEOUT_S = 95.0
IMPRESSION_FAILURE_COOLDOWN_S = 300.0
FEEDBACK_BG_TIMEOUT_S = 110.0
FEEDBACK_FAILURE_COOLDOWN_S = 300.0
CORRECTION_BG_TIMEOUT_S = 60.0


def cfg_float(cfg: dict[str, Any], key: str, default: float) -> float:
    raw = cfg.get(key)
    if raw is None or raw == "":
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def find_ready_extraction_umos(rt: Any, event_umo: str, min_turns: int) -> list[str]:
    if event_umo:
        row = rt.store.fetchone(
            "SELECT COUNT(*) AS c FROM evidence WHERE umo = ? AND extracted = 0 AND hidden = 0",
            (event_umo,),
        )
        return [event_umo] if (row and int(row["c"] or 0) >= min_turns) else []
    rows = rt.store.fetchall(
        """
        SELECT umo FROM evidence
        WHERE extracted = 0 AND hidden = 0
        GROUP BY umo
        HAVING COUNT(*) >= ?
        ORDER BY MAX(timestamp) DESC
        LIMIT 8
        """,
        (min_turns,),
    )
    return [str(r["umo"]) for r in rows if r["umo"]]


def find_ready_feedback_target(rt: Any, event_umo: str, persona_id: str, now: float) -> tuple[str, bool, bool]:
    min_w = max(0.0, cfg_float(rt.config, "feedback_window_min_seconds", 60.0))
    max_w = max(min_w, cfg_float(rt.config, "feedback_window_max_seconds", 300.0))
    fup_n = max(1, int(cfg_float(rt.config, "feedback_window_followup_count", 6.0)))
    min_distill = max(1, int(cfg_float(rt.config, "feedback_distill_min_cases", 10.0)))

    matured = rt.store.feedback.find_matured_pending(
        event_umo, now=now, min_wait_s=min_w, max_wait_s=max_w, followup_trigger_count=fup_n, limit=15
    )
    for cand in matured:
        fb = cand["feedback"]
        if persona_id and fb.persona_id and fb.persona_id != persona_id:
            continue
        u = str(fb.umo)
        if rt._is_umo_allowed(u) and u not in rt._inflight_feedback and now >= rt._feedback_cooldown_until.get(u, 0.0):
            return u, True, False

    where_sql = "window_status='evaluated' AND distilled=0 AND status='active'"
    params: list[Any] = []
    if event_umo:
        where_sql += " AND umo = ?"
        params.append(event_umo)
    if persona_id:
        where_sql += " AND (persona_id = '' OR persona_id = ?)"
        params.append(persona_id)
    rows = rt.store.fetchall(
        f"SELECT umo FROM utterance_feedback WHERE {where_sql} GROUP BY umo HAVING COUNT(*) >= ? ORDER BY MAX(replied_at) DESC LIMIT 5",
        (*params, min_distill),
    )
    for r in rows:
        u = str(r["umo"])
        if rt._is_umo_allowed(u) and u not in rt._inflight_feedback and now >= rt._feedback_cooldown_until.get(u, 0.0):
            return u, False, True
    return "", False, False


async def schedule_feedback_cycle(rt: Any, event: IdleTickEvent, now: float) -> bool:
    is_heartbeat = bool((event.metadata or {}).get("heartbeat")) or not str(event.umo or "").strip()
    eff_p = "" if is_heartbeat else normalize_persona_id(event.persona_id, rt.config)
    target_umo, has_eval, has_distill = await rt.store.arun(
        lambda: find_ready_feedback_target(rt, event.umo, eff_p, now)
    )
    if not target_umo:
        return False
    rt._inflight_feedback.add(target_umo)
    min_distill = max(1, int(cfg_float(rt.config, "feedback_distill_min_cases", 10.0)))

    async def _run_feedback(u: str = target_umo, p: str = eff_p, do_eval: bool = has_eval, do_distill: bool = has_distill) -> None:
        if rt.handle.disposed:
            rt._inflight_feedback.discard(u)
            return
        failed = False
        try:
            if do_eval:
                res = await rt.feedback_eval.evaluate_matured_batch(u, persona_id=p)
                failed = bool(res.get("error"))
            if not failed and not rt.handle.disposed:
                should_distill = do_distill
                if not should_distill:
                    undistilled = await rt.store.arun(
                        lambda: rt.store.feedback.list_undistilled_cases(u, persona_id=p, limit=min_distill)
                    )
                    should_distill = len(undistilled) >= min_distill
                if should_distill and not rt.handle.disposed:
                    dres = await rt.feedback_distill.distill_lessons(u, persona_id=p)
                    failed = bool(dres.get("error"))
        except asyncio.CancelledError:
            raise
        except BaseException:
            failed = True
            raise
        finally:
            if not rt.handle.disposed:
                if failed:
                    rt._feedback_cooldown_until[u] = time.time() + FEEDBACK_FAILURE_COOLDOWN_S
                else:
                    rt._feedback_cooldown_until.pop(u, None)
            rt._inflight_feedback.discard(u)

    ok = rt.handle.llm.submit_background(
        _run_feedback,
        name=f"feedback:{target_umo}",
        timeout=FEEDBACK_BG_TIMEOUT_S,
        on_drop=lambda u=target_umo: rt._inflight_feedback.discard(u),
    )
    if not ok:
        rt._inflight_feedback.discard(target_umo)
    return ok


def schedule_impression_refresh(
    rt: Any, umo: str, member_id: str, *, persona_id: str = "", member_name: str = "", reason: str = ""
) -> bool:
    if not umo or not member_id or rt.handle.disposed or rt.config.get("impression_enabled", True) is False:
        return False
    key = (umo, str(member_id))
    now = time.time()
    if key in rt._inflight_impressions or now < rt._impression_cooldown_until.get(key, 0.0):
        return False
    rt._inflight_impressions.add(key)

    async def _run(u: str = umo, m: str = str(member_id), p: str = persona_id, n: str = member_name, r: str = reason) -> None:
        if rt.handle.disposed:
            rt._inflight_impressions.discard((u, m))
            return
        failed = False
        try:
            res = await rt.impression_service.refresh_member_impression(
                u, m, persona_id=p, member_name=n, reason=r, actor="system"
            )
            failed = not bool(res.get("ok"))
        except asyncio.CancelledError:
            raise
        except BaseException:
            failed = True
            raise
        finally:
            if not rt.handle.disposed:
                if failed:
                    rt._impression_cooldown_until[(u, m)] = time.time() + IMPRESSION_FAILURE_COOLDOWN_S
                else:
                    rt._impression_cooldown_until.pop((u, m), None)
            rt._inflight_impressions.discard((u, m))

    ok = rt.handle.llm.submit_background(
        _run,
        name=f"impression:{umo}:{member_id}",
        timeout=IMPRESSION_BG_TIMEOUT_S,
        on_drop=lambda k=key: rt._inflight_impressions.discard(k),
    )
    if not ok:
        rt._inflight_impressions.discard(key)
    return ok


def schedule_memory_correction(rt: Any, event: TurnEvent, *, evidence_id: int, detection: dict[str, Any]) -> bool:
    if rt.handle.disposed:
        return False
    key = f"{event.umo}:{evidence_id or event.message_id}"
    if key in rt._inflight_corrections:
        return False
    rt._inflight_corrections.add(key)

    async def _run(ev: TurnEvent = event, eid: int = evidence_id, det: dict[str, Any] = detection, k: str = key) -> None:
        try:
            if not rt.handle.disposed:
                await rt.memory_correction.process_quoted_correction(ev, evidence_id=eid, detection=det)
        finally:
            rt._inflight_corrections.discard(k)

    ok = rt.handle.llm.submit_background(
        _run,
        name=f"memory-correct:{event.umo}",
        timeout=CORRECTION_BG_TIMEOUT_S,
        on_drop=lambda k=key: rt._inflight_corrections.discard(k),
    )
    if not ok:
        rt._inflight_corrections.discard(key)
    return ok
