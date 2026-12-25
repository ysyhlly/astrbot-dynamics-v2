"""World routes shared by the planner and the operator panel."""

from __future__ import annotations

import time
import uuid
from typing import Any

from chat_dynamics.sdk.growth import SCHEDULER_RECEIPT, group_scope, manuscript, plain

from .defaults import API_PREFIX
from .services.goal_book import GoalBook


def register_goals(handle: Any, book: GoalBook, clock: Any) -> None:
    def _scope(data: dict) -> tuple[str, str]:
        pid, umo = str(data.get("persona_id") or "").strip(), str(data.get("umo") or "").strip()
        if not pid or (umo and not group_scope(umo)):
            raise ValueError("invalid_scope")
        return pid, umo

    async def read(params=None, body=None, query=None, **kwargs: Any) -> dict:
        q = {**(params or {}), **(query or {}), **(body or {}), **kwargs}
        pid, umo = _scope(q)
        view = str(q.get("view") or "frame")

        def load() -> dict:
            if view == "scopes":
                return {"ok": True, "scopes": book.scopes(pid)}
            if view == "cabinet":
                if umo:
                    return {"ok":False, "reason":"personal_cabinet_only"}
                items = book.agency.items(pid, "", time.time())["objects"]
                return {"ok":True, "data":{"persona_id":pid,"objects":[
                    {k:row[k] for k in ("name", "description", "object_id", "position", "revision")} for row in items
                    if not any(r.startswith("msg:") for r in row["refs"])]}}
            if view == "attention":
                if kwargs.get("receipt") is not SCHEDULER_RECEIPT:
                    return {"ok": False}
                return {"ok": True, "items": book.agency.reminders(pid)}
            if view == "validate":
                refs = q.get("refs")
                if not isinstance(refs, list) or len(refs) > 256:
                    return {"ok": False}
                return {"ok": True, "valid": [r for r in refs if isinstance(r, str) and r.startswith("note:")
                                              and book.valid_notes(pid, [r])]}
            if view == "goal":
                goal = book.get(pid, umo, str(q.get("thread_id") or ""))
                return {"ok": True, "goal": goal}
            frame = book.frame(pid, umo, now=time.time(), history=view == "history", lean=view == "reply")
            return {"ok": True, "data": frame}

        return await book.store.arun(load)

    async def mutate(body=None, **kwargs: Any) -> dict:
        data = dict(body or {})
        pid, umo = _scope(data)
        action = data.get("action")
        if action in {"commit", "outcome", "diary"} and kwargs.get("receipt") is not SCHEDULER_RECEIPT:
            return {"ok": False, "reason": "scheduler_receipt_required"}
        if action == "diary":
            try:
                return book.agency.diary(pid, data, time.time())
            except (KeyError, TypeError, ValueError) as exc:
                return {"ok": False, "reason": str(exc)[:80]}
        if action == "outcome":
            try:
                status = book.response_status(pid, umo, str(data.get("intent_id") or ""),
                                              str(data.get("outcome") or ""), time.time(), data.get("refs"),
                                              data.get("work_revision"))
            except ValueError as exc:
                if str(exc) != "invalid_response":
                    raise
                status = "invalid"
            return {"ok": status in {"recorded", "duplicate"}, "status": status}
        if action == "forget_facet":
            return {"ok": book.agency.remove(pid, umo, str(data.get("facet_id") or ""), int(data.get("revision", 0)), time.time())}
        if action in {"enable", "disable", "setback"}:
            ok = book.practices.control(pid, umo, str(data.get("practice_id") or ""), action, time.time())
            return {"ok": ok}
        if action in {"drop", "pause", "resume", "withdraw"}:
            data = {"operation": action, "thread_id": data.get("thread_id"), "revision": data.get("revision"),
                    "reason": "手动调整", "event_id": "manual_" + uuid.uuid4().hex[:16], "after_hours": 1}
        elif action != "commit":
            raise ValueError("unknown_goal_action")
        try:
            # Keep project creation, work receipt and goal revision in one local transaction.
            with book.store.transaction() as conn:
                conn.execute("UPDATE autonomy_goals SET revision=revision WHERE thread_id='__lock__'")
                op = data["operation"]
                if op in {"start_project", "continue_project", "finish_project"}:
                    if umo:
                        raise ValueError("group_project_forbidden")
                    goal = book.get(pid, umo, str(data.get("thread_id") or ""))
                    if op == "start_project":
                        if goal["project_id"]:
                            raise ValueError("already_linked")
                        project = clock.start_project(pid, title=plain(data.get("work_title"), 80),
                                                      outline=plain(data.get("text"), 400), target_parts=3)
                    else:
                        linked = goal["project_id"]
                        previous = book.store.get_project(linked) if linked else None
                        if (not previous or previous.persona_id != pid or previous.status != "active"
                                or data.get("project_revision") != previous.revision):
                            raise ValueError("project_changed")
                        if op == "finish_project":
                            if not previous.parts:
                                raise ValueError("empty_project")
                            project = clock.advance_project(linked, action="finish")
                        else:
                            text = manuscript(data.get("text"))
                            if not text or any(part["text"] == text for part in previous.parts):
                                raise ValueError("invalid_project_text")
                            project = clock.advance_project(linked, action="write", text=text,
                                                            title=plain(data.get("work_title"), 60))
                    data["project_id"] = project.project_id
                    data["result"] = f"《{project.title}》{project.stage}，已写{len(project.parts)}段"
                    if op == "continue_project":
                        data["result"] += " " + project.parts[-1]["text"][:260]
                return book.commit(pid, umo, data)
        except (KeyError, ValueError, TypeError) as exc:
            return {"ok": False, "reason": str(exc)[:80]}

    handle.register_api("GET", f"{API_PREFIX}/autonomy/goals", read, summary="查询本人目标、作品、习惯和方法")
    handle.register_api("POST", f"{API_PREFIX}/autonomy/goals", mutate, summary="版本校验后推进、自主暂停或撤回")
