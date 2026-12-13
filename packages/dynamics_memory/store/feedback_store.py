"""Repository for utterance feedback, expression lessons, and RL prompt snapshots."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import fields
from typing import TYPE_CHECKING, Any

from ..models import ExpressionLesson, UtteranceFeedback

if TYPE_CHECKING:
    from .memory_store import UnifiedMemoryStore

_HUMAN_REWARD = {"positive": 1.0, "neutral": 0.0, "negative": -1.0}
_JSON_DEFAULTS: dict[str, Any] = {
    "sent_segments": [], "platform_msg_ids": [], "reaction_window": [], "emoji_reactions": [],
    "evidence_ids": [], "reward_breakdown": {}, "tags": [], "injected_case_ids": [],
    "injected_lesson_ids": [], "history_messages": [], "examples": [], "source_feedback_ids": [],
}
_INT_LISTS = frozenset({"evidence_ids", "injected_case_ids", "injected_lesson_ids", "source_feedback_ids"})
_BOOLS = frozenset({"is_private", "is_direct", "is_ongoing", "is_cold_room", "human_verified", "pinned", "rl_excluded", "distilled"})
_INTS = frozenset({"id", "bot_evidence_id", "followup_count", "revision", "hit_count", "outcome_pos", "outcome_neu", "outcome_neg", "outcome_cold"})
_FLOATS = frozenset({"replied_at", "window_closed_at", "emoji_reaction_bonus", "confidence", "reward", "effectiveness_score", "last_injected_at", "created_at", "updated_at"})
_UF_FIELDS = tuple(f.name for f in fields(UtteranceFeedback) if f.name != "id")
_UF_COLS_SQL = ",".join(f"{n}_json" if n in _JSON_DEFAULTS else n for n in _UF_FIELDS)
_UF_PH_SQL = ",".join("?" for _ in _UF_FIELDS)


def _clean_ids(ids: Sequence[int]) -> list[int]:
    return [int(i) for i in dict.fromkeys(ids) if int(i) > 0]


def _effectiveness(pos: int, neu: int, neg: int, cold: int) -> float:
    total = max(0, pos) + max(0, neu) + max(0, neg)
    raw = (max(0, pos) + 0.5 * max(0, neu) + 2.0 - 0.25 * max(0, cold)) / (total + 4.0)
    return round(max(0.05, min(0.98, raw)), 4)


def _fts_text(*parts: Any) -> str:
    return " ".join(s.strip() for p in parts for s in ([" ".join(str(x) for x in p)] if isinstance(p, (list, tuple)) else [str(p or "")]) if s.strip())


def _build_where(base: list[str], filters: Sequence[tuple[bool, str, Any]]) -> tuple[str, list[Any]]:
    clauses, params = list(base), []
    for cond, sql, val in filters:
        if cond:
            clauses.append(sql)
            params.extend(val) if isinstance(val, tuple) else (params.append(val) if val is not None else None)
    return " AND ".join(clauses), params


def _decode(cls: type[Any], row: dict[str, Any], loads: Any) -> Any:
    kw: dict[str, Any] = {}
    for f in fields(cls):
        n = f.name
        if n in _JSON_DEFAULTS:
            v = loads(row.get(f"{n}_json"), _JSON_DEFAULTS[n])
            kw[n] = [int(i) for i in v] if n in _INT_LISTS else (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else _JSON_DEFAULTS[n])
        else:
            kw[n] = bool(row.get(n)) if n in _BOOLS else int(row.get(n) or 0) if n in _INTS else float(row.get(n) or 0.0) if n in _FLOATS else str(row.get(n) or "")
    return cls(**kw)


class FeedbackStore:
    """Manages utterance_feedback, expression_lessons, revisions, and rl_prompt_snapshots."""

    def __init__(self, store: UnifiedMemoryStore) -> None:
        self.store = store

    # ---- RL Prompt Snapshots (Content-Addressed Dedup) --------------------

    def put_prompt_snapshot(self, kind: str, content: str) -> str:
        text = str(content or "")
        if not text:
            return ""
        k = str(kind or "prompt").strip()[:32]
        digest = hashlib.sha256(f"{k}:{text}".encode()).hexdigest()[:24]
        self.store.execute("INSERT OR IGNORE INTO rl_prompt_snapshots(prompt_hash,kind,content,created_at) VALUES (?,?,?,?)", (digest, k, text, time.time()))
        return digest

    def get_prompt_snapshots(self, hashes: Sequence[str]) -> dict[str, str]:
        clean = [str(h).strip() for h in dict.fromkeys(hashes) if str(h or "").strip()]
        out: dict[str, str] = {}
        for i in range(0, len(clean), 400):
            chunk = clean[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            for r in self.store.fetchall(f"SELECT prompt_hash,content FROM rl_prompt_snapshots WHERE prompt_hash IN ({ph})", chunk):
                out[str(r["prompt_hash"])] = str(r["content"])
        return out

    # ---- Internal Helpers -------------------------------------------------

    def _refresh_fts(self, conn: sqlite3.Connection, feedback_id: int, text: str) -> None:
        conn.execute("DELETE FROM utterance_feedback_fts WHERE feedback_id = ?", (int(feedback_id),))
        if text.strip():
            conn.execute("INSERT INTO utterance_feedback_fts(feedback_id,content) VALUES (?,?)", (int(feedback_id), text))

    def _insert_lesson_rev(self, conn: sqlite3.Connection, *args: Any) -> None:
        conn.execute("INSERT INTO expression_lesson_revisions(lesson_id,revision,scope_type,umo,kind,situation,guidance,examples_json,source_feedback_ids_json,confidence,reason,actor,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", args)

    def _row_to_feedback(self, r: dict[str, Any]) -> UtteranceFeedback:
        return _decode(UtteranceFeedback, r, self.store.loads_json)

    def _row_to_lesson(self, r: dict[str, Any]) -> ExpressionLesson:
        return _decode(ExpressionLesson, r, self.store.loads_json)

    def _encode_uf(self, item: UtteranceFeedback) -> list[Any]:
        dm = self.store.dumps_json
        return [
            dm(_clean_ids(getattr(item, n)) if n in _INT_LISTS else getattr(item, n)) if n in _JSON_DEFAULTS
            else int(bool(getattr(item, n))) if n in _BOOLS else int(getattr(item, n)) if n in _INTS
            else float(getattr(item, n)) if n in _FLOATS else str(getattr(item, n) or "")
            for n in _UF_FIELDS
        ]

    # ---- Utterance Feedback Lifecycle -------------------------------------

    def create_pending_utterance(self, item: UtteranceFeedback, *, indexed_tokens: str = "") -> UtteranceFeedback:
        now = time.time()
        item.replied_at, item.created_at, item.updated_at = float(item.replied_at or now), float(item.created_at or now), now
        item.window_status, item.status = item.window_status or "pending", item.status or "active"
        item.platform_msg_ids = [str(m).strip() for m in dict.fromkeys(item.platform_msg_ids) if str(m or "").strip()]
        with self.store.transaction() as conn:
            cur = conn.execute(f"INSERT INTO utterance_feedback({_UF_COLS_SQL}) VALUES ({_UF_PH_SQL})", self._encode_uf(item))
            item.id = int(cur.lastrowid or 0)
            for pmid in item.platform_msg_ids:
                conn.execute("INSERT OR REPLACE INTO feedback_platform_msgs(umo,platform_msg_id,feedback_id,created_at) VALUES (?,?,?,?)", (item.umo, pmid, item.id, now))
            fts = indexed_tokens or _fts_text(item.trigger_text, item.reply_text, item.context_summary, item.diagnosis, item.tags, item.effective_rewrite, item.target_member_name)
            self._refresh_fts(conn, item.id, fts)
        return item

    def get_feedback(self, feedback_id: int) -> UtteranceFeedback | None:
        row = self.store.fetchone("SELECT * FROM utterance_feedback WHERE id = ?", (int(feedback_id),))
        return self._row_to_feedback(row) if row else None

    def find_by_platform_msg_id(self, umo: str, platform_msg_id: str) -> UtteranceFeedback | None:
        mid = str(platform_msg_id or "").strip()
        if not umo or not mid:
            return None
        row = self.store.fetchone("SELECT uf.* FROM feedback_platform_msgs m JOIN utterance_feedback uf ON uf.id=m.feedback_id WHERE m.umo=? AND m.platform_msg_id=? LIMIT 1", (umo, mid))
        if row is None:
            row = self.store.fetchone("SELECT * FROM utterance_feedback WHERE umo=? AND bot_msg_id=? ORDER BY id DESC LIMIT 1", (umo, mid))
        return self._row_to_feedback(row) if row else None

    def find_recent_by_text(self, umo: str, text: str, *, max_age_s: float = 86400.0, now: float | None = None) -> UtteranceFeedback | None:
        needle = str(text or "").strip()
        if not umo or not needle:
            return None
        cutoff = (time.time() if now is None else float(now)) - max(0.0, float(max_age_s))
        cands = [self._row_to_feedback(r) for r in self.store.fetchall("SELECT * FROM utterance_feedback WHERE umo=? AND replied_at>=? ORDER BY replied_at DESC, id DESC LIMIT 60", (umo, cutoff))]
        for fb in cands:
            if needle == fb.reply_text.strip() or any(needle == str(s).strip() for s in fb.sent_segments):
                return fb
        if len(needle) < 2:
            return None
        for fb in cands:
            rt, segs = fb.reply_text.strip(), [str(s).strip() for s in fb.sent_segments if str(s).strip()]
            if (rt and (needle in rt or (len(rt) >= 4 and rt in needle))) or any(needle in s or (len(s) >= 4 and s in needle) for s in segs):
                return fb
        return None

    def update_emoji_reactions(
        self, feedback_id: int, *, emoji_reactions: list[dict[str, Any]], emoji_reaction_bonus: float,
        reward: float | None = None, reward_breakdown: dict[str, Any] | None = None,
        verdict: str | None = None, signal_type: str | None = None, is_cold_room: bool | None = None,
    ) -> UtteranceFeedback | None:
        now, dm, fid = time.time(), self.store.dumps_json, int(feedback_id)
        with self.store.transaction() as conn:
            if conn.execute("SELECT 1 FROM utterance_feedback WHERE id=?", (fid,)).fetchone() is None:
                return None
            sets, params = ["emoji_reactions_json=?", "emoji_reaction_bonus=?", "updated_at=?"], [dm(list(emoji_reactions or [])), round(float(emoji_reaction_bonus), 4), now]
            for val, col, conv in ((reward, "reward=?", lambda x: max(-1.0, min(1.0, float(x)))), (reward_breakdown, "reward_breakdown_json=?", dm), (verdict, "verdict=?", lambda x: str(x).strip().lower()), (signal_type, "signal_type=?", lambda x: str(x).strip()), (is_cold_room, "is_cold_room=?", lambda x: int(bool(x)))):
                if val is not None:
                    sets.append(col)
                    params.append(conv(val))
            conn.execute(f"UPDATE utterance_feedback SET {','.join(sets)} WHERE id=?", (*params, fid))
            return self._row_to_feedback(dict(conn.execute("SELECT * FROM utterance_feedback WHERE id=?", (fid,)).fetchone()))

    def find_matured_pending(
        self, umo: str = "", *, now: float | None = None, min_wait_s: float = 60.0, max_wait_s: float = 300.0,
        followup_trigger_count: int = 6, limit: int = 5, force_all: bool = False,
    ) -> list[dict[str, Any]]:
        ref_now = time.time() if now is None else float(now)
        lim, min_w, trig_n = max(1, min(int(limit), 50)), max(0.0, float(min_wait_s)), max(1, int(followup_trigger_count))
        max_w, fcap = max(min_w, float(max_wait_s)), max(8, trig_n)
        where, params = _build_where(["window_status='pending'"], ((bool(umo), "umo=?", umo), (not force_all, "replied_at<=?", ref_now - min_w)))
        rows = self.store.fetchall(f"SELECT * FROM utterance_feedback WHERE {where} ORDER BY replied_at ASC, id ASC LIMIT ?", (*params, max(lim * 10, 50)))
        matured: list[dict[str, Any]] = []
        for raw in rows:
            fb = self._row_to_feedback(raw)
            end = min(ref_now, fb.replied_at + max_w)
            next_bot = self.store.fetchone(
                "SELECT min(replied_at) AS ts FROM utterance_feedback WHERE umo=? AND replied_at>? AND replied_at<=?",
                (fb.umo, fb.replied_at, end),
            )
            f_rows = self.store.fetchall(
                "SELECT * FROM evidence WHERE umo=? AND hidden=0 AND role='user' AND timestamp<=? AND (timestamp>? OR (?>0 AND timestamp=? AND id>?)) ORDER BY timestamp ASC, id ASC LIMIT ?",
                (fb.umo, end, fb.replied_at, fb.bot_evidence_id, fb.replied_at, fb.bot_evidence_id, max(fcap,128)),
            )
            elapsed = ref_now - fb.replied_at
            if not force_all and elapsed < max_w and not (elapsed >= min_w and len(f_rows) >= trig_n):
                continue
            p_rows = self.store.fetchall(
                "SELECT * FROM evidence WHERE umo=? AND hidden=0 AND (timestamp<? OR (?>0 AND timestamp=? AND id<?) OR (?=0 AND timestamp=?)) ORDER BY timestamp DESC, id DESC LIMIT 5",
                (fb.umo, fb.replied_at, fb.bot_evidence_id, fb.replied_at, fb.bot_evidence_id, fb.bot_evidence_id, fb.replied_at),
            )
            pre = [{"evidence_id": int(r["id"]), "role": str(r["role"]), "sender_id": str(r["sender_id"]), "sender_name": str(r["sender_name"]), "text": str(r["text"]), "timestamp": float(r["timestamp"])} for r in reversed(p_rows)]
            followups = []
            targets = {str(x) for x in [fb.bot_msg_id,*fb.platform_msg_ids] if x}
            for r in f_rows:
                if fb.persona_id and r["persona_id"] and r["persona_id"] != fb.persona_id:
                    continue
                m = self.store.loads_json(r["metadata_json"], {})
                meta = m if isinstance(m, dict) else {}
                ref = str(meta.get("reply_to_id") or meta.get("reply_to_msg_id") or "").strip()
                exact = bool(ref and ref in targets)
                if ref and not exact:
                    continue
                if not exact and next_bot and next_bot["ts"] and r["timestamp"] >= next_bot["ts"]:
                    continue
                direct = bool(meta.get("mentions_bot") or meta.get("is_at_bot") or meta.get("is_direct") or meta.get("reply_to_bot"))
                owner = str(r["sender_id"]) == fb.target_member_id and bool(fb.target_member_id)
                attribution = "exact" if exact else "direct" if direct else "target" if owner else "background"
                followups.append({
                    "attribution": attribution,
                    "dt_seconds": round(max(0.0, float(r["timestamp"]) - fb.replied_at), 1),
                    "sender_id": str(r["sender_id"]), "sender_name": str(r["sender_name"]), "text": str(r["text"]), "evidence_id": int(r["id"]),
                    "reply_to_bot": exact or bool(meta.get("reply_to_bot")),
                    "mentions_bot": bool(meta.get("mentions_bot") or meta.get("is_at_bot") or meta.get("is_direct")),
                    "is_target_speaker": bool(fb.target_member_id and str(r["sender_id"]) == fb.target_member_id),
                })
            ranked = sorted(followups, key=lambda f: ("exact","direct","target","background").index(f["attribution"]))
            followups = sorted(ranked[:8], key=lambda f: f["dt_seconds"])
            matured.append({"feedback": fb, "pre_context": pre, "followups": followups})
            if len(matured) >= lim:
                break
        return matured

    def save_evaluation(
        self, feedback_id: int, *, verdict: str, signal_type: str, is_cold_room: bool, confidence: float,
        reward: float, reward_breakdown: dict[str, Any], tags: list[str], diagnosis: str, suggested_rewrite: str,
        eval_model: str, followup_count: int, reaction_summary: str, reaction_window: list[dict[str, Any]],
        evidence_ids: list[int], window_closed_at: float, indexed_tokens: str = "",
    ) -> UtteranceFeedback | None:
        now, dm, fid = time.time(), self.store.dumps_json, int(feedback_id)
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM utterance_feedback WHERE id=?", (fid,)).fetchone()
            if row is None or row["human_verified"] or row["window_status"] != "pending":
                return None
            conn.execute(
                "UPDATE utterance_feedback SET window_status='evaluated',window_closed_at=?,followup_count=?,reaction_summary=?,"
                "reaction_window_json=?,evidence_ids_json=?,verdict=?,signal_type=?,is_cold_room=?,confidence=?,reward=?,"
                "reward_breakdown_json=?,tags_json=?,diagnosis=?,suggested_rewrite=?,eval_model=?,eval_error='',updated_at=? WHERE id=?",
                (float(window_closed_at), int(followup_count), str(reaction_summary or "")[:1000], dm(reaction_window),
                 dm(_clean_ids(evidence_ids)), str(verdict or "").strip(), str(signal_type or "").strip(), int(bool(is_cold_room)),
                 max(0.0, min(1.0, float(confidence))), max(-1.0, min(1.0, float(reward))), dm(reward_breakdown or {}),
                 dm(list(tags or [])[:12]), str(diagnosis or "")[:1000], str(suggested_rewrite or "")[:2000], str(eval_model or "")[:120], now, fid),
            )
            self._refresh_fts(conn, fid, indexed_tokens or _fts_text(row["trigger_text"], row["reply_text"], row["context_summary"], diagnosis, tags, suggested_rewrite or row["human_rewrite"], row["target_member_name"]))
            return self._row_to_feedback(dict(conn.execute("SELECT * FROM utterance_feedback WHERE id=?", (fid,)).fetchone()))

    def mark_eval_failed(self, feedback_id: int, error: str) -> None:
        self.store.execute("UPDATE utterance_feedback SET window_status='failed',eval_error=?,updated_at=? WHERE id=? AND human_verified=0 AND window_status='pending'", (str(error or "")[:500], time.time(), int(feedback_id)))

    def reset_failed_for_retry(self, umo: str = "", *, persona_id: str = "") -> int:
        where, params = _build_where(["window_status='failed'"], ((bool(umo), "umo=?", umo), (bool(persona_id), "(persona_id='' OR persona_id=?)", persona_id)))
        cur = self.store.execute(f"UPDATE utterance_feedback SET window_status='pending',eval_error='',updated_at=? WHERE {where}", (time.time(), *params))
        return int(cur.rowcount or 0)

    def _apply_outcome_deltas(self, c_ids: list[int], l_ids: list[int], dp: int, dnu: int, dng: int, dc: int) -> None:
        if (not c_ids and not l_ids) or (dp == 0 and dnu == 0 and dng == 0 and dc == 0):
            return
        now = time.time()
        with self.store.transaction() as conn:
            for table, ids in (("utterance_feedback", c_ids), ("expression_lessons", l_ids)):
                if not ids:
                    continue
                ph = ",".join("?" for _ in ids)
                for r in conn.execute(f"SELECT id,hit_count,status,outcome_pos,outcome_neu,outcome_neg,outcome_cold FROM {table} WHERE id IN ({ph})", ids).fetchall():
                    p, nu, ng, cd = max(0, int(r["outcome_pos"]) + dp), max(0, int(r["outcome_neu"]) + dnu), max(0, int(r["outcome_neg"]) + dng), max(0, int(r["outcome_cold"]) + dc)
                    eff = _effectiveness(p, nu, ng, cd)
                    st = "archived" if (table == "expression_lessons" and str(r["status"]) == "active" and int(r["hit_count"] or 0) >= 3 and ng >= 3 and ng > p and eff < 0.30) else str(r["status"])
                    conn.execute(f"UPDATE {table} SET outcome_pos=?,outcome_neu=?,outcome_neg=?,outcome_cold=?,effectiveness_score=?,status=?,updated_at=? WHERE id=?", (p, nu, ng, cd, eff, st, now, int(r["id"])))

    def apply_closed_loop_outcome(self, injected_case_ids: list[int], injected_lesson_ids: list[int], *, verdict: str, is_cold_room: bool) -> None:
        v = str(verdict or "").strip().lower()
        self._apply_outcome_deltas(_clean_ids(injected_case_ids), _clean_ids(injected_lesson_ids), int(v == "positive"), int(v == "neutral"), int(v == "negative"), int(bool(is_cold_room)))

    def apply_closed_loop_delta(self, injected_case_ids: list[int], injected_lesson_ids: list[int], *, old_verdict: str, old_cold: bool, new_verdict: str, new_cold: bool) -> None:
        ov, nv = str(old_verdict or "").strip().lower(), str(new_verdict or "").strip().lower()
        self._apply_outcome_deltas(_clean_ids(injected_case_ids), _clean_ids(injected_lesson_ids), int(nv == "positive") - int(ov == "positive"), int(nv == "neutral") - int(ov == "neutral"), int(nv == "negative") - int(ov == "negative"), int(bool(new_cold)) - int(bool(old_cold)))

    def record_injection(self, case_ids: list[int], lesson_ids: list[int], *, now: float | None = None) -> None:
        c_ids, l_ids = _clean_ids(case_ids), _clean_ids(lesson_ids)
        if not c_ids and not l_ids:
            return
        ts = time.time() if now is None else float(now)
        with self.store.transaction() as conn:
            for table, ids in (("utterance_feedback", c_ids), ("expression_lessons", l_ids)):
                if ids:
                    ph = ",".join("?" for _ in ids)
                    conn.execute(f"UPDATE {table} SET hit_count=hit_count+1,last_injected_at=? WHERE id IN ({ph})", (ts, *ids))

    def search_relevant_cases(
        self, umo: str, *, persona_id: str = "", sender_id: str = "", fts_query: str = "",
        min_confidence: float = 0.55, cooldown_s: float = 900.0, now: float | None = None, limit: int = 20,
    ) -> list[UtteranceFeedback]:
        if not umo:
            return []
        ref_now, lim = (time.time() if now is None else float(now)), max(1, min(int(limit), 100))
        where, params = _build_where(
            ["uf.status='active'", "uf.window_status='evaluated'", "(uf.human_verdict!='' OR uf.verdict!='')",
             "(uf.target_member_id='' OR NOT EXISTS (SELECT 1 FROM privacy_hides ph WHERE ph.umo=uf.umo AND ph.target_type='member' AND ph.target_id=uf.target_member_id))"],
            ((True, "uf.umo=?", umo), (True, "(uf.human_verified=1 OR uf.pinned=1 OR uf.confidence>=?)", float(min_confidence)),
             (bool(persona_id), "(uf.persona_id='' OR uf.persona_id=?)", persona_id),
             (cooldown_s > 0, "(uf.last_injected_at<=0 OR (?-uf.last_injected_at)>=?)", (ref_now, float(cooldown_s)))),
        )
        found: dict[int, tuple[UtteranceFeedback, bool]] = {}
        if fts_query.strip():
            try:
                for r in self.store.fetchall(
                    f"SELECT uf.* FROM utterance_feedback_fts JOIN utterance_feedback uf ON uf.id=utterance_feedback_fts.feedback_id WHERE utterance_feedback_fts MATCH ? AND {where} ORDER BY bm25(utterance_feedback_fts) ASC LIMIT ?",
                    (fts_query.strip(), *params, lim * 2),
                ):
                    fb = self._row_to_feedback(r)
                    found[fb.id] = (fb, True)
            except sqlite3.OperationalError:
                pass
        if len(found) < lim:
            for r in self.store.fetchall(f"SELECT uf.* FROM utterance_feedback uf WHERE {where} ORDER BY uf.pinned DESC, uf.effectiveness_score DESC, uf.replied_at DESC LIMIT ?", (*params, lim * 2)):
                fb = self._row_to_feedback(r)
                found.setdefault(fb.id, (fb, False))
        ordered = sorted(found.values(), key=lambda e: (int(e[0].pinned), int(bool(sender_id and e[0].target_member_id == sender_id)), int(e[1]), e[0].effectiveness_score, e[0].confidence, e[0].replied_at), reverse=True)
        return [fb for fb, _ in ordered[:lim]]

    def paginate_cases(
        self, umo: str = "", *, persona_id: str = "", verdict: str = "", is_cold_room: bool | None = None,
        window_status: str = "", pinned: bool | None = None, human_verified: bool | None = None,
        has_emoji: bool | None = None, query: str = "", limit: int = 30, offset: int = 0,
    ) -> dict[str, Any]:
        like = f"%{query}%"
        where, params = _build_where([], (
            (bool(umo), "umo=?", umo), (bool(persona_id), "(persona_id='' OR persona_id=?)", persona_id),
            (bool(verdict and verdict.strip().lower() != "all"), "CASE WHEN human_verdict!='' THEN human_verdict ELSE verdict END=?", verdict.strip().lower()),
            (is_cold_room is not None, "is_cold_room=?", int(bool(is_cold_room))),
            (bool(window_status and window_status.strip().lower() != "all"), "window_status=?", window_status.strip().lower()),
            (pinned is not None, "pinned=?", int(bool(pinned))), (human_verified is not None, "human_verified=?", int(bool(human_verified))),
            (has_emoji is True, "emoji_reactions_json!='[]'", None), (has_emoji is False, "emoji_reactions_json='[]'", None),
            (bool(query), "(trigger_text LIKE ? OR reply_text LIKE ? OR diagnosis LIKE ? OR suggested_rewrite LIKE ? OR human_rewrite LIKE ? OR target_member_name LIKE ? OR tags_json LIKE ?)", (like,) * 7),
        ))
        page = self.store.paginate("utterance_feedback", where=where, params=params, order_by="pinned DESC, replied_at DESC, id DESC", limit=max(1, min(int(limit), 200)), offset=max(0, int(offset)))
        page["items"] = [self._row_to_feedback(r).to_dict() for r in page["items"]]
        return page

    def manual_override(
        self, feedback_id: int, *, human_verdict: str | None = None, human_rewrite: str | None = None,
        human_note: str | None = None, pinned: bool | None = None, status: str | None = None, rl_excluded: bool | None = None,
    ) -> UtteranceFeedback | None:
        now = time.time()
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM utterance_feedback WHERE id=?", (int(feedback_id),)).fetchone()
            if row is None:
                return None
            cur = self._row_to_feedback(dict(row))
            sets, params, new_hr = ["updated_at=?"], [now], cur.human_rewrite
            if human_verdict is not None:
                hv = str(human_verdict).strip().lower()
                sets.append("human_verdict=?")
                params.append(hv)
                if hv in _HUMAN_REWARD:
                    bd = dict(cur.reward_breakdown)
                    if "auto_confidence" not in bd and not cur.human_verdict:
                        bd["auto_confidence"] = float(cur.confidence)
                        sets.append("reward_breakdown_json=?")
                        params.append(self.store.dumps_json(bd))
                    sets.extend(["human_verified=1", "confidence=1.0", "reward=?"])
                    params.append(_HUMAN_REWARD[hv])
                    if hv in ("positive", "neutral"):
                        sets.append("is_cold_room=0")
                    if cur.window_status != "evaluated":
                        sets.append("window_status='evaluated'")
                elif not hv and not (human_rewrite if human_rewrite is not None else cur.human_rewrite):
                    sets.append("human_verified=0")
            if human_rewrite is not None:
                new_hr = str(human_rewrite).strip()[:2000]
                sets.append("human_rewrite=?")
                params.append(new_hr)
                if new_hr:
                    sets.append("human_verified=1")
            if human_rewrite is not None or human_verdict is not None:
                verified = bool((new_hr if human_rewrite is not None else cur.human_rewrite)
                                or (hv if human_verdict is not None else cur.human_verdict))
                sets.extend(["human_verified=?", "distilled=0"])
                params.append(int(verified))
            for val, col, conv in ((human_note, "human_note=?", lambda x: str(x).strip()[:1000]), (pinned, "pinned=?", lambda x: int(bool(x))), (status, "status=?", lambda x: "disabled" if str(x).strip().lower() == "disabled" else "active"), (rl_excluded, "rl_excluded=?", lambda x: int(bool(x)))):
                if val is not None:
                    sets.append(col)
                    params.append(conv(val))
            conn.execute(f"UPDATE utterance_feedback SET {','.join(sets)} WHERE id=?", (*params, cur.id))
            if human_rewrite is not None or human_note is not None:
                self._refresh_fts(conn, cur.id, _fts_text(cur.trigger_text, cur.reply_text, cur.context_summary, cur.diagnosis, cur.tags, new_hr or cur.suggested_rewrite, cur.target_member_name))
            return self._row_to_feedback(dict(conn.execute("SELECT * FROM utterance_feedback WHERE id=?", (cur.id,)).fetchone()))

    def delete_case(self, feedback_id: int) -> bool:
        with self.store.transaction() as conn:
            conn.execute("DELETE FROM utterance_feedback_fts WHERE feedback_id=?", (int(feedback_id),))
            conn.execute("DELETE FROM feedback_platform_msgs WHERE feedback_id=?", (int(feedback_id),))
            return bool(conn.execute("DELETE FROM utterance_feedback WHERE id=?", (int(feedback_id),)).rowcount)

    def list_undistilled_cases(self, umo: str, *, persona_id: str = "", limit: int = 30) -> list[UtteranceFeedback]:
        where, params = _build_where(["window_status='evaluated'", "distilled=0", "status='active'"], ((True, "umo=?", umo), (bool(persona_id), "(persona_id='' OR persona_id=?)", persona_id)))
        rows = self.store.fetchall(f"SELECT * FROM utterance_feedback WHERE {where} ORDER BY replied_at ASC, id ASC LIMIT ?", (*params, max(1, min(int(limit), 200))))
        return [self._row_to_feedback(r) for r in rows]

    def mark_cases_distilled(self, feedback_ids: list[int]) -> None:
        clean = _clean_ids(feedback_ids)
        if clean:
            ph = ",".join("?" for _ in clean)
            self.store.execute(f"UPDATE utterance_feedback SET distilled=1,updated_at=? WHERE id IN ({ph})", (time.time(), *clean))

    # ---- Expression Lessons & Versioned Revisions -------------------------

    def upsert_lesson(self, lesson: ExpressionLesson, *, reason: str = "", actor: str = "system") -> tuple[ExpressionLesson, dict[str, Any]]:
        now, dm = time.time(), self.store.dumps_json
        scope = "persona_global" if lesson.scope_type == "persona_global" else "group"
        umo, mid = ("", "") if scope == "persona_global" else (str(lesson.umo or ""), str(lesson.member_id or ""))
        status, conf, ex_j = str(lesson.status or "active").strip() or "active", max(0.0, min(1.0, float(lesson.confidence))), dm(lesson.examples)
        with self.store.transaction() as conn:
            existing = conn.execute("SELECT * FROM expression_lessons WHERE scope_type=? AND umo=? AND persona_id=? AND member_id=? AND lesson_key=?", (scope, umo, lesson.persona_id, mid, lesson.lesson_key)).fetchone()
            before: dict[str, Any] = {}
            if existing is not None:
                prev = self._row_to_lesson(dict(existing))
                before, new_rev = prev.to_dict(), prev.revision + 1
                src_ids = _clean_ids([*prev.source_feedback_ids, *lesson.source_feedback_ids])[:50]
                src_j = dm(src_ids)
                conn.execute("UPDATE expression_lessons SET kind=?,situation=?,guidance=?,examples_json=?,source_feedback_ids_json=?,confidence=?,revision=?,status=?,updated_at=? WHERE id=?", (lesson.kind, lesson.situation, lesson.guidance, ex_j, src_j, conf, new_rev, status, now, prev.id))
                lesson.id, lesson.revision, lesson.created_at = prev.id, new_rev, prev.created_at
            else:
                src_ids = _clean_ids(lesson.source_feedback_ids)[:50]
                src_j = dm(src_ids)
                cur = conn.execute("INSERT INTO expression_lessons(scope_type,umo,persona_id,member_id,lesson_key,kind,situation,guidance,examples_json,source_feedback_ids_json,confidence,revision,status,effectiveness_score,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)", (scope, umo, lesson.persona_id, mid, lesson.lesson_key, lesson.kind, lesson.situation, lesson.guidance, ex_j, src_j, conf, status, float(lesson.effectiveness_score or 0.5), now, now))
                lesson.id, lesson.revision, lesson.created_at = int(cur.lastrowid or 0), 1, now
            lesson.scope_type, lesson.umo, lesson.member_id, lesson.status, lesson.source_feedback_ids, lesson.updated_at = scope, umo, mid, status, src_ids, now
            self._insert_lesson_rev(conn, lesson.id, lesson.revision, scope, umo, lesson.kind, lesson.situation, lesson.guidance, ex_j, src_j, conf, reason, actor, now)
        return lesson, before

    def get_lesson(self, lesson_id: int) -> ExpressionLesson | None:
        row = self.store.fetchone("SELECT * FROM expression_lessons WHERE id = ?", (int(lesson_id),))
        return self._row_to_lesson(row) if row else None

    def list_active_lessons(self, umo: str, *, persona_id: str = "", include_global: bool = True, member_id: str = "") -> list[ExpressionLesson]:
        grp_w, params = _build_where(
            ["scope_type='group'", "(member_id='' OR NOT EXISTS (SELECT 1 FROM privacy_hides ph WHERE ph.umo=expression_lessons.umo AND ph.target_type='member' AND ph.target_id=expression_lessons.member_id))"],
            ((True, "umo=?", umo), (bool(persona_id), "(persona_id='' OR persona_id=?)", persona_id), (bool(member_id), "(member_id='' OR member_id=?)", member_id)),
        )
        branch = f"({grp_w})"
        if include_global:
            if persona_id:
                branch = f"({branch} OR (scope_type='persona_global' AND umo='' AND (persona_id='' OR persona_id=?)))"
                params.append(persona_id)
            else:
                branch = f"({branch} OR (scope_type='persona_global' AND umo=''))"
        rows = self.store.fetchall(f"SELECT * FROM expression_lessons WHERE status='active' AND {branch} ORDER BY CASE WHEN scope_type='group' THEN 0 ELSE 1 END, CASE WHEN member_id!='' THEN 0 ELSE 1 END, effectiveness_score DESC, confidence DESC, updated_at DESC", params)
        return [self._row_to_lesson(r) for r in rows]

    def paginate_lessons(
        self, umo: str = "", *, persona_id: str = "", scope_type: str = "all", status: str = "all",
        query: str = "", limit: int = 50, offset: int = 0,
    ) -> dict[str, Any]:
        sc, like = str(scope_type or "all").strip().lower(), f"%{query}%"
        where, params = _build_where([], (
            (sc == "group", "scope_type='group'", None), (sc == "group" and bool(umo), "umo=?", umo),
            (sc == "persona_global", "scope_type='persona_global'", None),
            (sc not in ("group", "persona_global") and bool(umo), "((scope_type='group' AND umo=?) OR scope_type='persona_global')", umo),
            (bool(persona_id), "(persona_id='' OR persona_id=?)", persona_id),
            (bool(status and str(status).strip().lower() != "all"), "status=?", str(status).strip().lower()),
            (bool(query), "(lesson_key LIKE ? OR situation LIKE ? OR guidance LIKE ?)", (like, like, like)),
        ))
        page = self.store.paginate("expression_lessons", where=where, params=params, order_by="CASE WHEN scope_type='group' THEN 0 ELSE 1 END, effectiveness_score DESC, updated_at DESC, id DESC", limit=max(1, min(int(limit), 200)), offset=max(0, int(offset)))
        page["items"] = [self._row_to_lesson(r).to_dict() for r in page["items"]]
        return page

    def update_lesson(
        self, lesson_id: int, *, guidance: str | None = None, situation: str | None = None, kind: str | None = None,
        scope_type: str | None = None, umo: str | None = None, status: str | None = None, reason: str = "manual_edit", actor: str = "admin",
    ) -> ExpressionLesson | None:
        now = time.time()
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM expression_lessons WHERE id=?", (int(lesson_id),)).fetchone()
            if row is None:
                return None
            cur = self._row_to_lesson(dict(row))
            ns = cur.scope_type if scope_type is None else ("persona_global" if scope_type == "persona_global" else "group")
            if ns == "persona_global":
                nu, nm = "", ""
            else:
                nu = str(umo).strip() if (umo is not None and str(umo).strip()) else cur.umo
                if not nu:
                    raise ValueError("Changing scope_type to 'group' requires a non-empty 'umo'.")
                nm = cur.member_id
            conflict = conn.execute(
                "SELECT id FROM expression_lessons WHERE scope_type=? AND umo=? AND persona_id=? AND member_id=? AND lesson_key=? AND id!=?",
                (ns, nu, cur.persona_id, nm, cur.lesson_key, cur.id),
            ).fetchone()
            if conflict is not None:
                raise ValueError(f"A {ns} lesson with key '{cur.lesson_key}' already exists in this scope (id={int(conflict['id'])}).")
            nk, nsit, nguid = (cur.kind if kind is None else str(kind).strip()), (cur.situation if situation is None else str(situation).strip()[:500]), (cur.guidance if guidance is None else str(guidance).strip()[:1000])
            nst, changed = (cur.status if status is None else str(status).strip()), any(x is not None for x in (guidance, situation, kind, scope_type)) or (nu != cur.umo)
            nrev = cur.revision + 1 if changed else cur.revision
            conn.execute("UPDATE expression_lessons SET scope_type=?,umo=?,member_id=?,kind=?,situation=?,guidance=?,revision=?,status=?,updated_at=? WHERE id=?", (ns, nu, nm, nk, nsit, nguid, nrev, nst, now, cur.id))
            if changed:
                self._insert_lesson_rev(conn, cur.id, nrev, ns, nu, nk, nsit, nguid, self.store.dumps_json(cur.examples), self.store.dumps_json(cur.source_feedback_ids), cur.confidence, reason, actor, now)
            return self._row_to_lesson(dict(conn.execute("SELECT * FROM expression_lessons WHERE id=?", (cur.id,)).fetchone()))

    def rollback_lesson(self, lesson_id: int, *, target_revision: int | None = None, actor: str = "admin") -> ExpressionLesson | None:
        now = time.time()
        with self.store.transaction() as conn:
            cur_row = conn.execute("SELECT * FROM expression_lessons WHERE id=?", (int(lesson_id),)).fetchone()
            if cur_row is None:
                return None
            cur = self._row_to_lesson(dict(cur_row))
            rev = conn.execute(
                "SELECT * FROM expression_lesson_revisions WHERE lesson_id=? AND revision=?" if target_revision is not None
                else "SELECT * FROM expression_lesson_revisions WHERE lesson_id=? AND revision<? ORDER BY revision DESC LIMIT 1",
                (cur.id, int(target_revision) if target_revision is not None else cur.revision),
            ).fetchone()
            if rev is None:
                conn.execute("UPDATE expression_lessons SET status='rolled_back',updated_at=? WHERE id=?", (now, cur.id))
                cur.status, cur.updated_at = "rolled_back", now
                return cur
            nrev = cur.revision + 1
            conn.execute("UPDATE expression_lessons SET scope_type=?,umo=?,kind=?,situation=?,guidance=?,examples_json=?,source_feedback_ids_json=?,confidence=?,revision=?,status='active',updated_at=? WHERE id=?", (rev["scope_type"], rev["umo"], rev["kind"], rev["situation"], rev["guidance"], rev["examples_json"], rev["source_feedback_ids_json"], float(rev["confidence"]), nrev, now, cur.id))
            self._insert_lesson_rev(conn, cur.id, nrev, rev["scope_type"], rev["umo"], rev["kind"], rev["situation"], rev["guidance"], rev["examples_json"], rev["source_feedback_ids_json"], float(rev["confidence"]), f"rollback to r{rev['revision']}", actor, now)
            return self._row_to_lesson(dict(conn.execute("SELECT * FROM expression_lessons WHERE id=?", (cur.id,)).fetchone()))

    def list_lesson_revisions(self, lesson_id: int) -> list[dict[str, Any]]:
        rows = self.store.fetchall("SELECT * FROM expression_lesson_revisions WHERE lesson_id=? ORDER BY revision ASC", (int(lesson_id),))
        out, prev = [], {}
        for r in rows:
            snap = {"scope_type": str(r["scope_type"]), "kind": str(r["kind"]), "situation": str(r["situation"]), "guidance": str(r["guidance"]), "confidence": float(r["confidence"])}
            out.append({"id": int(r["id"]), "lesson_id": int(r["lesson_id"]), "revision": int(r["revision"]), **snap, "umo": str(r["umo"]), "examples": self.store.loads_json(r["examples_json"], []), "source_feedback_ids": self.store.loads_json(r["source_feedback_ids_json"], []), "diff": {k: {"before": prev.get(k), "after": snap[k]} for k in snap if prev.get(k) != snap[k]}, "reason": str(r["reason"]), "actor": str(r["actor"]), "created_at": float(r["created_at"])})
            prev = snap
        out.reverse()
        return out

    def enforce_avoid_lesson_cap(self, umo: str = "", *, persona_id: str = "", max_avoid: int = 6) -> int:
        cap, now, archived = max(1, int(max_avoid)), time.time(), 0
        with self.store.transaction() as conn:
            for sc, sc_umo in ([("group", umo), ("persona_global", "")] if umo else [("persona_global", "")]):
                rows = conn.execute("SELECT id FROM expression_lessons WHERE status='active' AND kind='avoid' AND scope_type=? AND umo=? AND persona_id=? ORDER BY effectiveness_score DESC, confidence DESC, updated_at DESC, id DESC", (sc, sc_umo, persona_id)).fetchall()
                if excess := [int(r["id"]) for r in rows[cap:]]:
                    archived += int(conn.execute(f"UPDATE expression_lessons SET status='archived',updated_at=? WHERE id IN ({','.join('?' for _ in excess)})", (now, *excess)).rowcount or 0)
        return archived

    def delete_lesson(self, lesson_id: int) -> bool:
        return bool(self.store.execute("DELETE FROM expression_lessons WHERE id = ?", (int(lesson_id),)).rowcount)

    # ---- Stats & RL Export Queries ----------------------------------------

    def get_stats(self, umo: str = "", *, persona_id: str = "") -> dict[str, Any]:
        fb_w, fb_p = _build_where([], ((bool(umo), "umo=?", umo), (bool(persona_id), "(persona_id='' OR persona_id=?)", persona_id)))
        eff = "CASE WHEN human_verdict!='' THEN human_verdict ELSE verdict END"
        tm = (
            f"({eff}='negative' AND (tags_json LIKE '%不应插话%' OR tags_json LIKE '%误插话%' OR tags_json LIKE '%插话跑偏%' OR tags_json LIKE '%话题绕开%' "
            "OR (signal_type IN ('cold_room_ignored','topic_shift') AND emoji_reaction_bonus>=-0.05 AND tags_json NOT LIKE '%AI腔%' AND tags_json NOT LIKE '%客服腔%' "
            "AND tags_json NOT LIKE '%机械复读%' AND tags_json NOT LIKE '%空泛附和%' AND tags_json NOT LIKE '%说教%' AND tags_json NOT LIKE '%答非所问%' AND tags_json NOT LIKE '%OOC%')))"
        )
        row = self.store.fetchone(
            f"SELECT COUNT(*) AS total, SUM(CASE WHEN window_status='pending' THEN 1 ELSE 0 END) AS pending,"
            f"SUM(CASE WHEN window_status='evaluated' THEN 1 ELSE 0 END) AS evaluated, SUM(CASE WHEN window_status='failed' THEN 1 ELSE 0 END) AS failed,"
            f"SUM(CASE WHEN window_status='evaluated' AND {eff}='positive' THEN 1 ELSE 0 END) AS positive,"
            f"SUM(CASE WHEN window_status='evaluated' AND {eff}='neutral' THEN 1 ELSE 0 END) AS neutral,"
            f"SUM(CASE WHEN window_status='evaluated' AND {eff}='negative' THEN 1 ELSE 0 END) AS negative,"
            f"SUM(CASE WHEN window_status='evaluated' AND is_cold_room=1 THEN 1 ELSE 0 END) AS cold_room,"
            f"SUM(CASE WHEN window_status='evaluated' AND {tm} THEN 1 ELSE 0 END) AS timing_miss,"
            f"SUM(CASE WHEN human_verified=1 THEN 1 ELSE 0 END) AS human_verified, SUM(CASE WHEN emoji_reactions_json!='[]' THEN 1 ELSE 0 END) AS with_emoji,"
            f"SUM(CASE WHEN window_status='evaluated' AND rl_excluded=0 AND NOT {tm} AND {eff}='negative' AND (TRIM(human_rewrite)!='' OR TRIM(suggested_rewrite)!='') THEN 1 ELSE 0 END) AS rl_dpo_ready,"
            f"SUM(CASE WHEN window_status='evaluated' AND rl_excluded=0 AND NOT {tm} AND {eff} IN ('positive','negative') THEN 1 ELSE 0 END) AS rl_kto_ready,"
            f"SUM(CASE WHEN window_status='evaluated' AND rl_excluded=0 AND NOT {tm} AND ({eff}='positive' OR TRIM(human_rewrite)!='' OR ({eff}='negative' AND TRIM(suggested_rewrite)!='')) THEN 1 ELSE 0 END) AS rl_sft_ready,"
            f"SUM(CASE WHEN window_status='evaluated' AND rl_excluded=0 AND {tm} THEN 1 ELSE 0 END) AS rl_decision_ready "
            f"FROM utterance_feedback{f' WHERE {fb_w}' if fb_w else ''}", fb_p,
        ) or {}
        l_w, l_p = _build_where(["status='active'"], ((bool(umo), "((scope_type='group' AND umo=?) OR scope_type='persona_global')", umo), (bool(persona_id), "(persona_id='' OR persona_id=?)", persona_id)))
        lr = self.store.fetchone(f"SELECT SUM(CASE WHEN scope_type='group' THEN 1 ELSE 0 END) AS lg, SUM(CASE WHEN scope_type='persona_global' THEN 1 ELSE 0 END) AS lgl FROM expression_lessons WHERE {l_w}", l_p) or {}
        ev, pos, cold, tm_cnt, lg, lgl = int(row.get("evaluated") or 0), int(row.get("positive") or 0), int(row.get("cold_room") or 0), int(row.get("timing_miss") or 0), int(lr.get("lg") or 0), int(lr.get("lgl") or 0)
        return {
            "total": int(row.get("total") or 0), "pending": int(row.get("pending") or 0), "evaluated": ev, "failed": int(row.get("failed") or 0),
            "positive": pos, "neutral": int(row.get("neutral") or 0), "negative": int(row.get("negative") or 0), "cold_room": cold,
            "timing_miss": tm_cnt, "timing_miss_rate": round(tm_cnt / ev, 4) if ev else 0.0,
            "human_verified": int(row.get("human_verified") or 0), "with_emoji": int(row.get("with_emoji") or 0),
            "positive_rate": round(pos / ev, 4) if ev else 0.0, "cold_room_rate": round(cold / ev, 4) if ev else 0.0,
            "lessons_active": lg + lgl, "lessons_group": lg, "lessons_global": lgl,
            "rl_dpo_ready": int(row.get("rl_dpo_ready") or 0), "rl_kto_ready": int(row.get("rl_kto_ready") or 0),
            "rl_sft_ready": int(row.get("rl_sft_ready") or 0), "rl_decision_ready": int(row.get("rl_decision_ready") or 0),
        }

    def query_rl_records(
        self, *, umo: str = "", persona_id: str = "", min_confidence: float = 0.55, include_cold_room: bool = True,
        human_verified_only: bool = False, human_signal_only: bool = False, since_ts: float = 0.0, until_ts: float = 0.0, limit: int = 5000,
    ) -> list[UtteranceFeedback]:
        where, params = _build_where(
            ["window_status='evaluated'", "rl_excluded=0",
             "(target_member_id='' OR NOT EXISTS (SELECT 1 FROM privacy_hides ph WHERE ph.umo=utterance_feedback.umo AND ph.target_type='member' AND ph.target_id=utterance_feedback.target_member_id))"],
            ((bool(umo), "umo=?", umo), (bool(persona_id), "(persona_id='' OR persona_id=?)", persona_id),
             (float(min_confidence) > 0, "(human_verified=1 OR confidence>=?)", float(min_confidence)),
             (not include_cold_room, "is_cold_room=0", None), (human_verified_only, "human_verified=1", None),
             (human_signal_only, "(human_verified=1 OR emoji_reactions_json!='[]')", None),
             (float(since_ts) > 0, "replied_at>=?", float(since_ts)), (float(until_ts) > 0, "replied_at<=?", float(until_ts))),
        )
        rows = self.store.fetchall(f"SELECT * FROM utterance_feedback WHERE {where} ORDER BY replied_at ASC, id ASC LIMIT ?", (*params, max(1, min(int(limit), 20000))))
        return [self._row_to_feedback(r) for r in rows]
