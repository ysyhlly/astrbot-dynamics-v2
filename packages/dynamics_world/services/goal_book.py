"""Persistent, versioned long-running goals. Only World can acknowledge work or prepare an intent."""

from __future__ import annotations

import re
import time
import uuid
from typing import Any

from chat_dynamics.sdk.agency import EXTRA, KINDS
from chat_dynamics.sdk.growth import group_scope, manuscript, plain, stamp

from .agency_book import AgencyBook
from .goal_practices import Practices
from .intent_manager import IntentManager
from .life_threads import LifeThreadService

_SELECT = (
    "SELECT g.*,t.status,t.title,t.created_at,t.updated_at,t.last_advanced_at FROM autonomy_goals g "
    "JOIN life_threads t ON t.thread_id=g.thread_id AND t.persona_id=g.persona_id WHERE g.persona_id=? AND g.umo=?"
)
_MAX_ACTIVE = 6
_MAX_REFS = 48
_STATUSES = {"pause": "paused", "resume": "active", "finish": "completed", "drop": "dropped"}
_CHANGE = frozenset({"reshape", "combine", "offer", "write", "revise", "consider", "compare", "read",
                     "reflect", "opinion", "distill", "wiki_search", "start_project", "continue_project",
                     "finish_project", "take_snapshot", "plan_tomorrow", "open", "withdraw", "revisit"})


def _required(data: dict, field: str, limit: int = 200) -> str:
    value = plain(data.get(field), limit)
    if not value:
        raise ValueError("invalid_" + field)
    return value


def _note_ref(note: Any) -> str:
    return f"note:{note.note_id}:{stamp(note.title, note.digest, note.reflection, note.watch_mode)}"


def _hydrate(store: Any, row: dict) -> dict:
    goal = dict(row)
    goal["refs"] = store.loads_json(goal.pop("refs_json"), [])
    return goal


class GoalBook:
    def __init__(self, store: Any) -> None:
        self.store = store
        self.threads = LifeThreadService(store)
        self.ledger = IntentManager(store)
        self.practices = Practices(store)
        self.agency = AgencyBook(self)

    def valid_notes(self, pid: str, refs: list[str]) -> bool:
        for ref in refs:
            if not isinstance(ref, str):
                return False
            if ref.startswith("msg:"):
                if not re.fullmatch(r"msg:\d{1,18}:[0-9a-f]{16}", ref):
                    return False
                continue
            if not ref.startswith("note:") or len(ref.split(":")) != 3:
                return False
            note = self.store.get_note(pid, ref.split(":")[1])
            if not note or note.visibility != "public" or note.review_state != "approved" or ref != _note_ref(note):
                return False
        return True

    def get(self, pid: str, umo: str, tid: str) -> dict:
        row = self.store.fetchone(_SELECT + " AND g.thread_id=?", (pid, umo, tid))
        if not row:
            raise ValueError("unknown_goal")
        return _hydrate(self.store, row)

    def list_goals(self, pid: str, umo: str, *, history: bool = False) -> list[dict]:
        sql = _SELECT
        if not history:
            sql += " AND t.status IN ('active','paused','completed')"
        sql += " ORDER BY (t.status='active') DESC, (t.status='paused') DESC,t.updated_at DESC LIMIT ?"
        return [_hydrate(self.store, row) for row in self.store.fetchall(sql, (pid, umo, 60 if history else 16))]

    def scopes(self, pid: str) -> list[str]:
        return [r["umo"] for r in self.store.fetchall(
            "SELECT umo FROM autonomy_goals WHERE persona_id=? UNION SELECT umo FROM autonomy_responses "
            "WHERE persona_id=? UNION SELECT umo FROM autonomy_facets WHERE persona_id=? ORDER BY umo LIMIT 100",
            (pid, pid, pid))]

    def frame(self, pid: str, umo: str, *, now: float, history: bool = False, lean: bool = False) -> dict:
        if not pid or (umo and not group_scope(umo)):
            raise ValueError("invalid_scope")
        notes = []
        if not lean and not history:
            for note in self.store.list_notes(pid, review_state="approved", limit=12):
                if note.visibility != "public":
                    continue
                text = plain(note.digest or note.title, 130)
                if text:
                    notes.append({"ref": _note_ref(note), "kind": note.watch_mode, "text": text,
                                  "title": plain(note.title, 60), "at": note.created_at})
        goals = self.list_goals(pid, umo, history=history)
        self.agency.attach(goals)
        if lean:
            goals = [g for g in goals if g["visibility"] == "conversation" and g["work_text"]]
        practices = [] if lean else self.practices.list(pid, umo, now=now, history=history)
        # Core still revalidates all sources before exposing a lean projection to a reply.
        if not history:
            refs = {r for item in goals + practices for r in item["refs"] if r.startswith("note:")}
            invalid = {r for r in refs if not self.valid_notes(pid, [r])}
            goals = [g for g in goals if not invalid.intersection(g["refs"])]
            practices = [p for p in practices if not invalid.intersection(p["refs"])]
        events = []
        if not lean:
            events = self.store.fetchall(
                "SELECT * FROM autonomy_events WHERE persona_id=? AND umo=? ORDER BY created_at DESC,rowid DESC LIMIT ?",
                (pid, umo, 100 if history else 32),
            )
        extra = self.agency.items(pid, umo, now, history=history, lean=lean)
        return {"persona_id": pid, "umo": umo, "goals": goals, "events": events,
                "notes": notes, "practices": practices, "active_count": self.active_count(pid), **extra}

    def _create(self, pid: str, umo: str, body: dict, ts: float) -> dict:
        title = _required(body, "title", 80)
        motive = _required(body, "motive")
        existing = self.store.fetchone(
            _SELECT + " AND t.title=? AND t.status IN ('active','paused')", (pid, umo, title))
        if existing:
            raise ValueError("duplicate_goal")
        self._check_limit(pid)
        tid = "thr_" + uuid.uuid4().hex[:16]
        self.store.execute(
            "INSERT INTO life_threads(thread_id,persona_id,title,kind,status,origin,created_at,updated_at) "
            "VALUES (?,?,?,'goal','active','self_goal',?,?)", (tid, pid, title, ts, ts),
        )
        self.store.execute(
            "INSERT INTO autonomy_goals(thread_id,persona_id,umo,motive,perspective,next_step,revision) "
            "VALUES (?,?,?,?,?,?,0)", (tid, pid, umo, motive, plain(body.get("perspective")), plain(body.get("next_step"))),
        )
        return self.get(pid, umo, tid)

    def active_count(self, pid: str) -> int:
        row = self.store.fetchone(
            "SELECT count(*) n FROM life_threads WHERE persona_id=? AND origin='self_goal' AND status='active'", (pid,))
        return int((row or {}).get("n", 0))

    def _check_limit(self, pid: str) -> None:
        if self.active_count(pid) >= _MAX_ACTIVE:
            raise ValueError("goal_limit")

    def _save(self, goal: dict, ts: float) -> None:
        names = ("share_blocked", "motive", "perspective", "next_step", "revisit_at", "merged_into", "work_title",
                 "work_text", "work_revision", "shared_revision", "project_id", "visibility")
        updated = self.store.execute(
            "UPDATE autonomy_goals SET " + ",".join(f"{k}=?" for k in names) +
            ",refs_json=?,revision=revision+1 WHERE thread_id=? AND revision=?",
            [*(goal[k] for k in names), self.store.dumps_json(goal["refs"]), goal["thread_id"], goal["revision"]],
        )
        if not updated.rowcount:
            raise ValueError("stale_goal")
        if goal["visibility"] == "private":
            self.store.execute(
                "UPDATE outreach_intents SET status='dropped',drop_reason='work_withdrawn',updated_at=? "
                "WHERE persona_id=? AND source='goal' AND source_ref=? AND status IN ('pending','deferred','claimed')",
                (ts, goal["persona_id"], goal["thread_id"]),
            )
        self.store.execute("UPDATE life_threads SET title=?,status=?,updated_at=? WHERE thread_id=?",
                           (goal["title"], goal["status"], ts, goal["thread_id"]))

    def commit(self, pid: str, umo: str, body: dict, *, now: float | None = None) -> dict:
        ts = time.time() if now is None else float(now)
        op = body["operation"]
        eid = str(body.get("event_id") or "")
        if not pid or (umo and not group_scope(umo)) or not re.fullmatch(r"[a-zA-Z0-9_-]{5,80}", eid):
            raise ValueError("invalid_scope_or_event")
        with self.store.transaction() as conn:
            conn.execute("UPDATE autonomy_goals SET revision=revision WHERE thread_id='__lock__'")
            if self.store.fetchone("SELECT 1 FROM autonomy_events WHERE event_id=?", (eid,)):
                raise ValueError("duplicate_event")
            tid = str(body.get("thread_id") or "")
            if op == "create":
                goal = self._create(pid, umo, body, ts)
                tid = goal["thread_id"]
            else:
                goal = self.get(pid, umo, tid)
                if goal["revision"] != body.get("revision"):
                    raise ValueError("stale_goal")
                if not self.allowed(goal, op):
                    raise ValueError("goal_unavailable")
            refs = list(dict.fromkeys([*goal["refs"], *(body.get("refs") or [])]))
            if (len(refs) > _MAX_REFS or any(r.startswith("msg:") and not umo for r in refs)
                    or not self.valid_notes(pid, refs) and op not in {"pause", "drop", "withdraw"}):
                raise ValueError("source_unavailable")
            goal["refs"] = refs
            reason = plain(body.get("reason"), 160)
            if op in _STATUSES:
                if op == "resume":
                    self._check_limit(pid)
                if op == "finish" and not self._real_work(tid):
                    raise ValueError("no_completed_work")
                goal["status"] = _STATUSES[op]
                if op in {"drop", "pause"}:
                    goal["visibility"] = "private"
                result = reason or _STATUSES[op]
            elif op == "create":
                result = goal["motive"]
            elif op == "reshape":
                goal["title"] = _required(body, "title", 80)
                goal["motive"] = _required(body, "motive")
                goal["visibility"] = "private"
                result = goal["motive"]
            elif op == "combine":
                result = self._combine(goal, body, ts)
            elif op in {"write", "revise"}:
                if (op == "write") != (goal["work_revision"] == 0):
                    raise ValueError("wrong_work_stage")
                text = manuscript(body.get("text"))
                if text == goal["work_text"]:
                    raise ValueError("unchanged_work")
                goal.update(work_title=_required(body, "work_title", 80), work_text=text,
                            work_revision=goal["work_revision"] + 1, visibility="private")
                result = text
            elif op in {"open", "withdraw"}:
                if not goal["work_revision"] or goal["merged_into"] or (op == "open" and goal["share_blocked"]):
                    raise ValueError("no_work")
                goal["visibility"] = "conversation" if op == "open" else "private"
                result = reason or goal["visibility"]
            elif op == "offer":
                result = self._offer(goal, body, ts)
            elif op == "distill":
                result = self.practices.distill(goal, body, ts)
            elif op in set(KINDS) | {"reconsider", "forget", "discard"}:
                result = self.agency.facet(goal, body, ts)
            elif op in {"collect", "arrange", "redesign", "shelve"}:
                result = self.agency.artifact(goal, body, ts)
            elif op in {"browse", "link", "revisit"}:
                result = _required(body, "result", 400)
            elif op in _CHANGE:
                result = _required(body, "result", 400)
                if op in {"start_project", "continue_project", "finish_project"}:
                    if umo or not body.get("project_id"):
                        raise ValueError("invalid_project")
                    goal["project_id"] = body["project_id"]
            else:
                raise ValueError("unknown_operation")
            if op not in {"pause", "drop", "withdraw", "offer", "distill"}:
                for k in ("perspective", "next_step"):
                    if text := plain(body.get(k)):
                        goal[k] = text
            goal["revisit_at"] = ts + 3600 * max(1, min(720, int(body.get("after_hours") or 12)))
            # Close the life thread only after its final entry. Completed work can be shared
            # or archived later without pretending the underlying creative work advanced.
            previous = self.threads.get(tid)
            if previous and previous["status"] != "completed":
                self.threads.advance(tid, stage=op, note=result[:200], evidence_ref=eid, now=ts)
            self._save(goal, ts)
            mid = str(body.get("method_id") or "")
            self.store.execute(
                "INSERT INTO autonomy_events VALUES (?,?,?,?,?,?,?,?,?,?)",
                (eid, tid, pid, umo, op, result, stamp(op, result), goal["work_revision"], mid, ts),
            )
            self.practices.record(goal, op, mid, ts)
            self.agency.attention(goal, body, ts)
            return {"ok": True, "thread_id": tid, "event_id": eid, "operation": op, "revision": goal["revision"] + 1,
                    "work_revision": goal["work_revision"], "result": result[:160]}

    def _real_work(self, tid: str) -> bool:
        return bool(self.store.fetchone(
            "SELECT 1 FROM autonomy_events WHERE thread_id=? AND operation IN "
            "('write','revise','compare','read','wiki_search','continue_project','reflect','take_snapshot','opinion',"
            "'collect','link','pattern','taste','mood','browse') LIMIT 1",
            (tid,)))

    @staticmethod
    def allowed(goal: dict, op: str) -> bool:
        if goal.get("merged_into"):
            return False
        status = goal.get("status")
        if status == "paused":
            return op in {"resume", "drop"}
        if status == "completed":
            return op in {"distill", "open", "withdraw", "offer", "drop"}
        return status == "active" and op != "resume" and op in _CHANGE | EXTRA | set(_STATUSES)

    def _combine(self, goal: dict, body: dict, ts: float) -> str:
        other = self.get(goal["persona_id"], goal["umo"], body.get("other_id", ""))
        if (other["thread_id"] == goal["thread_id"] or other["status"] != "active"
                or other["revision"] != body.get("other_revision")):
            raise ValueError("invalid_merge")
        refs = list(dict.fromkeys(goal["refs"] + other["refs"]))
        if len(refs) > _MAX_REFS or not self.valid_notes(goal["persona_id"], refs):
            raise ValueError("invalid_merge_source")
        goal.update(refs=refs, visibility="private", motive=_required(body, "motive"),
                    share_blocked=int(bool(goal["share_blocked"] or other["share_blocked"])))
        other.update(status="completed", merged_into=goal["thread_id"], visibility="private")
        self.threads.advance(other["thread_id"], stage="merged", note=goal["title"], now=ts)
        self._save(other, ts)
        return goal["motive"]

    def _offer(self, goal: dict, body: dict, ts: float) -> str:
        rev = goal["work_revision"]
        umo = body.get("target_umo", "")
        if (body.get("proactive") is not True or goal["share_blocked"] or not group_scope(umo)
                or (goal["umo"] and umo != goal["umo"]) or rev <= goal["shared_revision"]
                or not goal["work_text"] or goal["merged_into"]):
            raise ValueError("offer_unavailable")
        tid = goal["thread_id"]
        intent = self.ledger.create(
            goal["persona_id"], target_umo=umo, topic=goal["work_title"], draft_text=goal["work_text"][:500],
            kind="work", source="goal", source_ref=tid, audience_scope=f"umo:{umo}", target_umos=[umo],
            payload={"work_revision": rev, "scope": goal["umo"]}, dedupe_key=f"work:{tid}:{rev}",
            now=ts, ttl_seconds=36 * 3600, heat=0.78,
        )
        goal.update(visibility="conversation", shared_revision=rev)
        return intent["intent_id"]

    def response(self, pid: str, target: str, intent_id: str, outcome: str, ts: float, refs: list | None = None) -> bool:
        """Accept only attributed feedback on an actual sent work, once. Silence is not failure."""
        return self.response_status(pid, target, intent_id, outcome, ts, refs) == "recorded"

    def response_status(self, pid: str, target: str, intent_id: str, outcome: str, ts: float,
                        refs: list | None = None, work_revision: int | None = None) -> str:
        if not group_scope(target) or outcome not in {"negative", "replied", "ignored"}:
            return "invalid"
        with self.store.transaction() as conn:
            conn.execute("UPDATE autonomy_goals SET revision=revision WHERE thread_id='__lock__'")
            item = self.ledger.get(intent_id)
            if (not item or item["persona_id"] != pid or item["source"] != "goal"
                    or item["target_umo"] != target or item["target_umos"] != [target]
                    or item["audience_scope"] != f"umo:{target}"):
                return "invalid"
            rev = item["payload"].get("work_revision")
            scope = str(item["payload"].get("scope", ""))
            tid = item["source_ref"]
            if ((scope and scope != target) or type(rev) is not int or rev <= 0
                    or (work_revision is not None and (type(work_revision) is not int or work_revision != rev))):
                return "invalid"
            if item["status"] != "sent":
                return "retry" if item["status"] in {"pending", "deferred", "claimed"} and self.check_offer(pid, item) else "invalid"
            if item["sent_umo"] != target:
                return "invalid"
            eid = ("stop_" if outcome == "negative" else "fb_") + intent_id
            previous = self.store.fetchone("SELECT * FROM autonomy_events WHERE event_id=?", (eid,))
            if previous:
                identity = ("persona_id", "umo", "thread_id", "operation", "signature", "work_revision")
                expected = (pid, scope, tid, "feedback", stamp(intent_id), rev)
                return "duplicate" if tuple(previous[k] for k in identity) == expected else "invalid"
            # A stop supersedes a positive event for this revision only. A late
            # acknowledgement can never reopen a withdrawn or replaced manuscript.
            goal = self.check_offer(pid, item)
            if goal is None:
                return "invalid"
            if outcome == "replied" and refs:
                self.agency.record_feedback(pid, target, item, refs, ts)
            message = {"replied": "有人回应，不代表认可", "ignored": "未确认回应，不推测原因",
                       "negative": "收到明确拒绝，已收起作品并停止分享"}[outcome]
            if outcome == "negative":
                self.store.execute("DELETE FROM autonomy_responses WHERE persona_id=? AND umo=? AND thread_id=?",
                                   (pid, target, tid))
                goal.update(visibility="private", share_blocked=1)
                row = self.store.fetchone(
                    "SELECT method_id FROM autonomy_events WHERE thread_id=? AND work_revision=? "
                    "AND operation IN ('write','revise') ORDER BY created_at DESC LIMIT 1", (tid, rev))
                if row and row["method_id"]:
                    self.practices.control(pid, scope, row["method_id"], "setback", ts)
                self._save(goal, ts)
            self.store.execute("INSERT INTO autonomy_events VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (eid, tid, pid, scope, "feedback", message, stamp(intent_id), rev, "", ts))
            return "recorded"

    def check_offer(self, pid: str, item: dict) -> dict | None:
        payload = item.get("payload") or {}
        scope = str(payload.get("scope") or "")
        try:
            g = self.get(pid, scope, str(item.get("source_ref") or ""))
        except ValueError:
            return None
        target = item.get("target_umo")
        if (not group_scope(target) or (scope and scope != target) or g["visibility"] != "conversation"
                or g["share_blocked"] or g["merged_into"] or g["status"] not in {"active", "completed"}
                or not g["work_revision"] or g["work_revision"] != payload.get("work_revision")
                or item["target_umos"] != [target] or item["audience_scope"] != f"umo:{target}"
                or item["draft_text"] != g["work_text"][:500] or item["topic"] != g["work_title"]
                or not self.valid_notes(pid, g["refs"])):
            return None
        return g
