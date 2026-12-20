"""Scoped attention, revocable links and optional tastes. No model, platform or network calls."""
from __future__ import annotations

import re
from typing import Any

from chat_dynamics.sdk.agency import KINDS, PLACES, SIGNS, labels, words
from chat_dynamics.sdk.growth import group_scope, stamp

DAY = 86400


class AgencyBook:
    def __init__(self, book: Any):
        self.book = book
        self.db = book.store

    def attach(self, goals: list[dict]) -> None:
        if not goals:
            return
        marks = ",".join("?" for _ in goals)
        items = self.db.fetchall(f"SELECT * FROM autonomy_attention WHERE thread_id IN ({marks})",
                                 [g["thread_id"] for g in goals])
        by_id = {item["thread_id"]: item for item in items}
        for g in goals:
            row = by_id.get(g["thread_id"], {})
            g["attention"] = {"pull": row.get("pull", 1), "question": row.get("question", ""),
                              "pause_reason": row.get("pause_reason", ""),
                              "cues": self.db.loads_json(row.get("cues_json", "[]"), []),
                              "plan": self.db.loads_json(row.get("plan_json", "[]"), [])}

    def attention(self, g: dict, body: dict, ts: float) -> None:
        data = body.get("attention")
        if data is None:
            return
        if not isinstance(data, dict):
            raise ValueError("invalid_attention")
        self.attach([g])
        prev = g["attention"]
        pull = data.get("pull", prev["pull"])
        if type(pull) is not int or pull not in range(4):
            raise ValueError("invalid_attention")
        cues = labels(data.get("cues", prev["cues"]))
        plan = labels(data.get("plan", prev["plan"]), 3, 90)
        q = words(data.get("question", prev["question"]), 110, required=False)
        pause = words(data.get("pause_reason", prev["pause_reason"]), 100, required=False)
        self.db.execute("INSERT OR REPLACE INTO autonomy_attention VALUES(?,?,?,?,?,?,?)",
                        (g["thread_id"], pull, q, self.db.dumps_json(cues), pause, self.db.dumps_json(plan), ts))

    def reminders(self, pid: str) -> list[dict]:
        # Only the scheduler receives these keys. A cross-room text prompt is never built.
        rows = self.db.fetchall(
            "SELECT g.umo,g.thread_id,g.revision,g.revisit_at,g.refs_json,t.updated_at,coalesce(a.pull,1) pull,"
            "coalesce(a.cues_json,'[]') cues_json FROM autonomy_goals g JOIN life_threads t USING(thread_id) "
            "LEFT JOIN autonomy_attention a USING(thread_id) WHERE g.persona_id=? AND t.status='active' "
            "AND g.merged_into='' AND g.share_blocked=0 ORDER BY g.revisit_at LIMIT 6", (pid,))
        for r in rows:
            r["refs"] = self.db.loads_json(r.pop("refs_json"), [])
            r["cues"] = self.db.loads_json(r.pop("cues_json"), [])
            r["response"] = self.db.fetchone("SELECT ref,created_at AS at FROM autonomy_responses WHERE persona_id=? "
                                             "AND umo=? AND thread_id=? ORDER BY created_at DESC LIMIT 1",
                                             (pid, r["umo"], r["thread_id"]))
        return rows

    def record_feedback(self, pid: str, target: str, intent: dict, refs: list, ts: float) -> None:
        if not group_scope(target) or not isinstance(refs, list) or len(refs) > 4:
            raise ValueError("invalid_response")
        for ref in refs:
            if not isinstance(ref, str) or not re.fullmatch(r"msg:\d{1,18}:[0-9a-f]{16}", ref):
                raise ValueError("invalid_response")
            self.db.execute("INSERT OR IGNORE INTO autonomy_responses VALUES (?,?,?,?,?,?,?)",
                            (pid, target, intent["source_ref"], intent["payload"]["work_revision"],
                             intent["intent_id"], ref, ts))

    def feedback(self, pid: str, umo: str, since: float) -> list[dict]:
        if not umo:
            return []
        return self.db.fetchall(
            "SELECT r.thread_id,r.ref,r.created_at,r.work_revision,g.umo origin,g.work_title,g.refs_json "
            "FROM autonomy_responses r JOIN autonomy_goals g ON r.thread_id=g.thread_id "
            "JOIN life_threads t ON g.thread_id=t.thread_id WHERE r.persona_id=? AND r.umo=? AND r.created_at>=? "
            "AND g.persona_id=? AND g.umo IN ('',?) AND g.visibility='conversation' AND g.share_blocked=0 "
            "AND t.status IN ('active','completed') AND g.merged_into='' "
            "ORDER BY r.created_at DESC,r.rowid DESC LIMIT 12", (pid, umo, since, pid, umo))

    def items(self, pid: str, umo: str, ts: float, *, history: bool = False, lean: bool = False) -> dict:
        out: dict = {"facets": [], "objects": [], "responses": []}
        if not history and not lean:
            out["responses"] = self.feedback(pid, umo, ts-30*DAY)
            for row in out["responses"]:
                row["refs"] = self.db.loads_json(row.pop("refs_json"), [])
        for kind, table in (("facets", "autonomy_facets"), ("objects", "autonomy_objects")):
            if lean and kind == "objects":
                continue
            sql = (f"SELECT a.* FROM {table} a LEFT JOIN life_threads t ON a.thread_id=t.thread_id "
                   "LEFT JOIN autonomy_goals g ON a.thread_id=g.thread_id WHERE a.persona_id=? AND a.umo=? ")
            if not history:
                sql += ("AND (a.thread_id IS NULL OR (t.status IN ('active','completed') "
                        "AND g.merged_into='' AND g.share_blocked=0)) ")
                sql += "AND a.status='active' " if kind == "facets" else "AND a.archived=0 "
                if lean:
                    sql += "AND a.kind!='pastime' "
            for row in self.db.fetchall(sql+"ORDER BY a.updated_at DESC LIMIT 64", (pid, umo)):
                for key in ("refs", "cues", "supports"):
                    if key+"_json" in row:
                        row[key] = self.db.loads_json(row.pop(key+"_json"), [])
                if kind == "facets":
                    if row["status"] == "active" and row["expires_at"] <= ts:
                        row["status"] = "faded"
                    if not history and row["status"] != "active":
                        continue
                    row["strength"] = round(min(1, max(0, (row["expires_at"]-ts)/(KINDS[row["kind"]]*DAY))), 3)
                if history or self.book.valid_notes(pid, row["refs"]):
                    out[kind].append(row)
        return out

    def _proof(self, g: dict, body: dict) -> list:
        ids = body.get("supports", [])
        if not isinstance(ids, list) or not 2 <= len(ids) <= 4 or any(not isinstance(x, str) for x in ids):
            raise ValueError("insufficient_pattern")
        rows = self.db.fetchall(
            "SELECT e.*,t.status,a.refs_json FROM autonomy_events e JOIN life_threads t USING(thread_id) "
            "JOIN autonomy_goals a USING(thread_id) WHERE e.persona_id=? AND e.umo=? AND t.status IN ('active','completed') "
            "AND a.merged_into='' AND a.share_blocked=0 AND e.operation IN ('read','compare','write','revise','collect',"
            "'consider','reflect','continue_project','wiki_search','link','revisit','browse') AND e.event_id IN ("
            + ",".join("?" for _ in ids)+")", (g["persona_id"], g["umo"], *ids))
        if (len({r["signature"] for r in rows}) != len(ids) or not any(r["thread_id"] == g["thread_id"] for r in rows)
                or any(not set(self.db.loads_json(r["refs_json"], [])) <= set(g["refs"]) for r in rows)):
            raise ValueError("unverified_pattern")
        return ids

    def diary(self, pid: str, body: dict, ts: float) -> dict:
        """Independent pages never enter a project, the public room, or a share proposal."""
        op = body["operation"]
        eid = str(body.get("event_id") or "")
        if not pid or body.get("umo") or op not in {"pastime", "discard", "reconsider"}:
            raise ValueError("private_scope_required")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{5,80}", eid):
            raise ValueError("invalid_event")
        with self.db.transaction() as conn:
            conn.execute("UPDATE autonomy_facets SET revision=revision WHERE facet_id='__lock__'")
            refs = body.get("refs") or []
            if (not isinstance(refs, list) or len(refs) > 48 or not self.book.valid_notes(pid, refs)
                    or any(not ref.startswith("note:") for ref in refs)):
                raise ValueError("invalid_diary_source")
            tid = None
            if op != "pastime":
                old = self.db.fetchone("SELECT * FROM autonomy_facets WHERE persona_id=? AND umo='' "
                                       "AND facet_id=? AND kind='pastime' AND status='active' AND revision=?",
                                       (pid, body.get("facet_id"), body.get("facet_revision")))
                if not old:
                    raise ValueError("diary_changed")
                tid = old["thread_id"]
            result = self.facet({"persona_id": pid, "umo": "", "thread_id": tid, "refs": refs}, body, ts)
            return {"ok": True, "event_id": eid, "operation": op, "result": result}

    def facet(self, g: dict, body: dict, ts: float) -> str:
        op, pid, umo, tid = body["operation"], g["persona_id"], g["umo"], g["thread_id"]
        existing = None
        if op in {"reconsider", "forget", "discard"}:
            existing = self.db.fetchone("SELECT * FROM autonomy_facets WHERE persona_id=? AND umo=? AND facet_id=? "
                                        "AND status='active' AND revision=? AND expires_at>?",
                                        (pid, umo, body.get("facet_id"), body.get("facet_revision"), ts))
            if not existing or existing["thread_id"] != tid:
                raise ValueError("facet_changed")
            if op in {"forget", "discard"}:
                if (op == "discard") != (existing["kind"] == "pastime"):
                    raise ValueError("wrong_facet")
                self.remove(pid, umo, existing["facet_id"], existing["revision"], ts)
                return "已经放下这条私人随记" if op == "discard" else "不再沿用这条自我认识"
            if not set(self.db.loads_json(existing["refs_json"], [])) <= set(g["refs"]):
                raise ValueError("facet_evidence_changed")
        kind = existing["kind"] if existing else op
        if kind not in KINDS:
            raise ValueError("invalid_kind")
        title = words(body.get("topic"), 36)
        content = words(body.get("text"), 160)
        sign = body.get("disposition", "unsure")
        if sign not in SIGNS or (kind == "pastime" and umo):
            raise ValueError("invalid_disposition")
        cues = labels(body.get("cues", []))
        supports = self._proof(g, body) if kind == "pattern" else []
        if kind in {"taste", "mood"} and not body.get("basis"):
            raise ValueError("missing_basis")
        if kind in {"taste", "mood"} and not set(body["basis"]) <= set(g["refs"]):
            raise ValueError("unverified_basis")
        if existing and title != existing["topic"]:
            duplicate = self.db.fetchone("SELECT 1 FROM autonomy_facets WHERE persona_id=? AND umo=? AND kind=? "
                                         "AND topic=? AND status='active' AND expires_at>? AND facet_id!=?",
                                         (pid, umo, kind, title, ts, existing["facet_id"]))
            if duplicate:
                raise ValueError("existing_facet")
        if not existing:
            same = self.db.fetchone("SELECT 1 FROM autonomy_facets WHERE persona_id=? AND umo=? AND kind=? AND topic=? "
                                    "AND status='active' AND expires_at>?", (pid, umo, kind, title, ts))
            if same:
                raise ValueError("existing_facet")
            count = self.db.fetchone("SELECT count(*) n FROM autonomy_facets WHERE persona_id=? AND umo=? "
                                     "AND status='active' AND expires_at>?", (pid, umo, ts))
            if count["n"] >= 24:
                raise ValueError("facet_limit")
        fid = existing["facet_id"] if existing else "f_"+stamp(pid, umo, body["event_id"])
        if not existing and self.db.fetchone("SELECT 1 FROM autonomy_facets WHERE facet_id=?", (fid,)):
            raise ValueError("duplicate_event")
        rev = existing["revision"]+1 if existing else 1
        self.db.execute(
            "INSERT OR REPLACE INTO autonomy_facets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (fid, pid, umo, kind, tid, title, content, sign, self.db.dumps_json(cues), self.db.dumps_json(g["refs"]),
             self.db.dumps_json(supports), rev, "active", existing["created_at"] if existing else ts, ts, ts+KINDS[kind]*DAY))
        return "留下一条只给自己的随记" if kind == "pastime" else "更新了一条可改变的个人偏好或习惯"

    def remove(self, pid: str, umo: str, fid: str, revision: int, ts: float) -> bool:
        return bool(self.db.execute(
            "UPDATE autonomy_facets SET status='withdrawn',content='',topic='',cues_json='[]',revision=revision+1,"
            "updated_at=? WHERE persona_id=? AND umo=? AND facet_id=? AND revision=? AND status='active'",
            (ts, pid, umo, fid, revision)).rowcount)

    def artifact(self, g: dict, body: dict, ts: float) -> str:
        pid, umo, tid = g["persona_id"], g["umo"], g["thread_id"]
        op = body["operation"]
        spot = body.get("position", "album")
        if spot not in PLACES:
            raise ValueError("unknown_place")
        if op == "collect":
            if self.db.fetchone("SELECT count(*) n FROM autonomy_objects WHERE persona_id=? AND umo=? AND archived=0",
                                (pid, umo))["n"] >= 20:
                raise ValueError("collection_full")
            title, text = words(body.get("work_title"), 48), words(body.get("text"), 180)
            oid = "obj_"+stamp(pid, umo, tid, title)
            if self.db.fetchone("SELECT 1 FROM autonomy_objects WHERE object_id=?", (oid,)):
                raise ValueError("object_exists")
            self.db.execute("INSERT INTO autonomy_objects VALUES (?,?,?,?,?,?,?,?,1,0,?)",
                            (oid, pid, umo, tid, title, text, spot, self.db.dumps_json(g["refs"]), ts))
            return "在自己的"+PLACES[spot]+"收藏了创作物《"+title+"》"
        if op == "redesign":
            title, text = words(body.get("work_title"), 48), words(body.get("text"), 180)
            updated = self.db.execute(
                "UPDATE autonomy_objects SET name=?,description=?,refs_json=?,revision=revision+1,updated_at=? "
                "WHERE object_id=? AND persona_id=? AND umo=? AND thread_id=? AND revision=? AND archived=0 "
                "AND (name!=? OR description!=?)",
                (title, text, self.db.dumps_json(g["refs"]), ts, body.get("object_id"), pid, umo, tid,
                 body.get("object_revision"), title, text))
            if not updated.rowcount:
                raise ValueError("object_changed")
            return "重新设计了纪念物《"+title+"》"
        row = self.db.execute("UPDATE autonomy_objects SET position=?,archived=?,revision=revision+1,updated_at=?,"
                              "refs_json=? WHERE object_id=? AND persona_id=? AND umo=? AND thread_id=? "
                              "AND revision=? AND archived=0",
                              (spot, int(op=="shelve"), ts, self.db.dumps_json(g["refs"]), body.get("object_id"),
                               pid, umo, tid, body.get("object_revision")))
        if not row.rowcount:
            raise ValueError("object_changed")
        return "收起了一件藏品" if op=="shelve" else "把藏品移到"+PLACES[spot]
