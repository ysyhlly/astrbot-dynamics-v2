"""Transactional World effects, receipts and revocable public facts for Core autonomy."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from chat_dynamics.sdk.growth import SCHEDULER_RECEIPT, stamp

from ..defaults import API_PREFIX
from .autonomy_state import clock_summary
from .intent_manager import IntentManager
from .life_effects import apply_feelings, perform
from .life_options import DAY, HOUR, Opportunity, inspect_world
from .subsystems import WorldSubsystemsService

logger = logging.getLogger("dynamics_world.life")
_WINDOW = 6 * HOUR
_COOLDOWN = {
    "life_cook": 3 * HOUR,
    "life_invite": DAY,
    "life_story": 2 * HOUR,
    "life_meet": 4 * HOUR,
    "life_water": 8 * HOUR,
    "life_pause": 4 * HOUR,
}
_VISIBLE = (
    " FROM autonomy_life a JOIN life_events e ON e.event_id=a.event_id AND e.persona_id=a.persona_id "
    "AND e.kind='autonomy.'||a.operation AND e.title=a.summary WHERE a.persona_id=? "
)


class _PendingEvents:
    """Do not show an activity in the scene stream until the transaction has committed."""

    def __init__(self) -> None:
        self.items: list[tuple] = []

    def publish(self, *args: Any) -> None:
        self.items.append(args)


class LifeBook:
    def __init__(self, clock: Any, subsystems: Any, config: Any) -> None:
        self.clock = clock
        self.sub = subsystems
        self.config = config
        self.store = clock.store
        self.intents = IntentManager(self.store)

    def enabled(self) -> bool:
        return bool(self.config.effective().get("enabled", True))

    def recent(self, pid: str, now: float, *, public: bool = False) -> list[dict]:
        rows = self.store.fetchall(
            "SELECT a.operation,a.created_at,a.event_id,a.summary,a.public_fact,e.cause_event_id"
            + _VISIBLE
            + "AND a.created_at BETWEEN ? AND ? ORDER BY a.created_at DESC LIMIT 12",
            (pid, now - 2 * DAY, now),
        )
        if not public:
            for row in rows:
                if row["public_fact"] and not self._still_visible(pid, row):
                    row["public_fact"] = ""
            return rows
        return [
            {
                "event_id": row["event_id"],
                "operation": row["operation"],
                "created_at": row["created_at"],
                "fact": row["public_fact"],
            }
            for row in rows
            if row["public_fact"] and self._still_visible(pid, row)
        ]

    def _still_visible(self, pid: str, row: dict) -> bool:
        if row["operation"] in {"life_water", "life_cook", "life_enjoy"}:
            return self.sub.get_ecology(pid, initialize=False)["enabled"]
        if row["operation"] == "life_story":
            data = self.store.fetchone(
                "SELECT detail_json FROM autonomy_life WHERE persona_id=? AND event_id=?", (pid, row["event_id"])
            )
            detail = self.store.loads_json(data["detail_json"], {}) if data else {}
            work = self.store.get_project(detail.get("project_id", ""))
            return bool(work and work.persona_id == pid and work.revision >= int(detail.get("revision", 0)))
        return True

    def valid_offer(self, pid: str, intent: dict) -> bool:
        now = time.time()
        row = self.store.fetchone(
            "SELECT a.operation,a.public_fact,a.event_id"
            + _VISIBLE
            + "AND a.intent_id=? AND a.event_id=? AND a.created_at BETWEEN ? AND ?",
            (pid, intent.get("intent_id"), intent.get("source_ref"), now - _WINDOW, now),
        )
        return bool(
            row
            and row["public_fact"]
            and self.enabled()
            and self._still_visible(pid, row)
            and isinstance(intent.get("payload"), dict)
            and intent["payload"].get("operation") == row["operation"]
            and row["public_fact"] == intent.get("draft_text") == intent.get("topic")
            and intent.get("kind") == "experience"
            and intent.get("audience_scope") == "free"
            and not intent.get("target_umos")
            and not intent.get("target_umo")
        )

    def options(self, pid: str, policy: dict, now: float) -> tuple[dict, dict[str, Opportunity]]:
        if not self.enabled():
            return {"blocked": "world_disabled"}, {}
        state, choices = inspect_world(self.clock, self.sub, pid, now)
        limit = max(0, min(20, int(policy["limit"])))
        gap = max(15, min(1440, int(policy["gap"]))) * 60
        rows = self.store.fetchall(
            "SELECT operation,created_at FROM autonomy_life "
            "WHERE persona_id=? AND created_at>? ORDER BY created_at DESC",
            (pid, now - DAY),
        )
        due = rows[0]["created_at"] + gap if rows else 0
        if limit and len(rows) >= limit:
            due = max(due, rows[limit - 1]["created_at"] + DAY)
        state.update(limit=limit, used=len(rows), left=max(0, limit - len(rows)), next_at=due if due > now else 0)
        if not state["blocked"]:
            if limit <= len(rows):
                state["blocked"] = "daily_limit"
            elif due > now:
                state["blocked"] = "cooldown"
        if state["blocked"]:
            choices.clear()
        for row in rows:
            if now - row["created_at"] < _COOLDOWN.get(row["operation"], 0):
                choices.pop(row["operation"], None)
        return state, choices

    def frame(self, pid: str, policy: dict, now: float) -> dict:
        state, choices = self.options(pid, policy, now)
        if state.get("blocked") == "world_disabled":
            return {**state, "persona_id": pid, "choices": [], "recent": []}
        recent = self.recent(pid, now)
        return {**state, "persona_id": pid, "recent": recent, "choices": [v.menu_item() for v in choices.values()]}

    def _cause(self, pid: str, item: Opportunity) -> str:
        """Link only a verifiable predecessor, never a guess from a narrative or time alone."""
        previous = {
            "life_cook": ("life_water",),
            "life_enjoy": ("life_cook",),
            "life_meet": ("life_invite", "life_accept"),
            "life_story": ("life_story",),
        }.get(item.name)
        if not previous:
            return ""
        target = item.target
        for row in self.store.fetchall(
            "SELECT a.event_id,a.detail_json"
            + _VISIBLE
            + "AND a.operation IN ("
            + ",".join("?" for _ in previous)
            + ") ORDER BY a.created_at DESC LIMIT 32",
            (pid, *previous),
        ):
            old = self.store.loads_json(row["detail_json"], {})
            if item.name == "life_cook":
                linked = old.get("revision") == target["revision"] and bool(
                    set(old.get("new_stock", [])) & set(target["used"])
                )
            elif item.name == "life_story":
                linked = old.get("project_id") == target["project_id"] and old.get("revision") == target["revision"]
            elif item.name == "life_meet":
                linked = old.get("invitation_id") == target["invitation_id"]
            else:
                linked = old.get("meal_id") == target["meal_id"]
            if linked:
                return row["event_id"]
        return ""

    def commit(self, pid: str, body: dict) -> dict:
        """Rebuild the menu under the same write lock as the action, budget and receipt."""
        policy = body["policy"]
        cycle = str(body["cycle_id"])
        op = str(body["name"])
        text = str(body.get("text") or "")
        if not re.fullmatch(r"cyc_[a-zA-Z0-9_-]{1,64}", cycle) or (text and op != "life_story"):
            raise ValueError("invalid_action")
        if policy.get("live") is not True:
            raise ValueError("not_live")
        signature = stamp(body["fingerprint"], text)
        bus = _PendingEvents()
        sub = WorldSubsystemsService(
            self.store,
            bus,
            default_visitor_policy=self.sub.default_visitor_policy,
            default_ecology_enabled=self.sub.default_ecology_enabled,
        )
        with self.store.transaction() as conn:
            # The SDK uses savepoints for nested store operations. Start the
            # outer transaction before any nested write so a later failure undoes all.
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            prev = self.store.fetchone("SELECT * FROM autonomy_life WHERE cycle_id=?", (cycle,))
            if prev:
                if (prev["persona_id"], prev["operation"], prev["fingerprint"]) != (pid, op, signature):
                    raise ValueError("cycle_conflict")
                return self._receipt(prev)
            now = time.time()
            state, choices = self.options(pid, policy, now)
            item = choices.get(op)
            if not item or item.fingerprint != body["fingerprint"]:
                raise ValueError(state.get("blocked") or "life_context_changed")
            effect = perform(self.clock, sub, pid, item, text, now)
            ev = self.clock.record_event(
                pid,
                kind="autonomy." + op,
                title=effect.summary,
                cause_event_id=self._cause(pid, item),
                metadata={"cycle_id": cycle, "operation": op},
                now=now,
            )
            if not bus.items:
                sub.record_activity(
                    pid,
                    kind="project.autonomy" if op == "life_story" else "action.schedule",
                    summary=effect.summary,
                    source="autonomy",
                    payload={"event_id": ev.event_id},
                )
            apply_feelings(self.store, pid, clock_summary(self.clock.get_state(pid), now=now), item, effect, now)
            fact = effect.public_fact if policy.get("share") is True else ""
            iid = ""
            if fact:
                # Do not let repeated everyday tasks crowd out other sources.
                recent = self.store.fetchone(
                    "SELECT 1 FROM autonomy_life WHERE persona_id=? AND operation=? AND intent_id!='' AND created_at>?",
                    (pid, op, now - DAY),
                )
                if not recent:
                    intent = self.intents.create(
                        pid,
                        topic=fact,
                        draft_text=fact,
                        kind="experience",
                        source="life_action",
                        payload={"operation": op},
                        source_ref=ev.event_id,
                        audience_scope="free",
                        heat=0.55,
                        dedupe_key="life:" + ev.event_id,
                        ttl_seconds=_WINDOW,
                        now=now,
                    )
                    iid = intent["intent_id"]
            row = {
                "cycle_id": cycle,
                "persona_id": pid,
                "operation": op,
                "fingerprint": signature,
                "event_id": ev.event_id,
                "summary": effect.summary,
                "public_fact": fact,
                "detail_json": self.store.dumps_json(effect.private),
                "intent_id": iid,
                "created_at": now,
            }
            self.store.execute(
                "INSERT INTO autonomy_life (" + ",".join(row) + ") VALUES (" + ",".join("?" for _ in row) + ")",
                tuple(row.values()),
            )
            self.store.execute("DELETE FROM autonomy_life WHERE persona_id=? AND created_at<?", (pid, now - 90 * DAY))
        for event in bus.items:
            try:
                self.sub.bus.publish(*event)
            except Exception:
                logger.warning("World activity stream unavailable after committed life action", exc_info=True)
        return self._receipt(row)

    @staticmethod
    def _receipt(row: dict) -> dict:
        return {
            "ok": True,
            "name": row["operation"],
            "persona_id": row["persona_id"],
            "cycle_id": row["cycle_id"],
            "event_id": row["event_id"],
            "summary": row["summary"],
            "intent_id": row["intent_id"],
            "created_at": row["created_at"],
        }

    def register(self, handle: Any) -> None:
        async def read(params=None, *, receipt=None, **kw: Any) -> dict:
            if receipt is not SCHEDULER_RECEIPT or handle.disposed:
                return {"ok": False, "reason": "scheduler_only"}
            data = params or {}
            pid = str(data.get("persona_id") or "").strip()
            if not pid:
                return {"ok": False, "reason": "missing_persona"}
            if data.get("view") == "public":
                facts = await self.store.arun(
                    lambda: self.recent(pid, time.time(), public=True) if self.enabled() else []
                )
                return {"ok": True, "persona_id": pid, "facts": facts}
            return {"ok": True, "data": await self.store.arun(lambda: self.frame(pid, data["policy"], time.time()))}

        async def write(body=None, *, receipt=None, **kw: Any) -> dict:
            if receipt is not SCHEDULER_RECEIPT or handle.disposed:
                return {"ok": False, "reason": "scheduler_only"}
            data = body or {}
            pid = str(data.get("persona_id") or "").strip()
            if not pid:
                return {"ok": False, "reason": "missing_persona"}
            try:
                return self.commit(pid, data)
            except (KeyError, ValueError, TypeError) as exc:
                return {"ok": False, "reason": str(exc)[:80]}

        handle.register_api("GET", f"{API_PREFIX}/autonomy/life", read, summary="查询当前可做的生活行动")
        handle.register_api("POST", f"{API_PREFIX}/autonomy/life", write, summary="核验并记录自主生活行动")
