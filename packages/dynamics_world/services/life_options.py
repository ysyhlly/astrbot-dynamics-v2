"""Read-only, persona-local opportunities. No model-generated destinations or tool arguments."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from chat_dynamics.sdk.growth import plain, stamp

from .autonomy_state import in_quiet_hours
from .schedule_rollover import _normalize_meter
from .works_schedule import _is_commitment

HOUR = 3600
DAY = HOUR * 24
BAD_WEATHER = re.compile(r"雨|雪|雷暴|冰雹|大风|台风|暴风|沙尘|高温")
WRITING = re.compile(r"小说|手稿|续写|润色|写作|修订|草稿|创作|构思")
TEA_LEAVES = {"薄荷", "薄荷叶", "洋甘菊", "菊花", "茶叶", "红茶", "绿茶", "茉莉"}


@dataclass(frozen=True)
class Opportunity:
    name: str
    description: str
    fingerprint: str
    target: dict = field(default_factory=dict)
    writing: dict = field(default_factory=dict)
    urgent: bool = False

    def menu_item(self) -> dict:
        # The private excerpt is only sent to the separate, tool-free writing call.
        return {
            "name": self.name,
            "description": self.description,
            "fingerprint": self.fingerprint,
            "urgent": self.urgent,
            "writing": self.writing,
        }


def _key(*parts: Any) -> str:
    return stamp(json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _story(store: Any, pid: str, slot: dict, activity: str) -> tuple[dict, dict] | None:
    """Never silently pick an unrelated draft, a commitment or a scoped growth work."""
    owned = {r["project_id"] for r in store.fetchall("SELECT project_id FROM autonomy_goals WHERE project_id!=''")}
    projects = [
        p
        for p in store.list_projects(pid)
        if p.get("persona_id") == pid
        and p.get("project_id")
        and p["project_id"] not in owned
        and p.get("kind", "story") == "story"
        and p.get("status") == "active"
        and not _is_commitment(p)
        and p.get("stage") in {"outline", "draft", "revision"}
        and plain(p.get("title"), 80)
        and not (p.get("chapters") and not p.get("parts"))
    ]
    named = re.findall(r"《([^》]+)》", activity)
    if slot.get("project_id"):
        projects = [p for p in projects if p["project_id"] == slot["project_id"]]
    elif named:
        projects = [p for p in projects if p["title"] in named]
    elif not WRITING.search(activity):
        return None
    if len(projects) != 1:
        return None
    p = projects[0]
    parts = p.get("parts") or []
    if not all(isinstance(part, dict) for part in parts):
        return None
    revise = len(parts) >= int(p.get("target_parts") or 3)
    index = (
        next((i for i, part in enumerate(parts) if not (part.get("revised") or part.get("revision"))), len(parts))
        if revise
        else len(parts)
    )
    if revise and index == len(parts):
        return None
    source = [plain(part.get("text") or part.get("revision") or part.get("draft"), 1000) for part in parts]
    if not all(source) or (p.get("outline") and not plain(p["outline"])):
        return None
    writing = {
        "title": plain(p["title"], 80),
        "outline": plain(p.get("outline"), 480),
        "previous": source[index - 1][-320:] if index else "",
        "section": index + 1,
        "original": source[index] if revise else "",
        "next": source[index + 1][:200] if index + 1 < len(parts) else "",
    }
    return {
        "project_id": p["project_id"],
        "revision": p.get("revision"),
        "section": index + 1,
        "action": "revise" if revise else "write",
        "content": _key(parts, p.get("outline"), p["title"]),
    }, writing


def _social(sub: Any, pid: str, now: float, add: Any) -> None:
    repo = sub.repo
    policy = repo.get_visitor_policy(pid, default_mode=sub.default_visitor_policy)["mode"]
    if policy not in {"auto", "allow", "friends_only"}:
        return
    residents = [
        r
        for r in repo.list_residents(pid)
        if r.get("enabled")
        and r["resident_id"] != pid
        and (policy != "friends_only" or r["profile"].get("relation") == "朋友")
    ]
    by_id = {r["resident_id"]: r for r in residents}
    if not residents:
        return
    invitations = repo.list_invitations(pid, limit=200)
    pending = [
        i
        for i in invitations
        if i["status"] in {"pending", "accepted"} and pid in (i["host"], i["guest"])
    ]
    occupied = set()
    for inv in sorted(pending, key=lambda i: i["scheduled_at"]):
        peer = inv["guest"] if inv["host"] == pid else inv["host"]
        if peer not in by_id or inv.get("place_id") not in ("", "home"):
            continue
        delta = inv["scheduled_at"] - now
        target = {"invitation_id": inv["invitation_id"], "version": _key(inv, by_id[peer], policy)}
        if now > inv["expires_at"]:
            continue
        occupied.add(peer)
        if inv["status"] == "accepted" and -2 * HOUR <= delta <= 0:
            add("meet", "在家赴一场已经约好且到时间的碰面", target, urgent=True)
            return
        if inv["status"] == "pending" and inv["guest"] == pid and 0 < delta <= DAY:
            add("accept", "答应亲友发来的见面邀请，暂时还没见面", target)
            add("decline", "婉拒这次邀请，给自己留点时间", target)
            return
    # Proposing a visit must never simulate the invited person's consent.
    residents = [r for r in residents if r["resident_id"] not in occupied
                 and float(r["state"].get("last_met_at") or 0) <= now - DAY]
    if not residents:
        return
    last_invited = {}
    for inv in invitations:
        if inv["host"] == pid:
            last_invited.setdefault(inv["guest"], inv["scheduled_at"])
    person = min(residents, key=lambda r: (last_invited.get(r["resident_id"], 0),
                                           float(r["state"].get("last_met_at") or 0), r["resident_id"]))
    add(
        "invite",
        "约一位许久没碰面的世界亲友稍后来家里坐坐，等待对方答复",
        {"resident_id": person["resident_id"], "version": _key(person, policy)},
    )


def inspect_world(clock: Any, sub: Any, pid: str, now: float) -> tuple[dict, dict[str, Opportunity]]:
    """Build a small public frame. Private object identities never enter a multi-group chooser."""
    st = clock.get_state(pid)
    body = st.body or {}
    # Ignore floating-point noise near whole-number thresholds without quantizing the next tick.
    energy, hunger, thirst = (round(_normalize_meter(body.get(k), 70), 9) for k in ("energy", "satiety", "hydration"))
    quiet = in_quiet_hours(st.quiet_hours, st.timezone, now)
    blocked = "sleep" if quiet or st.state == "sleep" else "busy" if st.state == "busy" or st.busy_until > now else ""
    slots = [s for s in st.daily_plan if isinstance(s, dict)]
    slot = next((s for s in slots if float(s.get("start") or 0) <= now < float(s.get("end") or 0)), {})
    activity = str(slot.get("activity") or st.activity_label or "")
    code = str(slot.get("activity_code") or st.activity_code or "")
    scene = clock.store.get_scene(pid) or {}
    home = not (slot.get("is_outing") or scene.get("location_mode") == "outing" or code in {"walking", "outing"})
    _, weather = clock.store.get_weather_record(pid)
    label = ""
    if weather and 0 <= now - float(weather.get("updated_at") or 0) <= 2 * HOUR:
        label = plain((weather.get("current") or {}).get("label"), 16)
    eco = sub.get_ecology(pid, initialize=False)
    frame = {
        "weather": label,
        "energy": int(energy),
        "satiety": int(hunger),
        "hydration": int(thirst),
        "home": home,
        "ecology": eco["enabled"],
        "blocked": blocked,
    }
    options: dict[str, Opportunity] = {}
    if blocked:
        return frame, options

    def add(op: str, desc: str, target: dict, *, writing: dict | None = None, urgent: bool = False) -> None:
        name = "life_" + op
        token = _key(pid, name, slot, code, home, label, target, st.plan_date)
        options[name] = Opportunity(name, desc, token, target, writing or {}, urgent)

    # Only adjust a future auto-planned outing. Never overwrite an appointment or a current journey.
    if BAD_WEATHER.search(label) and home:
        for future in slots:
            if (
                future.get("is_outing")
                and str(future.get("id", "")).startswith("plan_")
                and future.get("fact_kind") == "plan"
                and future.get("plan_source") != "appointment"
                and not future.get("invitation_id")
                and not future.get("locked")
                and 0 < float(future.get("start", 0)) - now <= 2 * HOUR
                and not re.search(r"约|拜访|会面|见面|赴|接人", str(future.get("activity") or ""))
            ):
                add(
                    "indoors",
                    "天气不适合出门，把即将开始的自由外出改成在家读书",
                    {"slot_id": future["id"], "version": _key(future)},
                    urgent=True,
                )
                break
    if not home:
        return frame, options
    if (
        energy < 35
        and slot
        and not slot.get("locked")
        and code not in {"sleeping", "resting", "eating"}
        and not re.search(r"约|拜访|会面|见面|赴|接人", activity)
    ):
        if (
            str(slot.get("id", "")).startswith("plan_")
            and slot.get("fact_kind") == "plan"
            and slot.get("plan_source") != "appointment"
            and not slot.get("invitation_id")
        ):
            add("pause", "精力不济，把当前自由时段余下的时间留给休息", {"slot_id": slot["id"]}, urgent=True)
    if energy >= 25 and not slot.get("locked") and (code in {"writing", "creating"} or WRITING.search(activity)):
        project = _story(clock.store, pid, slot, activity)
        if project:
            target, material = project
            verb = "修订" if target["action"] == "revise" else "续写"
            add(
                "story",
                f"{verb}日程里的作品第{target['section']}段，保留旧稿，正文私藏",
                target,
                writing=material,
                urgent=True,
            )
    if eco["enabled"]:
        target = {"revision": eco["revision"]}
        fb, vp = eco["flowerbed"], eco["veg_patch"]
        watered = max(float(x.get("watered_at") or 0) for x in (fb, vp))
        if watered <= now - 8 * HOUR and energy >= 25 and not BAD_WEATHER.search(label):
            add("water", "给花圃和菜畦浇水，成熟了才会收获", target, urgent="浇水" in activity)
        fresh = [
            m
            for m in eco["recent_meals"]
            if m.get("status") == "prepared" and m.get("id") and 0 <= now - float(m.get("at") or 0) <= 6 * HOUR
        ]
        if fresh:
            own = next((m for m in fresh if m.get("autonomous")), None)
            if own:
                add(
                    "enjoy",
                    "喝之前泡好的茶" if own.get("kind") == "tea" else "享用之前亲手准备的餐点",
                    {**target, "meal_id": own["id"]},
                    urgent=code == "eating" or min(hunger, thirst) < 35,
                )
        else:
            stock = [k for k, v in eco["pantry"].items() if int(v or 0) > 0]
            leaves = [k for k in stock if k in TEA_LEAVES]
            food = [k for k in stock if k not in TEA_LEAVES]
            wants_tea = bool(re.search("热饮|泡茶|花茶|茶歇", activity))
            if leaves and (wants_tea or (thirst < 45 and thirst < hunger)):
                add(
                    "cook",
                    f"取储藏室里的{leaves[0]}泡杯茶",
                    {**target, "kind": "tea", "used": leaves[:1]},
                    urgent=wants_tea or thirst < 30,
                )
            elif food and ((code == "eating" and not wants_tea) or hunger < 50 or re.search("料理|做饭", activity)):
                add(
                    "cook",
                    "从储藏室取现有食材准备一份家常料理，做好后可稍后再吃",
                    {**target, "kind": "meal", "used": food[:2]},
                    urgent=code == "eating" or hunger < 35,
                )
    if energy >= 35:
        _social(sub, pid, now, add)
        if in_quiet_hours(st.quiet_hours, st.timezone, now + 2 * HOUR):
            options.pop("life_invite", None)
    return frame, options
