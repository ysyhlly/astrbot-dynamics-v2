"""World subsystems service: social circle residents & invitations, optional hobby ecology, activity feed, and slotless keepsakes."""

from __future__ import annotations

import math
import re
import time
from datetime import datetime
from typing import Any

from ..models import new_uid
from ..store import WorldSQLiteStore, WorldSubsystemsStore
from .scenes_stream import WorldEventBus

VISITOR_POLICY_MODES = ("auto", "allow", "friends_only", "deny", "close")
INVITATION_STATUSES = ("pending", "accepted", "declined", "completed", "cancelled")
RESIDENT_RELATIONS = ("朋友", "同事", "室友", "邻居", "熟人")
KEEP_SLOTS = ("windowsill_vase", "table_snack", "desk_charm", "bookshelf_memento", "entry_trinket")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[a-zA-Z0-9_]{3,}")


def classify_activity_category(kind: str, source: str = "") -> str:
    """Map receipt/scene/map event kinds into the 5 UI categories."""
    k, src = str(kind or "").strip().lower(), str(source or "").strip().lower()
    if k.startswith(("project.", "step.", "proposal.", "works.")):
        return "projects"
    if k.startswith(("resident.", "invitation.", "visit.", "speech.", "admin.resident")):
        return "residents"
    if k.startswith(("movement.", "life.depart", "life.locate", "map.")) or src == "map":
        return "movement"
    if k.startswith(("scene.", "action.", "admin.room", "admin.item", "admin.visual", "admin.arrange", "keepsake.", "garden.", "ecology.", "mailbox.")):
        return "room"
    return "admin"


def _default_ecology(*, enabled: bool = False) -> dict[str, Any]:
    return {
        "enabled": bool(enabled),
        "flowerbed": {"stage": "growing", "progress": 0.35, "watered_at": 0.0, "species": ["洋甘菊", "薄荷", "薰衣草"], "bloom_count": 0},
        "veg_patch": {"stage": "seedling", "progress": 0.2, "watered_at": 0.0, "crops": ["卷心菜", "小南瓜"], "harvest_count": 0},
        "pantry": {"洋甘菊": 2, "薄荷叶": 2, "卷心菜": 1, "小南瓜": 1},
        "recent_meals": [],
    }


def _parse_scheduled_at(raw: Any, *, default_ts: float) -> float:
    if raw is None or raw == "":
        return float(default_ts)
    if isinstance(raw, bool):
        raise ValueError("约见时间格式无效，请使用 YYYY-MM-DD HH:MM 或时间戳")
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val < 0:
            raise ValueError("约见时间格式无效，请使用 YYYY-MM-DD HH:MM 或时间戳")
        return val
    text = str(raw).strip()
    if not text:
        return float(default_ts)
    try:
        val = float(text)
        if math.isfinite(val) and val >= 0:
            return val
    except ValueError:
        pass
    iso_cand = text.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(iso_cand).timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    m_hm = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if m_hm:
        hh, mm = int(m_hm.group(1)), int(m_hm.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            base_dt = datetime.fromtimestamp(default_ts)
            return base_dt.replace(hour=hh, minute=mm, second=0, microsecond=0).timestamp()
    raise ValueError(f"约见时间格式无效：{text[:40]}（请使用 YYYY-MM-DD HH:MM 或时间戳）")


def _stage_for_progress(progress: float) -> str:
    return "blooming" if progress >= 0.9 else ("budding" if progress >= 0.6 else ("growing" if progress >= 0.3 else "seedling"))


def _normalize_keepsake_item(raw: Any, *, key_hint: str = "", archived: bool = False) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"id": key_hint or new_uid("ks_"), "title": str(raw or "")[:60], "kind": "gift", "sender": "", "summary": "", "color": "#88a280", "placed_at": 0.0, "slot": key_hint, "archived": archived}
    placed = float(raw.get("placed_at") or raw.get("created_at") or 0.0)
    out = {
        "id": str(raw.get("id") or key_hint or new_uid("ks_")).strip(),
        "title": str(raw.get("title") or "").strip()[:60],
        "kind": str(raw.get("kind") or "gift")[:32],
        "sender": str(raw.get("sender") or "").strip()[:60],
        "origin_umo": raw.get("origin_umo", ""), "origin_sender": raw.get("origin_sender", ""),
        "visibility": raw.get("visibility") or ("unconfirmed" if raw.get("sender") else "public"),
        "summary": str(raw.get("summary") or raw.get("note") or "").strip()[:240],
        "color": str(raw.get("color") or "#88a280")[:24],
        "placed_at": placed,
        "slot": str(raw.get("slot") or (key_hint if key_hint in KEEP_SLOTS else "")).strip()[:40],
        "archived": archived,
    }
    if archived:
        out["archived_at"] = float(raw.get("archived_at") or placed)
    return out


class WorldSubsystemsService:
    """Manages social-circle residents & invitations, optional hobby ecology, activity feed, and slotless keepsakes."""

    def __init__(
        self, store: WorldSQLiteStore, bus: WorldEventBus | None = None, *,
        default_visitor_policy: str = "auto", default_ecology_enabled: bool = False,
    ) -> None:
        self.store = store
        self.repo = WorldSubsystemsStore(store)
        self.bus = bus or WorldEventBus()
        self.default_visitor_policy = default_visitor_policy if default_visitor_policy in VISITOR_POLICY_MODES else "auto"
        self.default_ecology_enabled = bool(default_ecology_enabled)

    def apply_config(self, cfg: dict[str, Any]) -> None:
        if "ecology_enabled_default" in cfg:
            self.default_ecology_enabled = bool(cfg.get("ecology_enabled_default"))

    # ---- Activity Feed ----

    def record_activity(
        self, persona_id: str, *, kind: str, summary: str, source: str = "runtime",
        payload: dict[str, Any] | None = None, occurred_at: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if occurred_at is None else float(occurred_at)
        entry = self.repo.append_activity(
            entry_id=new_uid("act_"), persona_id=persona_id, source=source,
            category=classify_activity_category(kind, source), kind=kind,
            summary=str(summary or kind)[:300], occurred_at=ts, payload=payload or {},
        )
        self.bus.publish(persona_id, "world.activity", entry)
        return entry

    def get_activity(self, persona_id: str, *, category: str = "all", query: str = "", limit: int = 30, offset: int = 0) -> dict[str, Any]:
        items, total, counts = self.repo.list_activity(persona_id, category=category, query=query, limit=limit, offset=offset)
        return {
            "persona_id": persona_id, "category": str(category or "all").lower(), "items": items,
            "total": total, "limit": max(1, min(int(limit), 100)), "offset": max(0, int(offset)), "counts": counts,
        }

    # ---- Social Circle Residents & Invitations ----

    def _enrich_resident(self, r: dict[str, Any]) -> dict[str, Any]:
        profile = r.get("profile") if isinstance(r.get("profile"), dict) else {}
        state = r.get("state") if isinstance(r.get("state"), dict) else {}
        relation = str(profile.get("relation") or state.get("relation") or "朋友").strip()[:24] or "朋友"
        return {**r, "relation": relation, "last_met_at": float(state.get("last_met_at") or profile.get("last_met_at") or 0.0)}

    def get_residents_bundle(self, persona_id: str) -> dict[str, Any]:
        residents = [self._enrich_resident(r) for r in self.repo.list_residents(persona_id)]
        name_map = {r["resident_id"]: r["name"] for r in residents}
        invitations = self.repo.list_invitations(persona_id)
        for inv in invitations:
            if inv["status"] in {"pending", "accepted"} and time.time() > inv["expires_at"]:
                inv["status"] = "expired"
            inv["host_name"] = name_map.get(inv["host"], inv["host"])
            inv["guest_name"] = name_map.get(inv["guest"], inv["guest"])
        policy = self.repo.get_visitor_policy(persona_id, default_mode=self.default_visitor_policy)
        return {
            "persona_id": persona_id, "residents": residents, "invitations": invitations,
            "recent_encounters": self.recent_social_events(persona_id),
            "visitor_policy": policy, "policy_modes": list(VISITOR_POLICY_MODES), "relations": list(RESIDENT_RELATIONS),
            "stats": {
                "total": len(residents), "enabled": sum(1 for r in residents if r.get("enabled")),
                "invitations_total": len(invitations), "active_invitations": sum(1 for i in invitations if i.get("status") in {"pending", "accepted"}),
            },
        }

    def toggle_resident(self, persona_id: str, resident_id: str, enabled: bool) -> dict[str, Any]:
        existing = self.repo.get_resident(resident_id)
        if existing is None or str(existing.get("persona_id") or "") != persona_id:
            raise KeyError(f"Resident not found: {resident_id}")
        updated = self.repo.set_resident_enabled(resident_id, bool(enabled))
        if updated is None:
            raise KeyError(f"Resident not found: {resident_id}")
        self.record_activity(persona_id, kind="admin.resident_enabled", summary=f"{'启用' if enabled else '停用'}社交圈亲友：{updated['name']}", payload={"resident_id": resident_id, "enabled": bool(enabled)})
        return self.get_residents_bundle(persona_id)

    def upsert_resident(self, persona_id: str, data: dict[str, Any]) -> dict[str, Any]:
        name = str(data.get("name") or "").strip()[:60]
        if not name:
            raise ValueError("亲友名称不能为空")
        rid = str(data.get("resident_id") or data.get("id") or "").strip() or new_uid("resident_")
        existing_row = self.repo.get_resident(rid)
        if existing_row is not None and str(existing_row.get("persona_id") or "") != persona_id:
            raise KeyError(f"Resident not found: {rid}")
        existing = existing_row or {}
        profile = dict(existing.get("profile") or {})
        if isinstance(data.get("profile"), dict):
            profile.update(data["profile"])
        if data.get("description") is not None:
            profile["description"] = str(data["description"]).strip()[:800]
        if data.get("personality") is not None:
            profile["personality"] = str(data["personality"]).strip()[:1200]
        if data.get("relation") is not None:
            profile["relation"] = str(data["relation"]).strip()[:24] or "朋友"
        elif "relation" not in profile:
            profile["relation"] = "朋友"
        state = dict(existing.get("state") or {})
        if isinstance(data.get("state"), dict):
            state.update(data["state"])
        if data.get("last_met_at") is not None:
            state["last_met_at"] = float(data["last_met_at"] or 0.0)
        self.repo.save_resident({
            "resident_id": rid, "persona_id": persona_id,
            "card_id": str(data.get("card_id") if data.get("card_id") is not None else existing.get("card_id", "")),
            "name": name, "enabled": bool(data.get("enabled", existing.get("enabled", True))),
            "profile": profile, "state": state, "updated_at": time.time(),
        })
        self.record_activity(persona_id, kind="admin.resident", summary=f"保存亲友档案：{name}（{profile['relation']}）", payload={"resident_id": rid})
        return self.get_residents_bundle(persona_id)

    def delete_resident(self, persona_id: str, resident_id: str) -> dict[str, Any]:
        existing = self.repo.get_resident(resident_id)
        if existing is not None and str(existing.get("persona_id") or "") != persona_id:
            raise KeyError(f"Resident not found: {resident_id}")
        self.repo.delete_resident(resident_id)
        self.record_activity(persona_id, kind="admin.resident", summary=f"移除亲友：{resident_id}", payload={"resident_id": resident_id})
        return self.get_residents_bundle(persona_id)

    def create_invitation(self, persona_id: str, data: dict[str, Any], *, autonomous: bool = False) -> dict[str, Any]:
        host, guest = str(data.get("host") or persona_id).strip()[:80], str(data.get("guest") or "").strip()[:80]
        if not guest:
            raise ValueError("请指定受邀对象")
        iid = str(data.get("invitation_id") or data.get("id") or "").strip() or new_uid("invite_")
        now = time.time()
        raw_sched = data.get("scheduled_at") if data.get("scheduled_at") not in (None, "") else data.get("when")
        scheduled_at = _parse_scheduled_at(raw_sched, default_ts=now + 1800.0)
        self.repo.save_invitation({
            "invitation_id": iid, "persona_id": persona_id, "host": host, "guest": guest,
            "place_id": str(data.get("place_id") or "").strip()[:80],
            "scheduled_at": scheduled_at,
            "status": "pending", "reason": str(data.get("reason") or "约着碰个面聊聊").strip()[:240],
            "started_at": 0.0, "ends_at": 0.0, "updated_at": now, "metadata": {"autonomous": autonomous},
        })
        self.record_activity(persona_id, kind="invitation.proposed", summary=f"约见亲友：{guest}", payload={"invitation_id": iid, "guest": guest})
        return self.get_residents_bundle(persona_id)

    def respond_invitation(self, persona_id: str, invitation_id: str, *, status: str, reason: str = "",
                           autonomous: bool = False) -> dict[str, Any]:
        if status not in INVITATION_STATUSES:
            raise ValueError(f"不支持的邀请状态：{status}")
        inv = self.repo.get_invitation(invitation_id)
        if inv is None or str(inv.get("persona_id") or "") != persona_id:
            raise KeyError(f"Invitation not found: {invitation_id}")
        now = time.time()
        inv["status"] = status
        if reason:
            inv["reason"] = str(reason).strip()[:240]
        if autonomous:
            inv["metadata"]["autonomous"] = True
        if status == "completed" and not inv.get("started_at"):
            inv["started_at"] = now
        if status in {"completed", "declined", "cancelled"} and not inv.get("ends_at"):
            inv["ends_at"] = now
        inv["updated_at"] = now
        self.repo.save_invitation(inv)
        if status == "completed":
            guest_ref = str(inv["host"] if inv["guest"] == persona_id else inv["guest"])
            for r in self.repo.list_residents(persona_id):
                if r["resident_id"] == guest_ref or r["name"] == guest_ref:
                    st = dict(r.get("state") or {})
                    st["last_met_at"] = now
                    st["last_met_autonomous"] = bool(inv["metadata"].get("autonomous"))
                    self.repo.save_resident({**r, "state": st, "updated_at": now})
                    break
        self.record_activity(persona_id, kind="invitation.responded", summary=f"约见状态更新为 {status}：{inv.get('guest', invitation_id)}", payload={"invitation_id": invitation_id, "status": status})
        return self.get_residents_bundle(persona_id)

    def set_visitor_policy(self, persona_id: str, mode: str) -> dict[str, Any]:
        clean = str(mode or "").strip()
        if clean not in VISITOR_POLICY_MODES:
            raise ValueError(f"不支持的社交策略：{clean}（可选：{', '.join(VISITOR_POLICY_MODES)}）")
        self.repo.save_visitor_policy(persona_id, clean)
        self.record_activity(persona_id, kind="admin.visitor_policy", summary=f"更新社交策略为：{clean}", payload={"mode": clean})
        return self.get_residents_bundle(persona_id)

    def recent_social_events(self, persona_id: str, *, within_hours: float = 36.0, now: float | None = None) -> list[str]:
        """Return concise recent social-circle encounters within `within_hours` (zero network I/O)."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(1.0, float(within_hours)) * 3600.0
        residents = [self._enrich_resident(r) for r in self.repo.list_residents(persona_id)]
        name_map = {r["resident_id"]: r["name"] for r in residents}
        rel_map = {r["resident_id"]: r["relation"] for r in residents}
        out: list[str] = []
        seen: set[str] = set()
        for inv in self.repo.list_invitations(persona_id, limit=20):
            if inv["status"] in {"pending", "accepted"} and ts > inv["expires_at"]:
                continue
            if inv["metadata"].get("autonomous"):
                continue  # Never expose private visitor identities through the generic reply hooks.
            if float(inv.get("updated_at") or inv.get("scheduled_at") or 0.0) < cutoff or inv.get("status") in {"declined", "cancelled"}:
                continue
            incoming = inv.get("guest") == persona_id
            gid = str(inv.get("host") if incoming else inv.get("guest") or "")
            gname, rel = name_map.get(gid, gid), rel_map.get(gid, "")
            label = f"{rel}{gname}" if rel and rel not in gname else gname
            reason = str(inv.get("reason") or "").strip()
            suffix = f"（{reason}）" if reason else ""
            if inv.get("status") == "completed":
                line = f"前阵子和{label}碰了面{suffix}"
            elif inv.get("status") == "accepted":
                line = f"和{label}约好了见面{suffix}"
            elif incoming:
                line = f"收到{label}的见面邀约，还没有答复{suffix}"
            else:
                line = f"刚给{label}发了见面邀约{suffix}"
            if line not in seen:
                seen.add(line)
                out.append(line)
        for r in residents:
            if r["state"].get("last_met_autonomous"):
                continue
            if r.get("enabled") and float(r.get("last_met_at") or 0.0) >= cutoff and not any(r["name"] in ex for ex in out):
                line = f"最近和{r['relation']}「{r['name']}」见了一面"
                if line not in seen:
                    seen.add(line)
                    out.append(line)
        return out[:5]

    # ---- Optional Hobby Ecology (Garden / Cooking) ----

    def get_ecology(self, persona_id: str, *, initialize: bool = True) -> dict[str, Any]:
        row = self.repo.get_ecology(persona_id)
        if row is None:
            state = _default_ecology(enabled=self.default_ecology_enabled)
            now = time.time()
            if initialize:
                self.repo.save_ecology(persona_id, 1, state, updated_at=now)
            rev, updated = (1, now) if initialize else (0, 0.0)
        else:
            rev, state, updated = row
        meals = sorted(list(state.get("recent_meals") or []), key=lambda m: float(m.get("at") or 0.0), reverse=True)
        return {
            "persona_id": persona_id, "enabled": bool(state.get("enabled", self.default_ecology_enabled)),
            "revision": rev, "updated_at": updated,
            "flowerbed": dict(state.get("flowerbed") or _default_ecology()["flowerbed"]),
            "veg_patch": dict(state.get("veg_patch") or _default_ecology()["veg_patch"]),
            "pantry": dict(state.get("pantry") or {}), "recent_meals": meals[:20],
        }

    def _save_ecology(self, pid: str, eco: dict, now: float) -> None:
        # Imported worlds also have settlement, prepared and consumed history.
        previous = self.repo.get_ecology(pid)
        state = dict(previous[1]) if previous else {}
        for key in ("enabled", "flowerbed", "veg_patch", "pantry", "recent_meals"):
            state[key] = eco[key]
        self.repo.save_ecology(pid, int(eco["revision"]) + 1, state, updated_at=now)

    def set_ecology_enabled(self, persona_id: str, enabled: bool) -> dict[str, Any]:
        eco = self.get_ecology(persona_id)
        now = time.time()
        self._save_ecology(persona_id, {**eco, "enabled": bool(enabled)}, now)
        self.record_activity(persona_id, kind="ecology.toggle", summary=f"{'启用' if enabled else '关闭'}园艺与料理爱好模块", payload={"enabled": bool(enabled)})
        return self.get_ecology(persona_id)

    def water_garden(self, persona_id: str, *, actor: str = "自己", autonomous: bool = False) -> dict[str, Any]:
        eco = self.get_ecology(persona_id)
        now = time.time()
        fb, vp, pantry = eco["flowerbed"], eco["veg_patch"], eco["pantry"]
        fb_prog = round(min(1.0, float(fb.get("progress") or 0.0) + 0.18), 4)
        vp_prog = round(min(1.0, float(vp.get("progress") or 0.0) + 0.16), 4)
        notes: list[str] = []
        if fb_prog >= 1.0:
            fb["bloom_count"], fb_prog = int(fb.get("bloom_count") or 0) + 1, 0.2
            for sp in (fb.get("species") or ["洋甘菊"])[:2]:
                pantry[sp] = int(pantry.get(sp) or 0) + 1
            notes.append("花圃盛开并采收花材")
        if vp_prog >= 1.0:
            vp["harvest_count"], vp_prog = int(vp.get("harvest_count") or 0) + 1, 0.15
            for cr in (vp.get("crops") or ["卷心菜"])[:2]:
                pantry[cr] = int(pantry.get(cr) or 0) + 1
            notes.append("菜畦成熟并采收蔬菜")
        fb["progress"], fb["stage"], fb["watered_at"] = fb_prog, _stage_for_progress(fb_prog), now
        vp["progress"], vp["stage"], vp["watered_at"] = vp_prog, _stage_for_progress(vp_prog), now
        fb["watered_autonomously"] = vp["watered_autonomously"] = autonomous
        self._save_ecology(persona_id, eco, now)
        self.record_activity(persona_id, kind="garden.watered", summary=f"{actor}照料了花草与菜畦" + (f"（{'；'.join(notes)}）" if notes else ""), payload={"actor": actor, "notes": notes})
        return self.get_ecology(persona_id)

    def cook_meal(self, persona_id: str, *, title: str = "", kind: str = "meal", autonomous: bool = False,
                  ingredients: list[str] | None = None) -> dict[str, Any]:
        eco = self.get_ecology(persona_id)
        pantry = eco["pantry"]
        used = [k for k, v in pantry.items() if int(v or 0) > 0][:2] if ingredients is None else list(ingredients)
        if len(set(used)) != len(used) or any(int(pantry.get(k) or 0) < 1 for k in used):
            raise ValueError("pantry_changed")
        for k in used:
            pantry[k] = max(0, int(pantry.get(k) or 0) - 1)
        now = time.time()
        meal_title = str(title or "").strip()[:60] or (f"{'花茶' if kind == 'tea' else '家常料理'}（{'、'.join(used)}）" if used else "清甜热茶")
        meal = {"id": new_uid("food_"), "title": meal_title, "kind": "tea" if kind == "tea" else "meal", "ingredients": used, "at": now, "status": "prepared"}
        if autonomous:
            meal["autonomous"] = True
        meals = [meal, *eco["recent_meals"]][:20]
        self._save_ecology(persona_id, {**eco, "recent_meals": meals}, now)
        self.record_activity(persona_id, kind="ecology.cooked", summary=f"在厨房制作了「{meal_title}」", payload=meal)
        return self.get_ecology(persona_id)

    def recent_ecology_highlights(self, persona_id: str, *, within_hours: float = 24.0, now: float | None = None) -> list[str]:
        """Return recent hobby updates only when ecology is enabled for this persona."""
        eco = self.get_ecology(persona_id)
        if not eco.get("enabled"):
            return []
        cutoff = (time.time() if now is None else float(now)) - max(1.0, float(within_hours)) * 3600.0
        highlights = [f"刚在厨房做了「{m['title']}」" for m in (eco.get("recent_meals") or [])
                      if not m.get("autonomous") and float(m.get("at") or 0.0) >= cutoff and str(m.get("title") or "").strip()][:2]
        fb, vp = eco.get("flowerbed") or {}, eco.get("veg_patch") or {}
        if not fb.get("watered_autonomously") and float(fb.get("watered_at") or 0.0) >= cutoff:
            highlights.append(f"阳台的{'、'.join((fb.get('species') or ['花草'])[:2])}刚浇过水（{fb.get('stage') or 'growing'}）")
        if not vp.get("watered_autonomously") and float(vp.get("watered_at") or 0.0) >= cutoff and len(highlights) < 3:
            highlights.append(f"刚打理过{'、'.join((vp.get('crops') or ['绿植'])[:2])}")
        return highlights[:3]

    # ---- Slotless Keepsakes (Gifts & Belongings) + Archive ----

    def get_keepsakes(self, persona_id: str) -> dict[str, Any]:
        rec = self.repo.get_keepsakes(persona_id) or {"persona_id": persona_id, "revision": 1, "slots": {}, "archive": [], "updated_at": 0.0}
        raw_slots = dict(rec.get("slots") or {})
        archive = sorted([_normalize_keepsake_item(a, archived=True) for a in (rec.get("archive") or [])], key=lambda a: float(a.get("archived_at") or a.get("placed_at") or 0.0), reverse=True)
        slot_list = sorted([_normalize_keepsake_item(v, key_hint=str(k), archived=False) for k, v in raw_slots.items()], key=lambda x: float(x.get("placed_at") or 0.0), reverse=True)
        legacy = list((self.store.get_scene(persona_id) or {}).get("keepsakes") or [])
        legacy_items = [_normalize_keepsake_item(it, key_hint=f"legacy_{i}", archived=False) for i, it in enumerate(legacy) if isinstance(it, dict) and str(it.get("title") or "").strip()]
        items = sorted([*slot_list, *legacy_items], key=lambda x: float(x.get("placed_at") or 0.0), reverse=True)
        return {
            "persona_id": persona_id, "revision": rec["revision"], "updated_at": rec["updated_at"],
            "items": items, "slots": raw_slots, "slot_list": slot_list, "archive": archive,
            "legacy_keepsakes": legacy, "available_slots": list(KEEP_SLOTS), "total_count": len(items) + len(archive),
        }

    def place_keepsake(
        self, persona_id: str, *, title: str, summary: str = "", slot: str = "",
        kind: str = "gift", sender: str = "", color: str = "#88a280", umo: str = "", sender_id: str = "",
    ) -> dict[str, Any]:
        clean_title = str(title or "").strip()[:60]
        if not clean_title:
            raise ValueError("礼物或物件标题不能为空")
        cur = self.get_keepsakes(persona_id)
        slots, archive = dict(cur["slots"]), list(cur["archive"])
        now, item_id = time.time(), new_uid("ks_")
        item = {
            "id": item_id, "title": clean_title, "kind": str(kind or "gift")[:32],
            "origin_umo": umo, "origin_sender": sender_id,
            "visibility": "session" if umo else "unconfirmed" if sender_id else "public",
            "sender": str(sender or "").strip()[:60], "summary": str(summary or "").strip()[:240],
            "color": str(color or "#88a280")[:24], "placed_at": now, "slot": str(slot or "").strip()[:40],
        }
        slots[item_id] = item
        self.repo.save_keepsakes(persona_id, int(cur["revision"]) + 1, slots, archive)
        sender_hint = f"（来自 {item['sender']}）" if item["sender"] else ""
        self.record_activity(persona_id, kind="keepsake.placed", summary=f"收下了「{clean_title}」{sender_hint}", payload=item)
        return self.get_keepsakes(persona_id)

    def visible_keepsakes(self, persona_id: str, umo: str, sender_id: str) -> list[dict]:
        from chat_dynamics.sdk.growth import group_scope

        rows = self.get_keepsakes(persona_id)["items"]
        result = []
        for row in rows:
            if row.get("visibility") == "public" or (
                row.get("origin_umo") and row["origin_umo"] == umo
                and (group_scope(umo) or (sender_id and sender_id == row.get("origin_sender")))
            ):
                result.append(row)
            elif row.get("visibility") == "unconfirmed":
                result.append({**row, "sender": "", "summary": "", "origin_sender": ""})
        return result

    def match_relevant_keepsakes(
        self, persona_id: str, *, sender_name: str = "", text: str = "", now: float | None = None, limit: int = 2,
        umo: str = "", sender_id: str = "",
    ) -> list[dict[str, Any]]:
        """Return only keepsakes relevant to current speaker, message keywords, or received within 48h."""
        ts = time.time() if now is None else float(now)
        items = self.visible_keepsakes(persona_id, umo, sender_id)
        if not items:
            return []
        s_clean, t_clean, recent_cutoff = str(sender_name or "").strip().lower(), str(text or "").strip().lower(), ts - 48.0 * 3600.0
        scored: list[tuple[int, float, dict[str, Any]]] = []
        for item in items:
            title, summary, gift_sender = str(item.get("title") or "").strip(), str(item.get("summary") or "").strip(), str(item.get("sender") or "").strip()
            placed_at = float(item.get("placed_at") or 0.0)
            score, reason = 0, ""
            if item.get("origin_sender"):
                if sender_id == item["origin_sender"]:
                    score, reason = 3, "sender"
            elif s_clean and gift_sender:
                gs = gift_sender.lower()
                if gs == s_clean or (len(gs) >= 2 and gs in s_clean) or (len(s_clean) >= 2 and s_clean in gs):
                    score, reason = 3, "sender"
            if t_clean:
                if title and len(title) >= 2 and title.lower() in t_clean:
                    score, reason = max(score, 3), reason or "keyword"
                elif any(tok.lower() in t_clean for tok in _TOKEN_RE.findall(f"{title} {summary}") if len(tok) >= 2):
                    score, reason = max(score, 2), reason or "keyword"
            if recent_cutoff <= placed_at <= ts + 60.0:
                score, reason = max(score, 1), reason or "recent"
            if score > 0:
                scored.append((score, placed_at, {**item, "match_reason": reason}))
        scored.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
        return [entry for _, _, entry in scored[: max(1, int(limit))]]

    def _pop_legacy_keepsake(self, persona_id: str, item_id: str) -> dict[str, Any] | None:
        if not item_id.startswith("legacy_"):
            return None
        try:
            idx = int(item_id.split("_", 1)[1])
        except ValueError:
            return None
        scene = self.store.get_scene(persona_id)
        if not isinstance(scene, dict):
            return None
        legacy = list(scene.get("keepsakes") or [])
        if not (0 <= idx < len(legacy)):
            return None
        removed = legacy.pop(idx)
        scene["keepsakes"] = legacy
        scene["revision"] = int(scene.get("revision") or 1) + 1
        scene["updated_at"] = time.time()
        self.store.save_scene(persona_id, scene["revision"], scene)
        return _normalize_keepsake_item(removed, key_hint=new_uid("ks_"), archived=False)

    def archive_keepsake(self, persona_id: str, *, item_id: str = "", slot: str = "") -> dict[str, Any]:
        cur = self.get_keepsakes(persona_id)
        slots, archive = dict(cur["slots"]), list(cur["archive"])
        if item_id and item_id.startswith("legacy_"):
            popped = self._pop_legacy_keepsake(persona_id, item_id)
            if popped is not None:
                popped["archived"] = True
                popped["archived_at"] = time.time()
                archive.insert(0, popped)
                self.repo.save_keepsakes(persona_id, int(cur["revision"]) + 1, slots, archive)
                self.record_activity(persona_id, kind="keepsake.archived", summary=f"收起了物件「{popped.get('title', item_id)}」", payload={"id": popped.get("id", item_id), "slot": slot})
            return self.get_keepsakes(persona_id)
        target_key = ""
        if item_id:
            target_key = item_id if item_id in slots else next((k for k, v in slots.items() if isinstance(v, dict) and str(v.get("id") or "") == item_id), "")
        elif slot:
            target_key = slot if slot in slots else next((k for k, v in slots.items() if isinstance(v, dict) and str(v.get("slot") or "") == slot), "")
        if target_key and isinstance(slots.get(target_key), dict):
            item = dict(slots.pop(target_key))
            item["archived_at"] = time.time()
            archive.insert(0, item)
            self.repo.save_keepsakes(persona_id, int(cur["revision"]) + 1, slots, archive)
            self.record_activity(persona_id, kind="keepsake.archived", summary=f"收起了物件「{item.get('title', target_key)}」", payload={"id": item.get("id", target_key), "slot": slot})
        return self.get_keepsakes(persona_id)

    def restore_keepsake(self, persona_id: str, *, item_id: str, target_slot: str = "") -> dict[str, Any]:
        cur = self.get_keepsakes(persona_id)
        slots, archive = dict(cur["slots"]), list(cur["archive"])
        idx = next((i for i, a in enumerate(archive) if str(a.get("id") or "") == item_id), -1)
        if idx < 0:
            raise KeyError(f"Archived keepsake not found: {item_id}")
        item = dict(archive.pop(idx))
        item.pop("archived_at", None)
        item.pop("archived", None)
        if target_slot:
            item["slot"] = str(target_slot).strip()[:40]
        key = str(item.get("id") or new_uid("ks_"))
        item["id"], item["placed_at"] = key, time.time()
        slots[key] = item
        self.repo.save_keepsakes(persona_id, int(cur["revision"]) + 1, slots, archive)
        self.record_activity(persona_id, kind="keepsake.restored", summary=f"重新拿出了「{item.get('title', item_id)}」", payload={"id": key})
        return self.get_keepsakes(persona_id)

    def delete_keepsake(self, persona_id: str, *, item_id: str = "", slot: str = "") -> dict[str, Any]:
        if item_id and item_id.startswith("legacy_"):
            self._pop_legacy_keepsake(persona_id, item_id)
            return self.get_keepsakes(persona_id)
        cur = self.get_keepsakes(persona_id)
        slots, archive = dict(cur["slots"]), list(cur["archive"])
        if item_id:
            slots.pop(item_id, None)
            for k in [k for k, v in slots.items() if isinstance(v, dict) and str(v.get("id") or "") == item_id]:
                slots.pop(k, None)
            archive = [a for a in archive if str(a.get("id") or "") != item_id]
        elif slot:
            slots.pop(slot, None)
            for k in [k for k, v in slots.items() if isinstance(v, dict) and str(v.get("slot") or "") == slot]:
                slots.pop(k, None)
        self.repo.save_keepsakes(persona_id, int(cur["revision"]) + 1, slots, archive)
        return self.get_keepsakes(persona_id)
