"""Execute one fresh World offer, with no model calls or external side effects."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from chat_dynamics.sdk.growth import manuscript, plain, terms

from ..models import new_uid
from .autonomy_state import apply_deltas, settle_state
from .life_options import HOUR, Opportunity
from .schedule_rollover import _merge_agenda, _normalize_meter, fmt_hhmm, settle_body_and_active_slot


@dataclass(frozen=True)
class Effect:
    summary: str
    public_fact: str = ""
    private: dict = field(default_factory=dict)
    drives: dict = field(default_factory=dict)


def _edit(clock: Any, pid: str, item: Opportunity, text: str) -> Effect:
    target, writing = item.target, item.writing
    project = clock.store.get_project(target["project_id"])
    if not project or project.persona_id != pid or project.status != "active" or project.revision != target["revision"]:
        raise ValueError("project_changed")
    new = manuscript(text)
    if (
        len(new) < 24
        or new.startswith(("[", "{", "Q:", "以下是", "好的，", "好的,", "当然", "抱歉", "对不起"))
        or re.search(r"<think>|[一二三]、修改|作为(?:一个)?(?:AI|语言模型)|(?:修订|续写)(?:说明|思路)", new)
        or any(plain(new, 1000) == plain(p.get("text", ""), 1000) for p in project.parts)
    ):
        raise ValueError("invalid_project_text")
    section = target["section"]
    revising = target["action"] == "revise"
    if revising:
        original = writing["original"]
        overlap = terms(new).intersection(terms(original))
        if len(new) < len(original) * 0.55 or len(overlap) < min(4, max(1, len(terms(original)) // 8)):
            raise ValueError("unrelated_revision")
    old = dict(project.parts[section - 1]) if revising else {}
    project = clock.advance_project(
        project.project_id, action=target["action"], section=section, text=new, record=False
    )
    verb = "修订" if revising else "续写"
    return Effect(
        f"{verb}了手稿第{section}段，当前共{len(project.parts)}段",
        f"{verb}了一段手稿，还没有定稿",
        {"project_id": project.project_id, "section": section, "previous": old, "revision": project.revision},
        {"curiosity": 2.0, "boredom": -6.0},
    )


def _reschedule(clock: Any, pid: str, item: Opportunity, now: float) -> Effect:
    state = clock.get_state(pid)
    i = next(i for i, s in enumerate(state.daily_plan) if isinstance(s, dict) and s.get("id") == item.target["slot_id"])
    old = state.daily_plan[i]
    rest = item.name == "life_pause"
    label = "放下手头的事，靠着窗边休息一会儿" if rest else "留在家里翻一会儿书"
    changed = {
        **old,
        "activity": label,
        "location": "客厅" if rest else "书房",
        "place_id": "home",
        "activity_code": "resting" if rest else "reading",
        "is_outing": False,
        "mood": "放松",
        "adjusted_by": "autonomy",
    }
    changed.pop("project_id", None)
    replacement = []
    if rest and old["start"] < now:
        replacement.append({**old, "end": now, "end_label": fmt_hhmm(now, state.timezone)})
        changed.update(id=new_uid("rest_"), start=now, start_label=fmt_hhmm(now, state.timezone))
    replacement.append(changed)
    state.daily_plan[i : i + 1] = replacement
    state.agenda = _merge_agenda(state.agenda, replacement)
    if rest:
        settle_body_and_active_slot(state, now=now, is_quiet=False, weather_label="", rolled_over=False)
    state.revision += 1
    clock.store.save_clock(state)
    fact = "因为有些累，给自己留了一段休息时间" if rest else "看天气不适合出门，把稍后的外出改成了在家读书"
    return Effect(fact, fact, {"previous_slot": old, "slot_id": changed["id"]}, {"social_drive": -3.0} if rest else {})


def _eat(clock: Any, sub: Any, pid: str, item: Opportunity, now: float) -> Effect:
    eco = sub.get_ecology(pid)
    meal = next(m for m in eco["recent_meals"] if m.get("id") == item.target["meal_id"])
    if meal.get("status") != "prepared" or not 0 <= now - float(meal["at"]) <= 6 * HOUR:
        raise ValueError("meal_changed")
    meal.update(status="consumed", consumed_at=now)
    sub._save_ecology(pid, eco, now)
    state = clock.get_state(pid)
    tea = meal.get("kind") == "tea"
    settle_body_and_active_slot(state, now=now, is_quiet=False, weather_label="", rolled_over=False)
    # Once eaten, suppress the automatic meal only until this slot ends.
    slot = clock.get_active_slot(pid, now=now)
    state.body["explicit_meal_until"] = float(slot["end"]) if slot and state.activity_code == "eating" else now
    for key, boost in (("hydration", 22 if tea else 8), ("satiety", 0 if tea else 24)):
        state.body[key] = min(100, _normalize_meter(state.body.get(key), 70) + boost)
    fact = "喝了之前泡好的茶" if tea else "吃了之前备好的家常料理"
    state.body["reasons"] = [fact, *state.body.get("reasons", [])[:3]]
    state.revision += 1
    clock.store.save_clock(state)
    sub.record_activity(pid, kind="ecology.consumed", summary=fact, payload={"meal_id": meal["id"]})
    return Effect(fact, fact, {"meal_id": meal["id"]}, {"boredom": -2.0})


def perform(clock: Any, sub: Any, pid: str, item: Opportunity, text: str, now: float) -> Effect:
    op, target = item.name, item.target
    if op == "life_story":
        return _edit(clock, pid, item, text)
    if op in {"life_pause", "life_indoors"}:
        return _reschedule(clock, pid, item, now)
    if op == "life_water":
        before = sub.get_ecology(pid)
        after = sub.water_garden(pid, autonomous=True)
        fact = "给花圃和菜畦浇了水"
        for part, field_name, name in (("flowerbed", "bloom_count", "花材"), ("veg_patch", "harvest_count", "蔬菜")):
            if int(after[part].get(field_name) or 0) > int(before[part].get(field_name) or 0):
                fact += f"，收获了{name}"
        new_stock = [k for k, v in after["pantry"].items() if v and not before["pantry"].get(k)]
        return Effect(fact, fact, {"revision": after["revision"], "new_stock": new_stock}, {"boredom": -4.0})
    if op == "life_cook":
        eco = sub.cook_meal(pid, kind=target["kind"], ingredients=target["used"], autonomous=True)
        dish = eco["recent_meals"][0]
        if not dish["ingredients"]:
            raise ValueError("pantry_changed")
        if dish["kind"] == "tea":
            fact = f"用{dish['ingredients'][0]}泡了一杯茶"
        else:
            state = clock.get_state(pid)
            state.body["explicit_meal_until"] = now + 6 * HOUR
            state.revision += 1
            clock.store.save_clock(state)
            fact = "用储藏室的食材做了一份家常料理"
        return Effect(fact, fact, {"meal_id": dish["id"]}, {"boredom": -3.0})
    if op == "life_enjoy":
        return _eat(clock, sub, pid, item, now)
    if op == "life_invite":
        iid = new_uid("invite_")
        sub.create_invitation(
            pid,
            {"guest": target["resident_id"], "place_id": "home", "scheduled_at": now + 2 * HOUR, "invitation_id": iid},
            autonomous=True,
        )
        return Effect("向一位亲友发出了邀约，尚未收到答复", private={"invitation_id": iid})
    if op in {"life_accept", "life_decline", "life_meet"}:
        status, fact = {
            "life_accept": ("accepted", "答应了亲友的邀约，还没有碰面"),
            "life_decline": ("declined", "婉拒了一次邀约"),
            "life_meet": ("completed", "按约与亲友在家见了面"),
        }[op]
        sub.respond_invitation(pid, target["invitation_id"], status=status, autonomous=True)
        return Effect(
            fact,
            private={"invitation_id": target["invitation_id"]},
            drives={"social_drive": -7.0, "boredom": -4.0} if op == "life_meet" else {},
        )
    raise ValueError("unknown_operation")


def apply_feelings(store: Any, pid: str, clock: dict, item: Opportunity, effect: Effect, now: float) -> None:
    row = store.fetchone("SELECT state_json FROM autonomy_state WHERE persona_id=?", (pid,))
    state = settle_state(store.loads_json(row["state_json"], {}) if row else {}, clock=clock, now=now)
    state = apply_deltas(state, effect.drives, now=now)
    state["reason_codes"] = [*state["reason_codes"][-7:], item.name]
    store.execute(
        "INSERT OR REPLACE INTO autonomy_state(persona_id,state_json,updated_at) VALUES(?,?,?)",
        (pid, store.dumps_json(state), now),
    )
