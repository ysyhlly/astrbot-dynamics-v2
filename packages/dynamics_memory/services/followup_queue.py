"""Lightweight Natural Follow-Up Queue (`followup_cues`: group=purely reactive, private=ultra-low-freq proactive)."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from ..defaults import DEFAULT_CONFIG
from ..models import EvidenceTurn, MemoryRecord
from ..store import UnifiedMemoryStore
from .decision_context import compute_speaker_familiarity

logger = logging.getLogger("dynamics_memory.followup_queue")

CORE_OUTREACH_DISPATCH_PATH = "/api/dynamics/core/outreach/dispatch"
_PROACTIVE_SETTING_KEY = "followup_proactive_last_sent"

_MIN_DELAY_HOURS = 12.0
_MAX_TTL_HOURS = 72.0
_PRIVATE_COOLDOWN_HOURS = 72.0
_DAYTIME_START_HOUR = 9
_DAYTIME_END_HOUR = 22
_MAX_PENDING_PER_MEMBER = 2

_CUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("exam", re.compile(r"(?:考试|期末|期中|面试|答辩|笔试|考公|考研|四六级|雅思|托福|测验|体检|比赛)")),
    ("gacha", re.compile(r"(?:抽卡|十连|池子|保底|大保底|小保底|抽池|捞卡|出金|歪了|up池)", re.IGNORECASE)),
    ("game", re.compile(r"(?:开黑|排位|上分|打本|副本|联机|通关|冲分|打(?:游戏|尖塔|瓦|cs|lol|团)|新版本|发售)", re.IGNORECASE)),
    ("promise", re.compile(r"(?:答应|约定|说好|回头(?:给|发|看|写|做)|到时候(?:再|去|发|看)|改天(?:一起|去)|下次(?:带|一起))")),
)
_TIME_BOUND_RE = re.compile(
    r"(?:明天|明早|明晚|今晚|今天下午|今天晚上|后天|周末|周[一二三四五六日天]|下周|等会|待会|马上|过两天|这几天|准备去|打算去|要去|准备)"
)
_PRIVATE_UMO_RE = re.compile(r"(?:friendmessage|privatemessage|:private:|private_)", re.IGNORECASE)
_GROUP_UMO_RE = re.compile(r"(?:groupmessage|:group:|group_)", re.IGNORECASE)


def is_private_umo(umo: str, *, group_id: str = "", is_private: bool | None = None) -> bool:
    """Strictly determine whether a session is private chat (NEVER classify group chats as private)."""
    if is_private is not None:
        return bool(is_private)
    if str(group_id or "").strip():
        return False
    raw = str(umo or "").strip()
    if not raw:
        return False
    if _GROUP_UMO_RE.search(raw):
        return False
    return bool(_PRIVATE_UMO_RE.search(raw))


def _match_cue_category(text: str, *, atom_type: str = "") -> str:
    raw = str(text or "").strip()
    if not raw or len(raw) < 4:
        return ""
    for cat, pat in _CUE_PATTERNS:
        if pat.search(raw):
            return cat
    if atom_type == "planned" and _TIME_BOUND_RE.search(raw):
        return "event"
    return ""


def _build_cue_key(category: str, summary: str) -> str:
    norm = re.sub(r"[\s，。！？!?、；;：:\"'（）()\[\]【】]+", "", summary.casefold())
    digest = hashlib.sha1(f"{category}:{norm[:80]}".encode()).hexdigest()[:12]
    return f"{category}_{digest}"


class FollowupQueueService:
    """Manages `followup_cues` capture, reactive group injection, and ultra-low-frequency private proactive outreach."""

    def __init__(self, store: UnifiedMemoryStore, config: dict[str, Any] | None = None) -> None:
        self.store = store
        if config is not None:
            for k, v in DEFAULT_CONFIG.items():
                config.setdefault(k, v)
            self.config = config
        else:
            self.config = dict(DEFAULT_CONFIG)

    def _cfg_hours(self, key: str, default: float, *, low: float, high: float) -> float:
        raw = self.config.get(key, default)
        try:
            val = float(raw) if raw not in (None, "") else float(default)
        except (TypeError, ValueError):
            val = float(default)
        return max(low, min(high, val))

    def _is_hidden(self, umo: str, member_id: str) -> bool:
        return self.store.fetchone(
            "SELECT 1 FROM privacy_hides WHERE umo = ? AND target_type = 'member' AND target_id = ?",
            (umo, str(member_id)),
        ) is not None

    def enqueue_cue(
        self,
        *,
        umo: str,
        member_id: str,
        summary: str,
        category: str = "event",
        member_name: str = "",
        persona_id: str = "",
        is_private: bool | None = None,
        group_id: str = "",
        source_evidence_ids: Sequence[int] = (),
        delay_hours: float | None = None,
        ttl_hours: float | None = None,
        now: float | None = None,
    ) -> int:
        """Insert or dedup a low-noise time-bound followup cue with TTL clamped to 12-72h."""
        if self.config.get("followup_queue_enabled", True) is False:
            return 0
        mid = str(member_id or "").strip()
        clean_sum = str(summary or "").strip()[:140]
        if not umo or not mid or mid in {"bot", "system"} or not clean_sum:
            return 0
        if self._is_hidden(umo, mid):
            return 0

        ref_now = time.time() if now is None else float(now)
        min_d = self._cfg_hours("followup_min_delay_hours", _MIN_DELAY_HOURS, low=12.0, high=48.0)
        eff_delay = min_d if delay_hours is None else max(12.0, min(48.0, float(delay_hours)))
        max_ttl = self._cfg_hours("followup_ttl_hours", _MAX_TTL_HOURS, low=12.0, high=72.0)
        eff_ttl = max_ttl if ttl_hours is None else max(eff_delay, min(72.0, float(ttl_hours)))
        due_at = ref_now + eff_delay * 3600.0
        expires_at = ref_now + eff_ttl * 3600.0
        priv_flag = 1 if is_private_umo(umo, group_id=group_id, is_private=is_private) else 0
        cue_key = _build_cue_key(category or "event", clean_sum)
        ev_ids = [int(i) for i in dict.fromkeys(source_evidence_ids) if int(i) > 0][:10]

        with self.store.transaction() as conn:
            conn.execute("UPDATE followup_cues SET status = 'expired', updated_at = ? WHERE status = 'pending' AND expires_at < ?", (ref_now, ref_now))
            existing = conn.execute(
                "SELECT id FROM followup_cues WHERE umo = ? AND member_id = ? AND cue_key = ?",
                (umo, mid, cue_key),
            ).fetchone()
            if existing is not None:
                return int(existing["id"])
            # Keep pending queue low-noise per member (max 2 active pending cues)
            pending_rows = conn.execute(
                "SELECT id FROM followup_cues WHERE umo = ? AND member_id = ? AND status = 'pending' ORDER BY created_at DESC",
                (umo, mid),
            ).fetchall()
            if len(pending_rows) >= _MAX_PENDING_PER_MEMBER:
                drop_ids = [int(r["id"]) for r in pending_rows[_MAX_PENDING_PER_MEMBER - 1 :]]
                conn.execute(
                    f"UPDATE followup_cues SET status = 'superseded', updated_at = ? WHERE id IN ({','.join('?' for _ in drop_ids)})",
                    (ref_now, *drop_ids),
                )
            cur = conn.execute(
                """
                INSERT INTO followup_cues(
                    umo, persona_id, member_id, member_name, is_private, cue_key, category, summary,
                    source_evidence_ids_json, due_at, expires_at, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    umo, persona_id, mid, str(member_name or "").strip()[:80], priv_flag, cue_key,
                    str(category or "event")[:32], clean_sum, self.store.dumps_json(ev_ids),
                    due_at, expires_at, ref_now, ref_now,
                ),
            )
            return int(cur.lastrowid or 0)

    def capture_from_extraction(
        self,
        umo: str,
        turns: Sequence[EvidenceTurn],
        memories: Sequence[MemoryRecord],
        *,
        persona_id: str = "",
        now: float | None = None,
    ) -> int:
        """Capture low-noise time-bound cues from newly extracted planned/event memories & turns."""
        if self.config.get("followup_queue_enabled", True) is False or not umo:
            return 0
        turn_map = {t.id: t for t in turns if t.id > 0}
        group_id = next((t.group_id for t in turns if t.group_id), "")
        is_priv = any(bool((t.metadata or {}).get("is_private")) for t in turns) or None
        added = 0
        for mem in memories:
            cat = _match_cue_category(mem.content, atom_type=mem.atom_type)
            if not cat:
                continue
            if mem.atom_type != "planned" and not _TIME_BOUND_RE.search(mem.content):
                continue
            owner_turn = next(
                (turn_map[eid] for eid in mem.evidence_ids if eid in turn_map and turn_map[eid].role == "user"),
                None,
            )
            if owner_turn is None:
                continue
            cid = self.enqueue_cue(
                umo=umo,
                member_id=owner_turn.sender_id,
                member_name=owner_turn.sender_name,
                summary=mem.content,
                category=cat,
                persona_id=persona_id or mem.persona_id,
                is_private=is_priv,
                group_id=group_id,
                source_evidence_ids=mem.evidence_ids,
                now=now,
            )
            if cid > 0:
                added += 1
        return added

    def capture_from_impression(
        self,
        umo: str,
        member_id: str,
        member_name: str,
        materials: dict[str, Any],
        *,
        persona_id: str = "",
        now: float | None = None,
    ) -> int:
        """Optionally capture at most 1 fresh time-bound cue during impression refresh."""
        if self.config.get("followup_queue_enabled", True) is False or not umo or not member_id:
            return 0
        for raw in (*(materials.get("utterances") or ())[:4], *(materials.get("memories") or ())[:4]):
            txt = str(raw or "").strip()
            cat = _match_cue_category(txt)
            if cat and _TIME_BOUND_RE.search(txt):
                cid = self.enqueue_cue(
                    umo=umo,
                    member_id=member_id,
                    member_name=member_name,
                    summary=txt,
                    category=cat,
                    persona_id=persona_id,
                    now=now,
                )
                if cid > 0:
                    return 1
        return 0

    # ---- Group Chat (and Private Chat) Reactive Injection -----------------

    def build_reactive_followup_block(
        self,
        umo: str,
        member_id: str,
        *,
        persona_id: str = "",
        now: float | None = None,
    ) -> tuple[str, int]:
        """Purely reactive: ONLY when cue owner speaks within 12-72h and bot is replying, return at most 1 cue."""
        if self.config.get("followup_queue_enabled", True) is False or not umo or not member_id:
            return "", 0
        if self._is_hidden(umo, member_id):
            return "", 0
        ref_now = time.time() if now is None else float(now)
        self.store.execute(
            "UPDATE followup_cues SET status = 'expired', updated_at = ? WHERE umo = ? AND status = 'pending' AND expires_at < ?",
            (ref_now, umo, ref_now),
        )
        row = self.store.fetchone(
            """
            SELECT * FROM followup_cues
            WHERE umo = ? AND member_id = ? AND status = 'pending'
              AND due_at <= ? AND expires_at >= ?
              AND (? = '' OR persona_id = '' OR persona_id = ?)
            ORDER BY due_at ASC, id ASC
            LIMIT 1
            """,
            (umo, str(member_id), ref_now, ref_now, persona_id, persona_id),
        )
        if row is None:
            return "", 0
        cue_id = int(row["id"])
        summary = str(row["summary"] or "").strip()
        if not summary:
            return "", 0
        self.store.execute("UPDATE followup_cues SET injected_at = ?, updated_at = ? WHERE id = ?", (ref_now, ref_now, cue_id))
        block = f"可选轻量回访线索（仅当顺手且自然贴合当下对话时顺口一问，不要生硬打卡）：{summary}"
        return block, cue_id

    def mark_consumed(self, cue_id: int, *, now: float | None = None) -> bool:
        """Mark an injected follow-up cue as consumed after the bot reply is sent."""
        cid = int(cue_id or 0)
        if cid <= 0:
            return False
        ref_now = time.time() if now is None else float(now)
        cur = self.store.execute(
            "UPDATE followup_cues SET status = 'consumed', consumed_at = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
            (ref_now, ref_now, cid),
        )
        return bool(cur.rowcount)

    # ---- High-Familiarity Private Chat Ultra-Low-Frequency Proactive ------

    async def maybe_dispatch_private_proactive(
        self,
        handle: ExtensionHandle,
        *,
        umo: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Ultra-low-frequency proactive followup ONLY in high-familiarity private chats (NEVER group!)."""
        if (
            self.config.get("followup_queue_enabled", True) is False
            or self.config.get("followup_private_proactive_enabled", True) is False
        ):
            return {"dispatched": False, "reason": "disabled"}

        ref_now = time.time() if now is None else float(now)
        local_hour = datetime.fromtimestamp(ref_now).hour
        if not (_DAYTIME_START_HOUR <= local_hour < _DAYTIME_END_HOUR):
            return {"dispatched": False, "reason": "outside_daytime_hours"}

        if handle.panel.resolve_route("POST", CORE_OUTREACH_DISPATCH_PATH) is None:
            return {"dispatched": False, "reason": "outreach_unavailable"}

        cooldown_s = self._cfg_hours("followup_private_cooldown_hours", _PRIVATE_COOLDOWN_HOURS, low=72.0, high=720.0) * 3600.0

        def _pick_candidate() -> dict[str, Any] | None:
            self.store.execute(
                "UPDATE followup_cues SET status = 'expired', updated_at = ? WHERE status = 'pending' AND expires_at < ?",
                (ref_now, ref_now),
            )
            params: list[Any] = [ref_now, ref_now]
            u_sql = ""
            if umo:
                u_sql = " AND umo = ?"
                params.append(umo)
            rows = self.store.fetchall(
                f"""
                SELECT * FROM followup_cues
                WHERE is_private = 1 AND status = 'pending' AND due_at <= ? AND expires_at >= ?{u_sql}
                ORDER BY due_at ASC, id ASC
                LIMIT 10
                """,
                params,
            )
            last_sent_map = self.store.get_setting(_PROACTIVE_SETTING_KEY, {})
            if not isinstance(last_sent_map, dict):
                last_sent_map = {}
            for r in rows:
                c_umo, mid = str(r["umo"]), str(r["member_id"])
                if not is_private_umo(c_umo, is_private=None) and not bool(r["is_private"]):
                    continue
                if _GROUP_UMO_RE.search(c_umo):
                    continue
                if self._is_hidden(c_umo, mid):
                    continue
                last_ts = float(last_sent_map.get(c_umo) or 0.0)
                if last_ts > 0 and (ref_now - last_ts) < cooldown_s:
                    continue
                fam = compute_speaker_familiarity(self.store, c_umo, mid, persona_id=str(r["persona_id"] or ""))
                if fam["level"] != "high":
                    continue
                return {
                    "id": int(r["id"]),
                    "umo": c_umo,
                    "persona_id": str(r["persona_id"] or ""),
                    "member_id": mid,
                    "member_name": str(r["member_name"] or ""),
                    "category": str(r["category"] or "event"),
                    "summary": str(r["summary"] or "").strip(),
                    "familiarity": fam,
                }
            return None

        cand = await self.store.arun(_pick_candidate)
        if cand is None:
            return {"dispatched": False, "reason": "no_eligible_private_cue"}

        text = f"想起你之前提过的事：{cand['summary']}，后来怎么样啦？"
        try:
            dispatch_res = await handle.panel.dispatch(
                "POST",
                CORE_OUTREACH_DISPATCH_PATH,
                body={
                    "umo": cand["umo"],
                    "group_id": "",
                    "persona_id": cand["persona_id"],
                    "text": text,
                    "reason": f"memory_followup:{cand['category']}",
                },
            )
        except Exception as exc:
            logger.debug("Private followup outreach failed cleanly (fail-open): %s", exc)
            return {"dispatched": False, "reason": "outreach_error", "error": str(exc)[:200]}

        sent = bool(dispatch_res.get("sent")) if isinstance(dispatch_res, dict) else False
        if sent:
            def _mark_sent() -> None:
                self.mark_consumed(cand["id"], now=ref_now)
                last_map = self.store.get_setting(_PROACTIVE_SETTING_KEY, {})
                if not isinstance(last_map, dict):
                    last_map = {}
                last_map[cand["umo"]] = ref_now
                self.store.set_setting(_PROACTIVE_SETTING_KEY, last_map)

            await self.store.arun(_mark_sent)
            return {"dispatched": True, "cue_id": cand["id"], "umo": cand["umo"], "dispatch_result": dispatch_res}
        return {"dispatched": False, "reason": "outreach_blocked", "cue_id": cand["id"], "dispatch_result": dispatch_res}
