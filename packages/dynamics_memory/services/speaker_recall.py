"""Speaker-aware recall helpers and private-to-group shared UMO resolution."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from ..defaults import DEFAULT_STOPWORDS
from ..models import RecallHit
from ..store import UnifiedMemoryStore
from .text_utils import jargon_matches

_PRIVATE_UMO_TYPES = frozenset(
    {
        "friendmessage",
        "friend_message",
        "privatemessage",
        "private_message",
        "directmessage",
        "direct_message",
        "private",
        "friend",
    }
)
_GROUP_UMO_TYPES = frozenset({"groupmessage", "group_message", "guildmessage", "group"})
_GENERIC_NAMES = frozenset({"", "bot", "system", "assistant", "user", "unknown", "none", "null"})
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

_STRONG_SELF_RECALL_RE = re.compile(
    r"(?:还?记得|认识|了解|忘[了记掉]?|想得?起|想起)(?:我|吾辈|咱|本小姐|本人|俺|在下)"
    r"|(?:对|关于)(?:我|吾辈|咱|本小姐|本人|俺|在下)(?:的|有|有什么|啥)?(?:印象|看法|感觉|了解|评价|态度|记忆|认识|好感)"
    r"|(?:我|吾辈|咱|本小姐|本人|俺|在下)(?:是谁|叫什么|什么名字|在你(?:眼里|心里|心中))"
    r"|(?:觉得|认为)(?:我|吾辈|咱|本小姐|本人|俺|在下)(?:怎么样|如何|是什么样|是个)"
    r"|(?:我们|我[和与跟]你).{0,4}(?:关系|熟吗|熟不熟|认识多久)"
    r"|\b(?:remember\s+me|know\s+me|forget\s+me|forgot\s+me|who\s+am\s+i|impression\s+of\s+me|think\s+of\s+me|about\s+me)\b",
    re.IGNORECASE,
)
_FIRST_PERSON_RE = re.compile(r"(?:我|吾辈|咱|本小姐|本人|俺|在下|\b(?:i|me|my|myself)\b)", re.IGNORECASE)
_MEMORY_CUE_RE = re.compile(
    r"(?:记得|印象|认识|了解|忘[了记掉]?|以前|之前|上次|曾经|平时|向来|习惯|喜欢|讨厌|爱好|偏好|生日|性格|评价|看法|关系|好感|说过|提过|聊过|问过|答应|约定|名字|昵称|称呼"
    r"|\b(?:remember|recall|impression|before|last\s+time|usually|habit|like|dislike|prefer|birthday|promise)\b)",
    re.IGNORECASE,
)
_THIRD_PARTY_FOCUS_RE = re.compile(
    r"(?:还?记得|认识|了解|觉得|认为|关于|评价|说说|聊聊|问问|对)\s*"
    r"([A-Za-z0-9_\u4e00-\u9fff]{2,10}?)(?:吗|呢|怎么样|如何|的印象|的看法|的评价|是谁|这个人|$|[？?！!，。])"
)
_FOCUS_STOP_TERMS = frozenset(
    {
        "我", "我们", "吾辈", "咱", "本人", "自己", "你", "你们", "大家", "群友", "群里",
        "别人", "他人", "这里", "那里", "以前", "之前", "上次", "最近", "今天", "昨天",
        "明天", "事情", "什么", "怎么", "这个", "那个", "一下", "一些", "印象", "记忆",
    }
)
_CORE_FACT_TYPES = frozenset({"relational", "preference", "factual"})


def is_private_umo(umo: str) -> bool:
    parts = str(umo or "").strip().split(":")
    return len(parts) >= 3 and parts[1].strip().lower() in _PRIVATE_UMO_TYPES


def is_group_umo(umo: str) -> bool:
    parts = str(umo or "").strip().split(":")
    return len(parts) >= 3 and parts[1].strip().lower() in _GROUP_UMO_TYPES


def _parse_str_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        items = [str(x).strip() for x in raw]
    else:
        text = str(raw).replace("，", ",").replace("；", ",").replace(";", ",").replace("\n", ",")
        items = [p.strip() for p in text.split(",")]
    return [x for x in dict.fromkeys(items) if x]


def _parse_kv_aliases(raw: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            ks, vs = str(k or "").strip(), str(v or "").strip()
            if ks and vs:
                out[ks] = vs
        return out
    for chunk in _parse_str_list(raw):
        if "=" in chunk:
            k, v = chunk.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


def _normalize_persona_alias(persona_id: Any, config: dict[str, Any] | None) -> str:
    pid = str(persona_id or "").strip()
    if not pid or pid == "[%None]":
        return ""
    if config:
        aliases = _parse_kv_aliases(config.get("filtering_settings_persona_aliases"))
        pid = aliases.get(pid, pid)
    return pid


def resolve_recall_umos(
    umo: str,
    *,
    persona_id: str = "",
    config: dict[str, Any] | None = None,
) -> list[str]:
    """Resolve effective recall UMOs: group chats stay strictly isolated; private chats may include authorized groups."""
    base = str(umo or "").strip()
    if not base:
        return []
    cfg = config or {}
    if not is_private_umo(base):
        return [base]
    if not cfg.get("filtering_settings_enable_group_to_private_recall", False):
        return [base]
    req_instance = str(cfg.get("filtering_settings_private_shared_group_instance_id", "") or "").strip()
    if req_instance:
        eff_req = _normalize_persona_alias(req_instance, cfg)
        eff_pid = _normalize_persona_alias(persona_id, cfg)
        if eff_pid != eff_req:
            return [base]
    sources = [
        src
        for src in _parse_str_list(cfg.get("filtering_settings_private_shared_group_sources"))
        if src != base and is_group_umo(src)
    ]
    return [base, *sources]


def _is_valid_identity(raw: str) -> bool:
    clean = str(raw or "").strip()
    if not clean or clean.casefold() in _GENERIC_NAMES:
        return False
    if clean.casefold() in DEFAULT_STOPWORDS:
        return False
    if _CJK_RE.search(clean):
        return len(clean) >= 2 or len(clean) == 1 and clean not in DEFAULT_STOPWORDS
    alnum = "".join(ch for ch in clean if ch.isalnum())
    return len(alnum) >= 2


def detect_speaker_recall_intent(
    query: str,
    *,
    sender_id: str = "",
    sender_name: str = "",
) -> str:
    """Classify query speaker-recall intent: 'strong', 'weak', 'check_alias', or 'none'."""
    clean = str(query or "").strip()
    if not clean:
        return "none"
    if not str(sender_id or "").strip() and not str(sender_name or "").strip():
        return "none"
    if _STRONG_SELF_RECALL_RE.search(clean):
        return "strong"
    if _FIRST_PERSON_RE.search(clean) and _MEMORY_CUE_RE.search(clean):
        return "weak"
    low = clean.casefold()
    for term in (str(sender_name or "").strip(), str(sender_id or "").strip()):
        if _is_valid_identity(term) and term.casefold() in low:
            return "check_alias"
    if _MEMORY_CUE_RE.search(clean):
        return "check_alias"
    return "none"


def resolve_speaker_identities(
    store: UnifiedMemoryStore,
    umos: Sequence[str],
    *,
    sender_id: str = "",
    sender_name: str = "",
    config: dict[str, Any] | None = None,
    max_identities: int = 5,
) -> list[str]:
    """Collect deduplicated names/aliases/IDs for a speaker from config, social_members, evidence, and chronicle_culture."""
    sid = str(sender_id or "").strip()
    sname = str(sender_name or "").strip()
    clean_umos = [str(u).strip() for u in dict.fromkeys(umos) if str(u).strip()]
    identities: list[str] = []
    seen_cf: set[str] = set()

    def _add(term: str) -> None:
        val = str(term or "").strip()
        if not _is_valid_identity(val):
            return
        cf = val.casefold()
        if cf not in seen_cf:
            seen_cf.add(cf)
            identities.append(val)

    # 1. Explicit configured identity aliases (source=canonical)
    platform = clean_umos[0].split(":", 1)[0].strip() if clean_umos and ":" in clean_umos[0] else ""
    cfg_aliases = _parse_kv_aliases((config or {}).get("access_control_identity_aliases"))
    for key in (f"{platform}:{sid}" if platform and sid else "", sid, sname):
        if key and key in cfg_aliases:
            _add(cfg_aliases[key])

    _add(sname)

    # 2. Known names from social_members, chronicle_biographies, and recent evidence
    if sid and clean_umos:
        umo_sql, umo_params = store._umo_clause(clean_umos)
        if umo_params:
            for row in store.fetchall(
                f"SELECT member_name FROM social_members WHERE {umo_sql} AND member_id = ? ORDER BY last_seen DESC LIMIT 3",
                (*umo_params, sid),
            ):
                _add(str(row.get("member_name") or ""))
            for row in store.fetchall(
                f"SELECT member_name FROM chronicle_biographies WHERE {umo_sql} AND member_id = ? ORDER BY updated_at DESC LIMIT 2",
                (*umo_params, sid),
            ):
                _add(str(row.get("member_name") or ""))
            for row in store.fetchall(
                f"SELECT DISTINCT sender_name FROM evidence WHERE {umo_sql} AND sender_id = ? AND hidden = 0 ORDER BY timestamp DESC LIMIT 3",
                (*umo_params, sid),
            ):
                _add(str(row.get("sender_name") or ""))

    # 3. Learned nickname entries from chronicle_culture matching any known name or sender_id
    if clean_umos and (identities or sid):
        umo_sql, umo_params = store._umo_clause(clean_umos)
        if umo_params:
            known_cf = set(seen_cf)
            if sid:
                known_cf.add(sid.casefold())
            rows = store.fetchall(
                f"SELECT name, aliases_json, subjects_json, meaning FROM chronicle_culture "
                f"WHERE {umo_sql} AND kind = 'nickname' AND status NOT IN ('hidden', 'rejected') "
                f"ORDER BY updated_at DESC LIMIT 100",
                umo_params,
            )
            for row in rows:
                cname = str(row.get("name") or "").strip()
                try:
                    subjects = [str(x).strip() for x in json.loads(row.get("subjects_json") or "[]") if str(x).strip()]
                except Exception:
                    subjects = []
                try:
                    aliases = [str(x).strip() for x in json.loads(row.get("aliases_json") or "[]") if str(x).strip()]
                except Exception:
                    aliases = []
                meaning = str(row.get("meaning") or "")
                subj_cf = {s.casefold() for s in subjects}
                alias_cf = {a.casefold() for a in aliases}
                if (known_cf & subj_cf) or (known_cf & alias_cf) or (sid and sid in meaning):
                    _add(cname)
                    for al in aliases:
                        _add(al)
                elif cname and cname.casefold() in known_cf:
                    for al in aliases:
                        _add(al)
                    for sb in subjects:
                        _add(sb)

    # 4. Finally include sender_id itself so legacy ID-keyed memories also match
    if sid:
        _add(sid)

    return identities[: max(1, int(max_identities))]


def _hit_mentions_speaker(hit: RecallHit, identities_cf: list[str], sender_id: str) -> bool:
    content_cf = hit.content.casefold()
    if any(ident in content_cf for ident in identities_cf):
        return True
    if sender_id:
        for ev in hit.evidence:
            if str(ev.get("sender_id") or "") == sender_id:
                return True
    return False


def compute_protagonist_weight(
    hit: RecallHit,
    identities: Sequence[str],
    *,
    sender_id: str = "",
) -> float:
    """Distinguish protagonist/focused facts from long group-digest passerby mentions."""
    content = str(hit.content or "").strip()
    if not content:
        return 1.0
    terms = [str(t).strip().casefold() for t in dict.fromkeys(identities) if len(str(t).strip()) >= 2]
    if not terms and not sender_id:
        return 1.0

    low = content.casefold()
    mentions_count = 0
    first_pos = -1
    if terms:
        pat = re.compile("|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True)))
        for match in pat.finditer(low):
            mentions_count += 1
            if first_pos == -1:
                first_pos = match.start()

    ev_authored = bool(sender_id and any(str(ev.get("sender_id") or "") == sender_id for ev in hit.evidence))
    if mentions_count == 0 and not ev_authored:
        return 1.0

    clen = len(content)
    is_core = str(hit.atom_type or "").lower() in _CORE_FACT_TYPES
    if clen >= 260:
        if mentions_count <= 1:
            if mentions_count == 1 and first_pos > 24:
                if clen >= 450:
                    return 0.62 if ev_authored else 0.50
                return 0.72 if ev_authored else 0.62
            if clen >= 450:
                return 0.85
            return 0.92
        if mentions_count >= 3:
            return 1.08 if is_core else 1.04
        return 0.96

    if mentions_count >= 2 or (mentions_count >= 1 and first_pos <= 24):
        return 1.18 if is_core else 1.10
    return 1.12 if is_core else 1.05


def apply_protagonist_weighting(
    hits: Sequence[RecallHit],
    identities: Sequence[str],
    *,
    sender_id: str = "",
    strength: float = 1.0,
) -> list[RecallHit]:
    """Apply protagonist-vs-passerby weighting to a candidate hit list and re-sort."""
    out = list(hits)
    alpha = max(0.0, min(1.0, float(strength)))
    if not out or (not identities and not sender_id) or alpha <= 0.0:
        return out
    for hit in out:
        raw_w = compute_protagonist_weight(hit, identities, sender_id=sender_id)
        eff_w = (1.0 - alpha) + alpha * raw_w
        if abs(eff_w - 1.0) > 1e-6:
            hit.score = round(hit.score * eff_w, 6)
    out.sort(key=lambda h: (-h.score, h.memory_id))
    return out


def extract_query_person_focus(query: str) -> list[str]:
    """Extract likely third-party person names from person-recall queries as fallback focus terms."""
    clean = str(query or "").strip()
    if not clean:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _THIRD_PARTY_FOCUS_RE.finditer(clean):
        cand = match.group(1).strip()
        cf = cand.casefold()
        if not cand or cf in seen or cf in _FOCUS_STOP_TERMS or cf in _GENERIC_NAMES or cf in DEFAULT_STOPWORDS:
            continue
        if _is_valid_identity(cand) and len(cand) >= 2:
            seen.add(cf)
            found.append(cand)
    return found[:2]


def resolve_mentioned_members(
    store: UnifiedMemoryStore,
    umos: Sequence[str],
    query: str,
    *,
    exclude_member_ids: Sequence[str] = (),
    max_members: int = 2,
) -> list[dict[str, Any]]:
    """Resolve group members mentioned in `query` via social_members and nickname culture entries."""
    clean_q = str(query or "").strip()
    clean_umos = [str(u).strip() for u in dict.fromkeys(umos) if str(u).strip()]
    if not clean_q or not clean_umos:
        return []
    umo_sql, umo_params = store._umo_clause(clean_umos)
    if not umo_params:
        return []

    excluded = {str(x).strip() for x in exclude_member_ids if str(x).strip()}
    for row in store.fetchall(
        f"SELECT target_id FROM privacy_hides WHERE {umo_sql} AND target_type = 'member'",
        umo_params,
    ):
        tid = str(row.get("target_id") or "").strip()
        if tid:
            excluded.add(tid)

    members: dict[str, dict[str, Any]] = {}
    name_to_mid: dict[str, str] = {}
    for row in store.fetchall(
        f"SELECT member_id, member_name, message_count FROM social_members "
        f"WHERE {umo_sql} ORDER BY message_count DESC, last_seen DESC LIMIT 250",
        umo_params,
    ):
        mid = str(row.get("member_id") or "").strip()
        mname = str(row.get("member_name") or "").strip()
        if not mid or mid in excluded:
            continue
        entry = members.setdefault(
            mid,
            {"member_id": mid, "member_name": mname, "aliases": [], "msg_count": int(row.get("message_count") or 0)},
        )
        if mname and not entry["member_name"]:
            entry["member_name"] = mname
        if mname and _is_valid_identity(mname) and len(mname) >= 2:
            if mname not in entry["aliases"]:
                entry["aliases"].append(mname)
            name_to_mid.setdefault(mname.casefold(), mid)

    # Link nickname culture entries to members
    nick_rows = store.fetchall(
        f"SELECT name, aliases_json, subjects_json, meaning FROM chronicle_culture "
        f"WHERE {umo_sql} AND kind = 'nickname' AND status NOT IN ('hidden', 'rejected') "
        f"ORDER BY updated_at DESC LIMIT 150",
        umo_params,
    )
    for row in nick_rows:
        cname = str(row.get("name") or "").strip()
        try:
            subjects = [str(x).strip() for x in json.loads(row.get("subjects_json") or "[]") if str(x).strip()]
        except Exception:
            subjects = []
        try:
            aliases = [str(x).strip() for x in json.loads(row.get("aliases_json") or "[]") if str(x).strip()]
        except Exception:
            aliases = []
        meaning = str(row.get("meaning") or "")
        target_mid = ""
        for cand in (*subjects, *aliases, cname):
            if cand in members:
                target_mid = cand
                break
            mapped = name_to_mid.get(cand.casefold())
            if mapped:
                target_mid = mapped
                break
        if not target_mid:
            for mid in members:
                if mid and len(mid) >= 4 and mid in meaning:
                    target_mid = mid
                    break
        if target_mid and target_mid in members:
            for term in (cname, *aliases, *subjects):
                if _is_valid_identity(term) and len(term) >= 2 and term not in members[target_mid]["aliases"]:
                    members[target_mid]["aliases"].append(term)

    matched: list[tuple[int, int, dict[str, Any]]] = []
    for mid, entry in members.items():
        best_len = 0
        for term in entry["aliases"]:
            if len(term) < 2 or term.casefold() in _FOCUS_STOP_TERMS:
                continue
            if jargon_matches(term, clean_q):
                best_len = max(best_len, len(term))
        if best_len > 0:
            matched.append(
                (
                    best_len,
                    int(entry["msg_count"]),
                    {
                        "member_id": mid,
                        "member_name": entry["member_name"],
                        "aliases": list(entry["aliases"][:6]),
                    },
                )
            )
    matched.sort(key=lambda item: (-item[0], -item[1], item[2]["member_id"]))
    return [item[2] for item in matched[: max(1, int(max_members))]]


def merge_speaker_hits(
    raw_hits: Sequence[RecallHit],
    speaker_hits: Sequence[RecallHit],
    *,
    identities: Sequence[str],
    sender_id: str = "",
    intent: str = "strong",
    limit: int = 8,
) -> list[RecallHit]:
    """Merge primary query hits and speaker-anchored hits with protagonist & anti-noise weighting."""
    ident_cf = [str(i).strip().casefold() for i in identities if str(i).strip()]
    raw_map: dict[int, RecallHit] = {}
    for h in raw_hits:
        if h.memory_id not in raw_map or h.score > raw_map[h.memory_id].score:
            raw_map[h.memory_id] = h
    spk_map: dict[int, RecallHit] = {}
    for h in speaker_hits:
        if h.memory_id not in spk_map or h.score > spk_map[h.memory_id].score:
            spk_map[h.memory_id] = h

    merged: list[RecallHit] = []
    all_ids = list(dict.fromkeys([*spk_map.keys(), *raw_map.keys()]))
    for mid in all_ids:
        rh = raw_map.get(mid)
        sh = spk_map.get(mid)
        if rh is not None and sh is not None:
            hit = sh if sh.score >= rh.score else rh
            w = compute_protagonist_weight(hit, identities, sender_id=sender_id)
            hit.score = round((max(rh.score, sh.score) + 0.12) * w, 6)
            if hit.bm25_score is None:
                hit.bm25_score = rh.bm25_score if rh.bm25_score is not None else sh.bm25_score
            if hit.vector_score is None:
                hit.vector_score = rh.vector_score if rh.vector_score is not None else sh.vector_score
            merged.append(hit)
        elif sh is not None:
            mentions = _hit_mentions_speaker(sh, ident_cf, sender_id)
            if not mentions and sh.vector_score is None:
                # Suppress accidental single-character CJK BM25 matches that don't mention any identity
                sh.score = round(sh.score * 0.3, 6)
            elif intent == "strong":
                w = compute_protagonist_weight(sh, identities, sender_id=sender_id)
                sh.score = round((sh.score + (0.05 if mentions else 0.0)) * w, 6)
            else:
                w = compute_protagonist_weight(sh, identities, sender_id=sender_id)
                sh.score = round(sh.score * 0.85 * w, 6)
            merged.append(sh)
        elif rh is not None:
            if intent == "strong" and not _hit_mentions_speaker(rh, ident_cf, sender_id):
                rh.score = round(rh.score * 0.6, 6)
            elif _hit_mentions_speaker(rh, ident_cf, sender_id):
                w = compute_protagonist_weight(rh, identities, sender_id=sender_id)
                rh.score = round(rh.score * w, 6)
            merged.append(rh)

    merged.sort(key=lambda h: (-h.score, h.memory_id))
    pool_size = max(limit * 3, 30)
    return merged[:pool_size]


def build_speaker_rerank_query(query: str, identities: Sequence[str], *, intent: str = "strong") -> str:
    """Build a speaker-resolved query string so cross-encoder and local rerankers know who '我' refers to."""
    clean_q = str(query or "").strip()
    top_idents = [str(i).strip() for i in identities[:3] if str(i).strip()]
    if not top_idents:
        return clean_q
    if intent == "strong":
        return f"关于 {'、'.join(top_idents)} 的记忆与印象：{clean_q}"
    return f"{' '.join(top_idents)} {clean_q}"
