"""Core Member Impression service: anti-noise distillation, steady evolution, mention resolution, and injection."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from ..defaults import DEFAULT_CONFIG, DEFAULT_STOPWORDS, IMPRESSION_SYSTEM_PROMPT, IMPRESSION_TRAIT_KEY
from ..models import LearningTrait
from ..store import UnifiedMemoryStore
from .learning import (
    LearningService,
    PersonaRedlineError,
    _clip,
    _format_member_trait_line,
    format_impression_compact,
    validate_persona_redlines,
)
from .speaker_recall import detect_speaker_recall_intent, resolve_recall_umos, resolve_speaker_identities
from .text_utils import build_fts_query, has_substantive_signal, jargon_matches, parse_json_object, scoring_excerpt

logger = logging.getLogger("dynamics_memory.impression")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CROWD_CUES = ("群里", "大家", "众人", "群友们", "讨论起", "聊起", "话题", "全员", "集体", "热议", "刷屏", "大讨论")
_MENTION_STOP = frozenset({
    "bot", "assistant", "system", "admin", "user", "unknown", "none", "null", "all", "everyone",
    "管理员", "群主", "群友", "大家", "各位", "有人", "没人", "朋友", "大佬", "萌新", "自己", "别人", "人家",
    "老师", "同学", "兄弟", "姐妹", "宝宝", "宝贝", "老婆", "老公", "小姐", "先生", "前辈", "后辈", "孩子",
    "人类", "今天", "昨天", "明天", "现在", "以前", "之后",
})
_ATOM_PRIORITY = {"relational": 3.2, "preference": 3.0, "factual": 2.4, "episodic": 1.0, "unknown": 0.7, "planned": 0.4}
_IMPRESSION_CHAT_TIMEOUT_S = 40.0


def _cfg_num(cfg: dict[str, Any], key: str, default: float, *, as_int: bool = False) -> Any:
    raw = cfg.get(key)
    try:
        val = float(default) if (raw is None or raw == "") else float(raw)
    except (TypeError, ValueError):
        val = float(default)
    return int(val) if as_int else val


def _loads_list(raw: Any, *, as_int: bool = False) -> list[Any]:
    try:
        data = json.loads(raw or "[]")
        if not isinstance(data, list):
            return []
        return [int(i) for i in data if int(i) > 0] if as_int else [str(x).strip() for x in data if str(x).strip()]
    except Exception:
        return []


def _is_valid_mention_alias(alias: str, exclude_cf: set[str]) -> bool:
    clean = str(alias or "").strip()
    if not clean or clean.casefold() in exclude_cf or clean.casefold() in _MENTION_STOP or clean.casefold() in DEFAULT_STOPWORDS:
        return False
    if clean.isdigit():
        return len(clean) >= 6
    return len(clean) >= 2 if _CJK_RE.search(clean) else len("".join(c for c in clean if c.isalnum())) >= 3


def _collect_bot_stop_names(store: UnifiedMemoryStore, umos: Sequence[str], persona_id: str) -> set[str]:
    stops: set[str] = {persona_id.strip().casefold()} if persona_id else set()
    for u in umos:
        prefix = str(u).split(":", 1)[0].strip()
        if prefix:
            stops.add(prefix.casefold())
            if _CJK_RE.search(prefix) and len(prefix) >= 4:
                stops.add(prefix[-2:].casefold())
    if umos:
        umo_sql, umo_params = store._umo_clause(umos)
        if umo_params:
            rows = store.fetchall(f"SELECT DISTINCT sender_name FROM evidence WHERE {umo_sql} AND role = 'assistant' LIMIT 20", umo_params)
            stops.update(str(r["sender_name"]).strip().casefold() for r in rows if str(r.get("sender_name") or "").strip())
    return stops


def _score_member_memory(
    row: dict[str, Any], *, name_idents: list[str], ident_cf_set: set[str], member_ev_ids: set[int]
) -> tuple[float, str, list[int]] | None:
    """Score memory for personal impression relevance; return None to filter crowd-recap bystander logs."""
    content = str(row.get("content") or "").strip()
    if not content:
        return None
    entities, ev_ids = _loads_list(row.get("entities_json")), _loads_list(row.get("evidence_ids_json"), as_int=True)
    content_cf = content.casefold()
    by_ev = bool(member_ev_ids and (set(ev_ids) & member_ev_ids))
    in_entities = any(e.casefold() in ident_cf_set for e in entities)
    mentions = sum(content_cf.count(nm.casefold()) for nm in name_idents)
    if not by_ev and not in_entities and mentions == 0:
        return None

    atom_type = str(row.get("atom_type") or "unknown").strip().lower()
    crowd_hits = sum(1 for cue in _CROWD_CUES if cue in content)
    is_lead = any(nm.casefold() in content[:45].casefold() for nm in name_idents)
    if (len(content) >= 280 and mentions <= 1 and not is_lead and (not by_ev or crowd_hits >= 2)) or (
        atom_type == "episodic" and len(content) >= 240 and crowd_hits >= 2 and mentions <= 1 and not is_lead
    ):
        return None

    score = (
        _ATOM_PRIORITY.get(atom_type, 0.7) + float(row.get("importance") or 0.5)
        + (1.2 if is_lead else 0.0) + (0.8 if in_entities else 0.0) + (0.7 if by_ev else 0.0)
        + min(1.2, mentions * 0.4) - 0.5 * crowd_hits
        + (0.6 if len(content) <= 140 else (-0.8 if len(content) >= 260 else 0.0))
    )
    excerpt = scoring_excerpt(" ".join(name_idents[:3]), content, target_chars=180) if (len(content) > 200 and name_idents) else _clip(content, 200)
    return score, excerpt, ev_ids


def _refresh_result(
    ok: bool, status: str, reason: str, umo: str, member_id: str, member_name: str,
    *, trait: dict[str, Any] | None = None, value: dict[str, Any] | None = None,
    materials_summary: dict[str, Any] | None = None, error: str = "",
) -> dict[str, Any]:
    return {
        "ok": ok, "status": status, "reason": reason, "umo": umo, "member_id": member_id,
        "member_name": member_name, "trait": trait, "value": value,
        "materials_summary": materials_summary or {}, "error": error,
    }


class ImpressionService:
    """Distills, evolves, resolves, and projects per-member core impression cards via learning_traits."""

    def __init__(
        self, store: UnifiedMemoryStore, learning: LearningService, handle: ExtensionHandle | None = None,
        config: dict[str, Any] | None = None, *, llm_chat: Callable[..., Awaitable[str]] | None = None,
        followup_queue: Any = None,
    ) -> None:
        self.store, self.learning, self.handle, self._llm_chat = store, learning, handle, llm_chat
        self.followup_queue = followup_queue
        if config is not None:
            for k, v in DEFAULT_CONFIG.items():
                config.setdefault(k, v)
            self.config = config
        else:
            self.config = dict(DEFAULT_CONFIG)

    # ---- Reading & Scope Resolution ---------------------------------------

    def _is_member_hidden(self, umo: str, member_id: str) -> bool:
        return self.store.fetchone(
            "SELECT 1 FROM privacy_hides WHERE umo = ? AND target_type = 'member' AND target_id = ?", (umo, str(member_id))
        ) is not None

    def _find_impression_in_umo(
        self, umo: str, member_id: str, *, persona_id: str = "", include_inactive: bool = False
    ) -> LearningTrait | None:
        traits = self.store.list_traits(umo, persona_id=persona_id, member_id=str(member_id), category="impression", status="all" if include_inactive else "active")
        return next((t for t in traits if t.trait_key == IMPRESSION_TRAIT_KEY), traits[0] if traits else None)

    def get_member_impression(
        self, umo: str, member_id: str, *, persona_id: str = "", include_hidden: bool = False,
        config: dict[str, Any] | None = None,
    ) -> LearningTrait | None:
        """Fetch active impression respecting group isolation, authorized private sharing, and privacy hides."""
        mid = str(member_id or "").strip()
        if not umo or not mid or (not include_hidden and self._is_member_hidden(umo, mid)):
            return None
        cfg = config if config is not None else self.config
        for u in resolve_recall_umos(umo, persona_id=persona_id, config=cfg):
            if not include_hidden and u != umo and self._is_member_hidden(u, mid):
                continue
            if (found := self._find_impression_in_umo(u, mid, persona_id=persona_id)) is not None:
                return found
        return None

    # ---- Eligibility & Incremental Evolution ------------------------------

    def _member_stats(self, umo: str, member_id: str) -> dict[str, Any]:
        sm = self.store.fetchone("SELECT member_name, message_count, last_seen FROM social_members WHERE umo = ? AND member_id = ?", (umo, member_id))
        ev = self.store.fetchone(
            "SELECT COUNT(*) AS cnt, MAX(timestamp) AS last_ts, "
            "(SELECT sender_name FROM evidence WHERE umo = ? AND sender_id = ? AND role = 'user' AND hidden = 0 "
            " AND sender_name != '' ORDER BY timestamp DESC LIMIT 1) AS last_name "
            "FROM evidence WHERE umo = ? AND sender_id = ? AND role = 'user' AND hidden = 0",
            (umo, member_id, umo, member_id),
        )
        sm_msgs, sm_last = (int(sm["message_count"] or 0), float(sm["last_seen"] or 0.0)) if sm else (0, 0.0)
        ev_cnt, ev_last = (int(ev["cnt"] or 0), float(ev["last_ts"] or 0.0)) if ev else (0, 0.0)
        name = (str(sm["member_name"] or "").strip() if sm else "") or (str(ev["last_name"] or "").strip() if ev else "")
        return {"member_name": name or member_id, "message_count": max(sm_msgs, ev_cnt), "social_msg_count": sm_msgs, "evidence_count": ev_cnt, "last_seen": max(sm_last, ev_last)}

    def _fetch_member_candidate_memories(
        self, umo: str, identities: Sequence[str], member_ev_ids: set[int], *, persona_id: str = "", limit: int = 160
    ) -> list[dict[str, Any]]:
        """Targeted member memory fetch via FTS5 + SQL LIKE + evidence linkage (no full-group top-N truncation)."""
        by_id: dict[int, dict[str, Any]] = {}
        tok = str(self.config.get("tokenizer", "builtin"))
        clean_idents = [str(x).strip() for x in dict.fromkeys(identities) if str(x).strip()]
        if fts_q := (build_fts_query(" ".join(clean_idents[:8]), tokenizer=tok, max_terms=16) if clean_idents else ""):
            for rec, _ in self.store.search_memories_fts([umo], fts_q, persona_id=persona_id, limit=limit):
                by_id[rec.id] = {
                    "id": rec.id, "atom_type": rec.atom_type, "content": rec.content,
                    "entities_json": json.dumps(rec.entities, ensure_ascii=False),
                    "evidence_ids_json": json.dumps(rec.evidence_ids), "importance": rec.importance, "created_at": rec.created_at,
                }
        p_sql = " AND (persona_id = '' OR persona_id = ?)" if persona_id else ""
        hidden_ev_ids = {int(r["id"]) for r in self.store.fetchall("SELECT id FROM evidence WHERE umo = ? AND hidden = 1", (umo,))}
        base_where = f"SELECT id, atom_type, content, entities_json, evidence_ids_json, importance, created_at FROM memories WHERE umo = ? AND status = 'active'{p_sql}"
        base_p: list[Any] = [umo, *([persona_id] if persona_id else [])]

        def _add_row(r: dict[str, Any]) -> None:
            mid_int = int(r["id"])
            if mid_int not in by_id and not (hidden_ev_ids and (set(_loads_list(r.get("evidence_ids_json"), as_int=True)) & hidden_ev_ids)):
                by_id[mid_int] = r

        if like_terms := [x for x in clean_idents if len(x) >= 2][:6]:
            or_sql = " OR ".join("(content LIKE ? OR entities_json LIKE ?)" for _ in like_terms)
            lp = [*base_p, *(v for term in like_terms for v in (f"%{term}%", f"%{term}%"))]
            for order_sql, sub_lim in (("created_at DESC", max(40, limit // 2)), ("created_at ASC", max(30, limit // 3))):
                for r in self.store.fetchall(f"{base_where} AND ({or_sql}) ORDER BY {order_sql} LIMIT ?", (*lp, sub_lim)):
                    _add_row(r)
        if member_ev_ids:
            ev_sample = sorted(member_ev_ids, reverse=True)[:60]
            ph = ",".join("?" for _ in ev_sample)
            ev_sql = f"{base_where} AND EXISTS (SELECT 1 FROM json_each(memories.evidence_ids_json) je WHERE CAST(je.value AS INTEGER) IN ({ph})) ORDER BY created_at DESC LIMIT ?"
            for r in self.store.fetchall(ev_sql, (*base_p, *ev_sample, max(30, limit // 2))):
                _add_row(r)
        return list(by_id.values())

    def _count_member_interactions(self, umo: str, member_id: str, member_name: str, *, persona_id: str = "") -> int:
        idents = resolve_speaker_identities(self.store, [umo], sender_id=member_id, sender_name=member_name, config=self.config, max_identities=6)
        u_rows = self.store.fetchall(
            "SELECT id, text, timestamp FROM evidence WHERE umo = ? AND sender_id = ? AND role = 'user' AND hidden = 0 ORDER BY timestamp DESC LIMIT 80",
            (umo, member_id),
        )
        ev_ids = {int(r["id"]) for r in u_rows}
        mem_hits = len(self._fetch_member_candidate_memories(umo, idents, ev_ids, persona_id=persona_id, limit=30))
        bot_stops = _collect_bot_stop_names(self.store, [umo], persona_id)
        a_ts = [float(r["timestamp"]) for r in self.store.fetchall("SELECT timestamp FROM evidence WHERE umo = ? AND role = 'assistant' AND hidden = 0 ORDER BY timestamp DESC LIMIT 120", (umo,))]
        bot_hits = sum(
            1 for ur in u_rows[:40]
            if any(b and len(b) >= 2 and b in str(ur["text"] or "").casefold() for b in bot_stops)
            or any(abs(at - float(ur["timestamp"])) <= 180.0 for at in a_ts)
        )
        return mem_hits + bot_hits

    def check_member_eligibility(
        self, umo: str, member_id: str, *, persona_id: str = "", min_messages: int | None = None,
        min_interactions: int | None = None, now: float | None = None,
    ) -> dict[str, Any]:
        """Evaluate whether a member qualifies for impression creation or incremental steady refresh."""
        mid, ref_now = str(member_id or "").strip(), (time.time() if now is None else float(now))
        req_msgs = _cfg_num(self.config, "impression_min_messages", 20, as_int=True) if min_messages is None else max(0, int(min_messages))
        req_ints = _cfg_num(self.config, "impression_min_interactions", 3, as_int=True) if min_interactions is None else max(0, int(min_interactions))
        stats, existing = self._member_stats(umo, mid), self._find_impression_in_umo(umo, mid, persona_id=persona_id)
        if self._is_member_hidden(umo, mid):
            return {"eligible": False, "needs_create": False, "needs_refresh": False, "reason": "hidden", "hidden": True, "has_impression": existing is not None, "interaction_count": 0, "delta_msgs": 0, "last_refresh": 0.0, **stats}
        inter_cnt = self._count_member_interactions(umo, mid, stats["member_name"], persona_id=persona_id) if stats["message_count"] < req_msgs else 0
        eligible = (stats["message_count"] >= req_msgs) or (inter_cnt >= req_ints)
        if existing is None:
            return {"eligible": eligible, "needs_create": eligible, "needs_refresh": eligible, "reason": "eligible_new" if eligible else "below_threshold", "hidden": False, "has_impression": False, "interaction_count": inter_cnt, "delta_msgs": stats["message_count"], "last_refresh": 0.0, **stats}

        val = existing.value if isinstance(existing.value, dict) else {}
        last_refresh = float(val.get("updated_at") or existing.updated_at or 0.0)
        last_msg = int(val.get("last_msg_count_at_refresh", val.get("source_msg_count", 0)) or 0)
        delta = max(0, stats["message_count"] - last_msg, stats["evidence_count"] - int(val.get("evidence_count", 0) or 0))
        elapsed_s = max(0.0, ref_now - last_refresh)
        min_delta = _cfg_num(self.config, "impression_refresh_min_delta_msgs", 15, as_int=True)
        cooldown_s = _cfg_num(self.config, "impression_refresh_cooldown_hours", 24.0) * 3600.0
        stale_s = _cfg_num(self.config, "impression_refresh_stale_days", 7.0) * 86400.0
        has_new = (delta >= 1) or (stats["last_seen"] > last_refresh + 1.0)
        if not eligible:
            needs_refresh, reason = False, "below_threshold"
        elif delta >= min_delta and elapsed_s >= cooldown_s:
            needs_refresh, reason = True, "delta_refresh"
        elif elapsed_s >= stale_s and has_new:
            needs_refresh, reason = True, "stale_refresh"
        else:
            needs_refresh, reason = False, "up_to_date"
        return {"eligible": eligible, "needs_create": False, "needs_refresh": needs_refresh, "reason": reason, "hidden": False, "has_impression": True, "interaction_count": inter_cnt, "delta_msgs": delta, "last_refresh": last_refresh, **stats}

    def find_members_needing_refresh(
        self, umo: str = "", *, persona_id: str = "", limit: int = 10, min_messages: int | None = None,
        recent_days: float | None = None, only_missing: bool = False, now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Discover eligible members needing initial build or incremental refresh (idle tick & cold-start)."""
        ref_now, lim = (time.time() if now is None else float(now)), max(1, int(limit))
        cutoff = (ref_now - float(recent_days) * 86400.0) if (recent_days is not None and float(recent_days) > 0) else 0.0
        sm_w, ev_w = ("umo = ?" if umo else "1 = 1"), ("umo = ? AND role = 'user' AND hidden = 0" if umo else "role = 'user' AND hidden = 0")
        rows = self.store.fetchall(
            f"""
            WITH combined AS (
                SELECT umo, member_id, member_name, message_count AS msg_cnt, last_seen FROM social_members WHERE {sm_w}
                UNION ALL
                SELECT umo, sender_id AS member_id, MAX(sender_name) AS member_name, COUNT(*) AS msg_cnt, MAX(timestamp) AS last_seen
                FROM evidence WHERE {ev_w} GROUP BY umo, sender_id
            ),
            agg AS (
                SELECT umo, member_id, MAX(CASE WHEN member_name != '' THEN member_name ELSE NULL END) AS member_name,
                       MAX(msg_cnt) AS msg_cnt, MAX(last_seen) AS last_seen
                FROM combined WHERE member_id NOT IN ('', 'bot', 'system') GROUP BY umo, member_id
            )
            SELECT a.* FROM agg a
            LEFT JOIN privacy_hides ph ON ph.umo = a.umo AND ph.target_type = 'member' AND ph.target_id = a.member_id
            WHERE ph.target_id IS NULL AND (? <= 0 OR a.last_seen >= ?)
            ORDER BY a.msg_cnt DESC, a.last_seen DESC LIMIT ?
            """,
            (*((umo, umo) if umo else ()), cutoff, cutoff, max(lim * 8, 80)),
        )
        missing_out, refresh_out = [], []
        for r in rows:
            u, mid = str(r["umo"]), str(r["member_id"])
            elig = self.check_member_eligibility(u, mid, persona_id=persona_id, min_messages=min_messages, now=ref_now)
            if not elig["eligible"] or not elig["needs_refresh"]:
                continue
            item = {"umo": u, "member_id": mid, **elig}
            if elig["needs_create"]:
                missing_out.append(item)
            elif not only_missing:
                refresh_out.append(item)
            if len(missing_out) >= lim and (only_missing or len(missing_out) + len(refresh_out) >= lim * 2):
                break
        return (missing_out + refresh_out)[:lim]

    # ---- Material Gathering & Prompt Building -----------------------------

    def collect_member_materials(
        self, umo: str, member_id: str, *, persona_id: str = "", member_name: str = ""
    ) -> dict[str, Any]:
        """Collect compact, anti-crowd-recap materials for a single member inside one UMO."""
        mid = str(member_id or "").strip()
        stats = self._member_stats(umo, mid)
        eff_name = str(member_name or "").strip() or stats["member_name"]
        identities = resolve_speaker_identities(self.store, [umo], sender_id=mid, sender_name=eff_name, config=self.config, max_identities=8)
        existing = self._find_impression_in_umo(umo, mid, persona_id=persona_id)
        if existing and isinstance(existing.value, dict):
            seen_i = {x.casefold() for x in identities}
            for al in existing.value.get("aliases") or ():
                if (s := str(al).strip()) and s.casefold() not in seen_i:
                    seen_i.add(s.casefold())
                    identities.append(s)
        name_idents = [x for x in identities if x != mid and len(x) >= 2] or ([eff_name] if eff_name else [])
        ident_cf_set = {x.casefold() for x in identities if x}

        u_turns = self.store.fetchall(
            "SELECT id, text, timestamp FROM evidence WHERE umo = ? AND sender_id = ? AND role = 'user' AND hidden = 0 ORDER BY timestamp DESC LIMIT 120",
            (umo, mid),
        )
        member_ev_ids = {int(r["id"]) for r in u_turns}
        a_turns = self.store.fetchall(
            "SELECT text, timestamp FROM evidence WHERE umo = ? AND role = 'assistant' AND hidden = 0 ORDER BY timestamp DESC LIMIT 200", (umo,)
        )
        bot_stops = _collect_bot_stop_names(self.store, [umo], persona_id)
        interactions, utterances, sample_ev_ids, seen_utt = [], [], [], set()
        for ur in u_turns:
            txt = _clip(str(ur["text"] or ""), 110)
            if not txt or len(txt) < 2 or not has_substantive_signal([{"text": txt, "sender_id": mid}]):
                continue
            eid, ts = int(ur["id"]), float(ur["timestamp"])
            reply_bot = next((str(a["text"]) for a in a_turns if 0.0 <= float(a["timestamp"]) - ts <= 180.0), "")
            if (reply_bot or any(b and len(b) >= 2 and b in txt.casefold() for b in bot_stops)) and len(interactions) < 8:
                interactions.append(f"群友: {txt}" + (f" -> Bot回复: {_clip(reply_bot, 90)}" if reply_bot else ""))
                sample_ev_ids.append(eid)
            elif len(utterances) < 12 and txt.casefold() not in seen_utt:
                seen_utt.add(txt.casefold())
                utterances.append(txt)
                sample_ev_ids.append(eid)

        mem_rows = self._fetch_member_candidate_memories(umo, identities, member_ev_ids, persona_id=persona_id, limit=180)
        scored_mems = [
            (res[0], float(r["created_at"] or 0.0), str(r["atom_type"]), res[1], res[2])
            for r in mem_rows
            if (res := _score_member_memory(r, name_idents=name_idents, ident_cf_set=ident_cf_set, member_ev_ids=member_ev_ids)) is not None
        ]
        scored_mems.sort(key=lambda x: (-x[0], -x[1]))
        chosen_mems, seen_mem, old_cutoff = [], set(), time.time() - 14.0 * 86400.0
        for _, _, atype, ex, m_eids in scored_mems:
            if len(chosen_mems) >= 10:
                break
            if ex.casefold() not in seen_mem:
                seen_mem.add(ex.casefold())
                chosen_mems.append(f"[{atype}] {ex}")
                sample_ev_ids.extend(m_eids[:2])
        for _, cts, atype, ex, m_eids in scored_mems:
            if len(chosen_mems) >= 14:
                break
            if 0 < cts < old_cutoff and ex.casefold() not in seen_mem:
                seen_mem.add(ex.casefold())
                chosen_mems.append(f"[{atype}·历史] {ex}")
                sample_ev_ids.extend(m_eids[:2])

        trait_lines = [line for t in self.store.list_traits(umo, persona_id=persona_id, member_id=mid, status="active") if t.category != "impression" and (line := _format_member_trait_line(t))][:8]
        rel_lines = [
            f"与 {r['member_b_name'] if r['member_a'] == mid else r['member_a_name']}（{r['intimacy_level']}·{r['tone']}，互动{r['hits']}次）"
            for r in (self.store.relations.paginate_relations(umo, member_id=mid, limit=3, offset=0).get("items") or ())
        ]
        aliases = [x for x in identities if x != mid and x.casefold() != eff_name.casefold()][:6]
        return {
            "umo": umo, "member_id": mid, "member_name": eff_name, "aliases": aliases, "stats": stats,
            "memories": chosen_mems, "interactions": interactions, "utterances": utterances,
            "traits": trait_lines, "relations": rel_lines,
            "evidence_ids": list(dict.fromkeys(i for i in sample_ev_ids if i > 0))[:20],
        }

    def build_impression_prompt(
        self, materials: dict[str, Any], *, existing: LearningTrait | None = None
    ) -> tuple[str, str]:
        """Build (system_prompt, user_prompt) with bounded compact context and optional old-card anchor."""
        stats = materials.get("stats") or {}
        parts = [
            f"目标群友：{materials['member_name']}（ID: {materials['member_id']}）",
            f"已知昵称/别名：{'、'.join(materials.get('aliases') or []) or '无'}",
            f"本群活跃度：累计发言约 {stats.get('message_count', 0)} 条，存档样本 {stats.get('evidence_count', 0)} 条",
        ]
        if existing is not None and isinstance(existing.value, dict) and (old_card := format_impression_compact(existing, title=materials["member_name"])):
            parts.append("【已有核心印象卡（请以此为主干，仅按新增稳定证据微调补充，勿被单次玩笑洗掉长期印象）】\n" + old_card)
        if materials.get("traits"):
            parts.append("【已有成员画像/好感与习惯特征】\n" + "\n".join(materials["traits"][:8]))
        if materials.get("memories"):
            parts.append("【已筛选个人相关记忆（已过滤大杂烩，仍请忽略无关群大事）】\n" + "\n".join(f"- {m}" for m in materials["memories"][:14]))
        if materials.get("interactions"):
            parts.append("【与 Bot 的典型互动片段】\n" + "\n".join(f"- {s}" for s in materials["interactions"][:8]))
        if materials.get("utterances"):
            parts.append("【代表性发言样本（感受语气、习惯与关注点）】\n" + "\n".join(f"- {u}" for u in materials["utterances"][:12]))
        if materials.get("relations"):
            parts.append("【群内常见互动圈】" + "；".join(materials["relations"][:3]))
        parts.append("请严格按系统提示输出单行紧凑 JSON。")
        return IMPRESSION_SYSTEM_PROMPT, "\n\n".join(parts)[:4200]

    def save_impression(
        self, umo: str, member_id: str, value: dict[str, Any], *, persona_id: str = "",
        evidence_ids: list[int] | None = None, reason: str = "impression_refresh", actor: str = "system",
    ) -> LearningTrait:
        """Validate persona redlines and persist impression card (short transaction + revision history)."""
        mid = str(member_id or "").strip()
        if not umo or not mid:
            raise ValueError("'umo' and 'member_id' are required.")
        checked = validate_persona_redlines("impression", IMPRESSION_TRAIT_KEY, value, extra_forbidden=self.learning._extra_forbidden())
        checked.setdefault("updated_at", time.time())
        existing = self._find_impression_in_umo(umo, mid, persona_id=persona_id, include_inactive=True)
        eff_persona = existing.persona_id if existing is not None else persona_id
        trait = LearningTrait(
            umo=umo, persona_id=eff_persona, member_id=mid, category="impression", trait_key=IMPRESSION_TRAIT_KEY,
            value=checked, evidence_ids=[int(i) for i in dict.fromkeys(evidence_ids or []) if int(i) > 0][:20],
        )
        saved, _ = self.store.upsert_trait(trait, reason=reason, actor=actor)
        return saved

    async def _invoke_llm(
        self, umo: str, system_prompt: str, user_prompt: str, *, llm_chat: Callable[..., Awaitable[str]] | None = None
    ) -> str:
        if (fn := llm_chat or self._llm_chat) is not None:
            return str(await fn(user_prompt, system=system_prompt) or "")
        if self.handle is None:
            raise RuntimeError("No ExtensionHandle or llm_chat callback configured for ImpressionService.")
        llm_pid = str(self.config.get("provider_settings_background_llm_provider_id") or self.config.get("learning_analysis_provider") or self.config.get("provider_settings_llm_provider_id") or "").strip()
        return str(await self.handle.llm.chat(user_prompt, system=system_prompt, provider_id=llm_pid, timeout=_IMPRESSION_CHAT_TIMEOUT_S, umo=umo) or "")

    async def refresh_member_impression(
        self, umo: str, member_id: str, *, persona_id: str = "", member_name: str = "",
        force: bool = False, dry_run: bool = False, reason: str = "", actor: str = "system",
        llm_chat: Callable[..., Awaitable[str]] | None = None,
    ) -> dict[str, Any]:
        """Build or incrementally evolve a member's core impression card."""
        mid = str(member_id or "").strip()
        elig = await self.store.arun(lambda: self.check_member_eligibility(umo, mid, persona_id=persona_id))
        if elig["hidden"]:
            return _refresh_result(False, "skipped", "hidden", umo, mid, elig["member_name"])
        if not force and not elig["needs_refresh"]:
            return _refresh_result(True, "skipped", elig["reason"], umo, mid, elig["member_name"])

        existing = await self.store.arun(lambda: self._find_impression_in_umo(umo, mid, persona_id=persona_id))
        materials = await self.store.arun(lambda: self.collect_member_materials(umo, mid, persona_id=persona_id, member_name=member_name))
        mat_sum = {k: len(materials[k]) for k in ("memories", "interactions", "utterances", "traits")} | {"message_count": materials["stats"]["message_count"]}
        if not (materials["memories"] or materials["interactions"] or materials["utterances"] or materials["traits"]):
            return _refresh_result(True, "skipped", "no_materials", umo, mid, materials["member_name"], materials_summary=mat_sum)

        sys_prompt, user_prompt = self.build_impression_prompt(materials, existing=existing)
        if dry_run:
            return _refresh_result(True, "dry_run", "dry_run", umo, mid, materials["member_name"], trait=existing.to_dict() if existing else None, materials_summary=mat_sum)

        try:
            parsed = parse_json_object(await self._invoke_llm(umo, sys_prompt, user_prompt, llm_chat=llm_chat))
            if isinstance(parsed.get("highlights"), list):
                parsed["highlights"] = parsed["highlights"][:5]
            raw_al = parsed.get("aliases") if isinstance(parsed.get("aliases"), list) else []
            payload = {
                "highlights": parsed.get("highlights"), "summary": parsed.get("summary"),
                "aliases": list(dict.fromkeys([*(str(a).strip() for a in raw_al if str(a).strip()), *materials["aliases"]]))[:6],
                "member_name": materials["member_name"], "evidence_count": materials["stats"]["evidence_count"],
                "source_msg_count": materials["stats"]["message_count"],
                "last_msg_count_at_refresh": materials["stats"]["message_count"], "updated_at": time.time(),
            }
            eff_reason = reason or ("impression_evolve" if existing else "impression_init")
            saved = await self.store.arun(
                lambda: self.save_impression(umo, mid, payload, persona_id=persona_id, evidence_ids=materials["evidence_ids"], reason=eff_reason, actor=actor)
            )
            if self.followup_queue is not None:
                await self.store.arun(
                    lambda: self.followup_queue.capture_from_impression(umo, mid, materials["member_name"], materials, persona_id=persona_id)
                )
            return _refresh_result(True, "updated" if existing else "created", eff_reason, umo, mid, materials["member_name"], trait=saved.to_dict(), value=saved.value, materials_summary=mat_sum)
        except (PersonaRedlineError, ValueError, RuntimeError, Exception) as exc:
            logger.warning("Impression refresh failed for %s/%s: %s", umo, mid, exc)
            return _refresh_result(False, "error", "llm_or_validation_error", umo, mid, materials["member_name"], materials_summary=mat_sum, error=str(exc)[:240])

    # ---- Mentioned Members Resolution & Prompt Context Block --------------

    def resolve_mentioned_members(
        self, umo: str, query: str, *, exclude_member_ids: Sequence[str] = (),
        persona_id: str = "", max_members: int | None = None, config: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Detect other group members mentioned/asked about in query via nicknames, aliases, and impression cards."""
        clean_q = str(query or "").strip()
        cfg = config if config is not None else self.config
        cap = _cfg_num(cfg, "impression_max_mentioned", 2, as_int=True) if max_members is None else max(0, int(max_members))
        umos = resolve_recall_umos(umo, persona_id=persona_id, config=cfg) if (umo and clean_q and cap > 0) else []
        if not umos:
            return []

        exclude_ids = {str(x).strip() for x in exclude_member_ids if str(x).strip()} | {"", "bot", "system"}
        umo_sql, umo_params = self.store._umo_clause(umos)
        hidden_pairs = {(str(r["umo"]), str(r["target_id"])) for r in self.store.fetchall(f"SELECT umo, target_id FROM privacy_hides WHERE {umo_sql} AND target_type = 'member'", umo_params)}
        bot_stops = _collect_bot_stop_names(self.store, umos, persona_id)
        candidates: dict[str, dict[str, Any]] = {}
        name_to_mid: dict[str, str] = {}

        def _ensure(mid: str, src_umo: str, name: str = "", msgs: int = 0) -> dict[str, Any] | None:
            if mid in exclude_ids or (umo, mid) in hidden_pairs or (src_umo, mid) in hidden_pairs:
                return None
            rec = candidates.setdefault(mid, {"member_id": mid, "member_name": name or mid, "aliases": set(), "msg_count": 0, "has_impression": False})
            if name and rec["member_name"] == mid:
                rec["member_name"] = name
            rec["msg_count"] = max(rec["msg_count"], int(msgs or 0))
            if name:
                rec["aliases"].add(name)
                name_to_mid.setdefault(name.casefold(), mid)
            return rec

        for r in self.store.fetchall(f"SELECT umo, member_id, member_name, message_count FROM social_members WHERE {umo_sql} ORDER BY message_count DESC LIMIT 400", umo_params):
            _ensure(str(r["member_id"]), str(r["umo"]), str(r["member_name"] or "").strip(), int(r["message_count"] or 0))
        if len(candidates) < 200:
            for r in self.store.fetchall(f"SELECT umo, sender_id, MAX(sender_name) AS sname, COUNT(*) AS cnt FROM evidence WHERE {umo_sql} AND role = 'user' AND hidden = 0 GROUP BY umo, sender_id ORDER BY cnt DESC LIMIT 200", umo_params):
                _ensure(str(r["sender_id"]), str(r["umo"]), str(r["sname"] or "").strip(), int(r["cnt"] or 0))
        for u in umos:
            for t in self.store.list_traits(u, persona_id=persona_id, category="impression", status="active"):
                val = t.value if isinstance(t.value, dict) else {}
                if (rec := _ensure(t.member_id, u, str(val.get("member_name") or "").strip())) is not None:
                    rec["has_impression"] = True
                    rec["aliases"].update(str(a).strip() for a in (val.get("aliases") or ()) if str(a).strip())
        for r in self.store.fetchall(f"SELECT name, aliases_json, subjects_json, meaning FROM chronicle_culture WHERE {umo_sql} AND kind = 'nickname' AND status NOT IN ('hidden', 'rejected') ORDER BY updated_at DESC LIMIT 200", umo_params):
            cname, meaning = str(r["name"] or "").strip(), str(r["meaning"] or "")
            subjects, aliases = _loads_list(r["subjects_json"]), _loads_list(r["aliases_json"])
            target_mid = next((s if s in candidates else name_to_mid[s.casefold()] for s in (*subjects, *aliases) if s in candidates or s.casefold() in name_to_mid), "")
            target_mid = target_mid or next((m for m in candidates if len(m) >= 5 and m in meaning), "")
            if target_mid and target_mid in candidates:
                candidates[target_mid]["aliases"].update(x for x in (cname, *aliases) if x)

        matches = []
        for mid, rec in candidates.items():
            best = max((a for a in rec["aliases"] if _is_valid_mention_alias(a, bot_stops) and jargon_matches(a, clean_q)), key=len, default="")
            if best:
                matches.append((1 if rec["has_impression"] else 0, len(best), rec["msg_count"], {"member_id": mid, "member_name": rec["member_name"], "matched_alias": best, "aliases": sorted(rec["aliases"])[:6], "has_impression": rec["has_impression"]}))
        matches.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3]["member_id"]))
        return [m[3] for m in matches[:cap]]

    def build_reply_impression_block(
        self, umo: str, *, persona_id: str = "", sender_id: str = "", sender_name: str = "",
        query: str = "", config: dict[str, Any] | None = None, max_chars: int = 1600,
    ) -> tuple[str, list[str]]:
        """Render concise [member_impression] block for current speaker + mentioned group members."""
        cfg = config if config is not None else self.config
        if cfg.get("impression_enabled", True) is False or cfg.get("learning_enabled", True) is False:
            return "", []
        budget, sections, focus_terms, used = max(240, int(max_chars or 1600)), [], [], 0

        def _push(block: str) -> None:
            nonlocal used
            if block and used + len(block) <= budget:
                sections.append(block)
                used += len(block) + 1

        sid = str(sender_id or "").strip()
        mentioned = self.resolve_mentioned_members(umo, query, exclude_member_ids=(sid,) if sid else (), persona_id=persona_id, config=cfg) if query else []
        if sid and (spk := self.get_member_impression(umo, sid, persona_id=persona_id, config=cfg)) is not None:
            val = spk.value if isinstance(spk.value, dict) else {}
            label = str(sender_name or val.get("member_name") or sid).strip()
            _push(format_impression_compact(spk, title=f"当前发言人 {label}({sid})"))
            if query and not mentioned and detect_speaker_recall_intent(query, sender_id=sid, sender_name=label) != "none":
                focus_terms.extend(str(t).strip() for t in (label, *(val.get("aliases") or ())) if str(t or "").strip())

        for m in mentioned:
            focus_terms.extend(str(t).strip() for t in (m.get("matched_alias"), m.get("member_name")) if str(t or "").strip())
            if (mt := self.get_member_impression(umo, m["member_id"], persona_id=persona_id, config=cfg)) is not None:
                _push(format_impression_compact(mt, title=f"被提及群友 {m['member_name']}({m['member_id']})"))

        return "\n".join(sections), list(dict.fromkeys(focus_terms))[:8]
