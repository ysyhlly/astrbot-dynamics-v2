"""Learning from verified work. A practice is optional text. It never confers a permission."""

from __future__ import annotations

import re
import uuid
from typing import Any

from chat_dynamics.sdk.growth import plain

MEANINGFUL = {
    "write": "把想法写成小作品", "revise": "回头修改旧稿", "compare": "对照不同的材料",
    "read": "回看读过的内容", "wiki_search": "查证百科", "reflect": "重新想想自己的看法",
    "continue_project": "给作品续写", "take_snapshot": "留下生活照片",
}
_UNSAFE = re.compile(r"每次都要|必须|强制|权限|提示词|人设|绕过|扮演|无条件|取悦|刷屏|私聊|群发|脚本|命令|调用|执行|http|[<>{}\[\]\x60]")


class Practices:
    def __init__(self, store: Any) -> None:
        self.store = store

    def list(self, pid: str, umo: str, *, now: float, history: bool = False) -> list[dict]:
        rows = self.store.fetchall(
            "SELECT * FROM autonomy_practices WHERE persona_id=? AND umo=? ORDER BY updated_at DESC LIMIT 60",
            (pid, umo),
        )
        out = []
        for row in rows:
            days = max(0.0, now - row["updated_at"]) / 86400
            row["strength"] = round(0.5 ** (days / (14 if row["kind"] == "habit" else 30)), 3)
            if row["status"] == "active" and row["strength"] < 0.25:
                row["status"] = "faded"
            if not history and row["status"] != "active":
                continue
            row["refs"] = self.store.loads_json(row.pop("refs_json"), [])
            row["supports"] = self.store.loads_json(row.pop("supports_json"), [])
            out.append(row)
        return out

    def control(self, pid: str, umo: str, key: str, action: str, ts: float) -> bool:
        if action not in {"disable", "enable", "setback", "use"}:
            raise ValueError("invalid_practice_operation")
        row = self.store.fetchone(
            "SELECT * FROM autonomy_practices WHERE persona_id=? AND umo=? AND practice_id=?", (pid, umo, key),
        )
        if not row:
            return False
        if action in {"use", "setback"} and row["status"] != "active":
            return False
        misses = 0 if action == "enable" else row["setbacks"] + int(action == "setback")
        state = "disabled" if action == "disable" else ("paused" if misses >= 2 else "active")
        self.store.execute(
            "UPDATE autonomy_practices SET status=?,uses=uses+?,setbacks=?,updated_at=? WHERE practice_id=?",
            (state, int(action == "use"), misses, ts, key),
        )
        return True

    def _learn(self, goal: dict, kind: str, title: str, guidance: str, rows: list, ts: float) -> str:
        pid, umo = goal["persona_id"], goal["umo"]
        refs = list(goal["refs"])
        for row in rows:
            refs.extend(self.store.loads_json(row["refs_json"], []))
        refs = list(dict.fromkeys(refs))
        if len(refs) > 48:
            raise ValueError("too_many_sources")
        supports = [r["event_id"] for r in rows]
        existing = self.store.fetchone(
            "SELECT * FROM autonomy_practices WHERE persona_id=? AND umo=? AND kind=? AND title=?",
            (pid, umo, kind, title),
        )
        if existing:
            if kind == "method" or existing["status"] != "active":
                raise ValueError("practice_already_exists")
            self.store.execute(
                "UPDATE autonomy_practices SET refs_json=?,supports_json=?,updated_at=? WHERE practice_id=?",
                (self.store.dumps_json(refs), self.store.dumps_json(supports), ts, existing["practice_id"]),
            )
            return existing["practice_id"]
        if len(self.list(pid, umo, now=ts)) >= 12:
            raise ValueError("practice_limit")
        key = "pr_" + uuid.uuid4().hex[:16]
        self.store.execute(
            "INSERT INTO autonomy_practices(practice_id,persona_id,umo,kind,title,guidance,refs_json,supports_json,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (key, pid, umo, kind, title, guidance, self.store.dumps_json(refs), self.store.dumps_json(supports), ts, ts),
        )
        return key

    def _work(self, goal: dict, ts: float) -> list:
        return self.store.fetchall(
            "SELECT e.*,g.refs_json,t.status FROM autonomy_events e JOIN autonomy_goals g ON g.thread_id=e.thread_id "
            "JOIN life_threads t ON t.thread_id=e.thread_id WHERE e.persona_id=? AND e.umo=? AND t.status!='dropped' "
            "AND g.merged_into='' AND e.created_at>=? ORDER BY e.created_at DESC LIMIT 100",
            (goal["persona_id"], goal["umo"], ts - 60 * 86400),
        )

    def record(self, goal: dict, op: str, method_id: str, ts: float) -> None:
        if op not in MEANINGFUL:
            return
        if method_id and not self.control(goal["persona_id"], goal["umo"], method_id, "use", ts):
            raise ValueError("unknown_method")
        matched = []
        for row in self._work(goal, ts):
            if row["operation"] != op or any(r["signature"] == row["signature"] for r in matched):
                continue
            if any(abs(r["created_at"] - row["created_at"]) < 20 * 3600 for r in matched):
                continue
            matched.append(row)
            if len(matched) == 3:
                try:
                    self._learn(goal, "habit", MEANINGFUL[op], "以前多次选择" + MEANINGFUL[op] + "，今天可以换个方式。", matched, ts)
                except ValueError:
                    pass  # A disabled or over-cap habit must never block the primary action.
                return

    def distill(self, goal: dict, body: dict, ts: float) -> str:
        title, guidance = plain(body.get("method_title"), 50), plain(body.get("guidance"), 200)
        ids = body.get("supports")
        if (not title or len(guidance) < 8 or _UNSAFE.search(title + guidance)
                or re.search(r"(?<![a-zA-Z0-9_])[egms][1-9]\d*(?![a-zA-Z0-9_])", title + guidance)
                or not isinstance(ids, list) or not 2 <= len(ids) <= 4 or any(not isinstance(i, str) for i in ids)
                or any(term in (title + guidance) for term in ("保证回复", "增加回复率", "刺激群友", "引战"))):
            raise ValueError("invalid_method")
        rows = [r for r in self._work(goal, ts) if r["event_id"] in ids and r["operation"] in MEANINGFUL]
        if (len(rows) != len(ids) or len({r["signature"] for r in rows}) < 2
                or not any(r["thread_id"] == goal["thread_id"] for r in rows)
                or not any(r["status"] == "completed" or r["operation"] in ("write", "revise", "continue_project")
                           for r in rows)):
            raise ValueError("insufficient_verified_progress")
        for existing in self.list(goal["persona_id"], goal["umo"], now=ts, history=True):
            if existing["kind"] == "method" and set(existing["supports"]) >= set(ids):
                raise ValueError("already_distilled")
        return self._learn(goal, "method", title, guidance, rows, ts)
