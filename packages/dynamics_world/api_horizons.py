"""Horizons REST API route handlers (sources, clippings, bookshelf/chapters, candidates, notes, discussions, interests)."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from typing import Any

from chat_dynamics.sdk import ExtensionHandle
from chat_dynamics.sdk.growth import group_id as room_id
from chat_dynamics.sdk.growth import group_scope

from .defaults import API_PREFIX, BOOK_STATUSES, HORIZON_SLOT_ID
from .models import DiscussionTopic, StagedInterest
from .services import HORIZON_SOURCE_TEMPLATES, HorizonsService
from .services.autonomy_reading import read_for_autonomy
from .services.visibility import publish


def _merge(params: dict[str, Any] | None, body: dict[str, Any] | None, kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    q = dict(params or kwargs.get("query") or {})
    b = dict(body or {})
    for k, v in kwargs.items():
        if k not in {"query", "request"} and k not in q:
            q[k] = v
    return q, b


def _pid(q: dict[str, Any], b: dict[str, Any]) -> str:
    return str(b.get("persona_id") or q.get("persona_id") or "default").strip() or "default"


def _as_int(val: Any, default: int) -> int:
    if isinstance(val, bool) or val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _as_float(val: Any, default: float) -> float:
    if isinstance(val, bool) or val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


class HorizonsAPIHandlers:
    """Registers and serves all `/api/dynamics/world/horizons/*` REST endpoints."""

    def __init__(
        self,
        handle: ExtensionHandle,
        horizons: HorizonsService,
        *,
        resolve_persona_id: Callable[[dict[str, Any], dict[str, Any]], str] | None = None,
    ) -> None:
        self.handle = handle
        self.horizons = horizons
        self._resolve_pid = resolve_persona_id or _pid

    def register(self) -> None:
        routes = [
            ("GET", f"{API_PREFIX}/horizons/sources", self.list_sources, "获取见闻信息源与激活插槽"),
            ("POST", f"{API_PREFIX}/horizons/sources", self.mutate_source, "添加、编辑、启停、删除或轮询见闻信息源"),
            ("POST", f"{API_PREFIX}/horizons/clippings", self.add_clipping, "添加手动文本或网页剪报"),
            ("GET", f"{API_PREFIX}/horizons/bookshelf", self.list_bookshelf, "获取角色电子书与连载书架"),
            ("POST", f"{API_PREFIX}/horizons/bookshelf", self.mutate_bookshelf, "上传电子书、更新阅读进度、续读或删除书籍"),
            ("GET", f"{API_PREFIX}/horizons/bookshelf/chapters", self.list_book_chapters, "获取电子书章节目录与连载摘要"),
            ("GET", f"{API_PREFIX}/horizons/bookshelf/chapter", self.get_book_chapter, "读取电子书指定章节正文"),
            ("GET", f"{API_PREFIX}/horizons/candidates", self.list_candidates, "获取见闻候选队列"),
            ("POST", f"{API_PREFIX}/horizons/candidates", self.mutate_candidate, "精读、忽略、恢复或删除见闻候选"),
            ("GET", f"{API_PREFIX}/horizons/notes", self.list_notes, "获取阅读手记、衰减兴趣与分群待讨论话题"),
            ("POST", f"{API_PREFIX}/horizons/notes", self.mutate_notes, "触发自主精读、审核、编辑或删除阅读手记"),
            ("GET", f"{API_PREFIX}/horizons/discussions", self.list_discussions, "获取分群待讨论话题列表"),
            ("POST", f"{API_PREFIX}/horizons/discussions", self.mutate_discussion, "新增、更新或删除分群待讨论话题"),
            ("GET", f"{API_PREFIX}/horizons/interests", self.list_interests, "获取带衰减热度的暂存兴趣列表"),
            ("POST", f"{API_PREFIX}/horizons/interests", self.mutate_interest, "新增、强化或删除暂存兴趣"),
            ("GET", f"{API_PREFIX}/horizons/templates", self.list_templates, "获取见闻信息源快捷模板"),
        ]
        for method, path, fn, summary in routes:
            self.handle.register_api(method, path, fn, summary=summary)

    async def list_sources(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        return {"ok": True, "data": {"items": self.horizons.list_sources(pid), "slot": self.handle.slots.slot_snapshot(HORIZON_SLOT_ID)}}

    async def mutate_source(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        action = str(b.get("action") or "add")
        if action == "delete":
            sid = str(b.get("source_id") or "")
            existing = self.horizons.store.get_horizon_source(sid)
            if existing is not None and existing.persona_id != pid:
                raise KeyError("Horizon source not found")
            return {"ok": True, "data": {"deleted": self.horizons.delete_source(sid)}}
        if action in {"update", "toggle"}:
            sid = str(b.get("source_id") or "")
            existing = self.horizons.store.get_horizon_source(sid)
            if existing is None or existing.persona_id != pid:
                raise KeyError("Horizon source not found")
            updated = self.horizons.update_source(
                sid,
                name=b.get("name"),
                config=b.get("config") if isinstance(b.get("config"), dict) else None,
                enabled=b.get("enabled"),
            )
            if updated is None:
                raise KeyError("Horizon source not found")
            return {"ok": True, "data": updated}
        if action == "poll":
            return {"ok": True, "data": await self.horizons.poll_persona_sources(pid, force=True, source_id=str(b.get("source_id") or ""))}
        src = self.horizons.add_source(
            pid,
            source_kind=str(b.get("source_kind") or "rss"),
            name=str(b.get("name") or ""),
            config=b.get("config") if isinstance(b.get("config"), dict) else {},
            provider_id=str(b.get("provider_id") or ""),
        )
        return {"ok": True, "data": src}

    async def add_clipping(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        cand = self.horizons.add_clipping(
            self._resolve_pid(q, b), title=str(b.get("title") or "手动剪报"), text=str(b.get("text") or ""),
            creator=str(b.get("creator") or "剪报"), url=str(b.get("url") or ""),
        )
        return {"ok": True, "data": cand}

    async def list_bookshelf(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        return {"ok": True, "data": {"items": self.horizons.store.list_books(self._resolve_pid(q, b))}}

    def _check_book_owner(self, q: dict, b: dict, book_id: str) -> None:
        if "persona_id" in q or "persona_id" in b:
            owner = self.horizons.store.fetchone(
                "SELECT persona_id FROM horizon_books WHERE book_id=?", (book_id,)
            )
            if not owner or owner["persona_id"] != self._resolve_pid(q, b):
                raise KeyError(f"Book not found: {book_id}")

    async def list_book_chapters(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        book_id = str(q.get("book_id") or b.get("book_id") or "").strip()
        self._check_book_owner(q, b, book_id)
        meta = self.horizons.store.get_book_chapters_meta(book_id)
        if meta is None:
            raise KeyError(f"Book not found: {book_id}")
        return {"ok": True, "data": meta}

    async def get_book_chapter(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        book_id = str(q.get("book_id") or b.get("book_id") or "").strip()
        self._check_book_owner(q, b, book_id)
        index = _as_int(q.get("index") if q.get("index") is not None else b.get("index"), 0)
        ch = self.horizons.store.get_book_chapter(book_id, index)
        if ch is None:
            raise KeyError(f"Chapter {index} not found in book {book_id}")
        return {"ok": True, "data": {"book_id": book_id, "index": index, **ch}}

    async def mutate_bookshelf(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        action = str(b.get("action") or "upload")
        if action == "delete":
            book_id = str(b.get("book_id") or "").strip()
            meta = self.horizons.store.get_book_chapters_meta(book_id)
            if meta is not None and str(meta.get("persona_id") or "") != pid:
                raise KeyError(f"Book not found: {book_id}")
            return {"ok": True, "data": {"deleted": self.horizons.store.delete_book(book_id)}}
        if action == "update_progress":
            book_id = str(b.get("book_id") or "").strip()
            meta = self.horizons.store.get_book_chapters_meta(book_id)
            if meta is None or str(meta.get("persona_id") or "") != pid:
                raise KeyError(f"Book not found: {book_id}")
            status = str(b.get("status") or meta["status"])
            if status not in BOOK_STATUSES:
                raise ValueError(f"不支持的书籍状态：{status}")
            ch_idx = max(0, min(_as_int(b.get("chapter_index"), int(meta["chapter_index"])), int(meta["total_chapters"])))
            if "chapter_index" in b and not b.get("status"):
                status = "finished" if meta["total_chapters"] and ch_idx == meta["total_chapters"] else "reading"
            cont = b.get("continuity") if isinstance(b.get("continuity"), dict) else meta["continuity"]
            self.horizons.store.update_book_progress(book_id, chapter_index=ch_idx, status=status, continuity=cont)
            if ch_idx < meta["chapter_index"] and cont == meta["continuity"]:
                cont = self.horizons.store.verified_continuity(pid, book_id)
            return {"ok": True, "data": {"book_id": book_id, "chapter_index": ch_idx, "status": status, "continuity": cont}}
        if action == "read_next":
            res = await self.horizons.run_idle_reading_cycle(
                pid,
                group_id=str(b.get("group_id") or ""),
                book_id=str(b.get("book_id") or "").strip(),
                force=True,
                autonomous=bool(b.get("autonomous")),
            )
            return {"ok": True, "data": res}

        filename = str(b.get("filename") or "book.txt")
        author = str(b.get("author") or "")
        if b.get("content_base64"):
            raw_b64 = str(b["content_base64"])
            if len(raw_b64) > 28 * 1024 * 1024:
                raise ValueError("电子书 Base64 载荷超出安全上限")

            def _decode_and_store() -> dict[str, Any]:
                try:
                    raw_bytes = base64.b64decode(raw_b64, validate=True)
                except Exception as exc:
                    raise ValueError("无效的 Base64 电子书数据") from exc
                return self.horizons.upload_book(pid, filename=filename, raw_bytes=raw_bytes, author=author)

            book = await asyncio.to_thread(_decode_and_store)
        else:
            raw_bytes = str(b.get("text") or "").encode("utf-8")
            book = await asyncio.to_thread(self.horizons.upload_book, pid, filename=filename, raw_bytes=raw_bytes, author=author)
        return {"ok": True, "data": book}

    async def list_candidates(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        status = str(q.get("status") if q.get("status") is not None else "new")
        limit = max(1, min(_as_int(q.get("limit"), 50), 200))
        offset = max(0, _as_int(q.get("offset"), 0))
        items = [c.to_dict() for c in self.horizons.store.list_candidates(pid, status=status, limit=limit, offset=offset)]
        total = self.horizons.store.count_candidates(pid, status=status)
        return {"ok": True, "data": {"items": items, "total": total, "limit": limit, "offset": offset}}

    async def mutate_candidate(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        cid = str(b.get("candidate_id") or "").strip()
        action = str(b.get("action") or "dismiss")
        if action in {"delete", "dismiss", "restore"}:
            with self.horizons.store.reading_transaction():
                existing_c = self.horizons.store.get_candidate(cid)
                if existing_c is not None and existing_c.persona_id != pid:
                    raise KeyError(f"Candidate not found: {cid}")
                if action == "delete":
                    return {"ok": True, "data": {"deleted": self.horizons.store.delete_candidate(cid)}}
                if not existing_c or (action == "restore" and existing_c.status != "skipped"):
                    raise ValueError("候选已变更，请刷新列表")
                status = "skipped" if action == "dismiss" else "new"
                self.horizons.store.set_candidate_status(cid, status)
                return {"ok": True, "data": {"candidate_id": cid, "status": status}}
        if action == "read_now":
            if not cid:
                raise ValueError("请选择待读候选")
            res = await self.horizons.run_idle_reading_cycle(
                pid, group_id=str(b.get("group_id") or ""), candidate_id=cid, force=True, autonomous=bool(b.get("autonomous"))
            )
            return {"ok": True, "data": res}
        raise ValueError(f"Unsupported candidate action: {action}")

    async def list_notes(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        group_id = str(q.get("group_id") or b.get("group_id") or "")
        return {
            "ok": True,
            "data": {
                "notes": [n.to_dict() for n in self.horizons.store.list_notes(pid, review_state=str(q.get("review_state") or ""))],
                "interests": self.horizons.list_interests(pid),
                "discussions": [d.to_dict() for d in self.horizons.store.list_discussions(pid, group_id=group_id)],
                "candidates": [c.to_dict() for c in self.horizons.store.list_candidates(pid, status="new", limit=30)],
            },
        }

    async def mutate_notes(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        action = str(b.get("action") or "read_now")
        if action == "publish":
            if b.get("confirm_public") is not True:
                raise ValueError("请单独确认向其他会话公开此笔记")
            return {"ok": True, "data": publish(self.horizons.store, pid, str(b.get("note_id") or ""))}
        if action == "review":
            updated = self.horizons.review_note(
                pid, str(b.get("note_id") or ""), state=str(b.get("state") or "approved"), reason=str(b.get("reason") or "")
            )
            if updated is None:
                raise KeyError("Reading note not found")
            if updated.get("reason") == "source_unavailable":
                raise ValueError("阅读来源已变更，不能重新发布这条笔记")
            return {"ok": True, "data": updated}
        if action == "edit":
            updated = self.horizons.edit_note(
                pid, str(b.get("note_id") or ""), title=b.get("title"), digest=b.get("digest"), reflection=b.get("reflection")
            )
            if updated is None:
                raise KeyError("Reading note not found")
            return {"ok": True, "data": updated}
        if action == "delete":
            nid = str(b.get("note_id") or "")
            if self.horizons.store.get_note(pid, nid) is None:
                return {"ok": True, "data": {"deleted": False}}
            return {"ok": True, "data": {"deleted": self.horizons.store.delete_note(nid)}}
        if b.get("autonomous") or b.get("thread_id"):
            return {"ok": True, "data": await read_for_autonomy(self.horizons, pid, b)}
        result = await self.horizons.run_idle_reading_cycle(pid, group_id=str(b.get("group_id") or ""), force=bool(b.get("force", True)))
        return {"ok": True, "data": result}

    async def list_discussions(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        status = str(q.get("status") if q.get("status") is not None else "")
        items = [d.to_dict() for d in self.horizons.store.list_discussions(self._resolve_pid(q, b), group_id=str(q.get("group_id") or ""), status=status)]
        return {"ok": True, "data": {"items": items}}

    async def mutate_discussion(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        action = str(b.get("action") or "create")
        if action in {"delete", "update"}:
            store = self.horizons.store
            tid = str(b.get("topic_id") or "")
            with store.reading_transaction():
                if not store.fetchone("SELECT 1 FROM discussion_topics WHERE persona_id=? AND topic_id=?", (pid, tid)):
                    raise KeyError("Discussion topic not found")
                if action == "delete":
                    return {"ok": True, "data": {"deleted": store.delete_discussion(tid)}}
                updated = store.update_discussion(tid, topic=b.get("topic"), question=b.get("question"), status=b.get("status"))
                return {"ok": True, "data": updated}
        question = str(b.get("question") or "").strip()[:120]
        if not question:
            raise ValueError("待讨论问题不能为空")
        gid = str(b.get("group_id") or "").strip()
        target = str(b.get("umo") or "").strip()
        if group_scope(gid):
            target, gid = gid, room_id(gid)
        if target and not group_scope(target, gid):
            raise ValueError("请核对群号与目标会话")
        disc = self.horizons.store.save_discussion(DiscussionTopic(
            persona_id=pid, group_id=gid or (room_id(target) if target else ""), target_umo=target,
            note_id=str(b.get("note_id") or ""), topic=str(b.get("topic") or "随想")[:40], question=question,
        ))
        return {"ok": True, "data": disc.to_dict()}

    async def list_interests(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        return {"ok": True, "data": {"items": self.horizons.list_interests(self._resolve_pid(q, b))}}

    async def mutate_interest(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = self._resolve_pid(q, b)
        action = str(b.get("action") or "upsert")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.horizons.store.delete_interest(str(b.get("interest_id") or ""))}}
        if action == "boost":
            updated = self.horizons.store.boost_interest(str(b.get("interest_id") or ""), delta=_as_float(b.get("delta"), 0.8))
            if updated is None:
                raise KeyError("Staged interest not found")
            return {"ok": True, "data": updated}
        topic = str(b.get("topic") or "").strip()[:30]
        if not topic:
            raise ValueError("兴趣话题不能为空")
        if b.get("origin_umo"):
            # A repeated chat fragment can reinforce an independently reviewed topic.
            # It must never create a persona-wide quote or replace the approved summary.
            match = next((i for i in self.horizons.list_interests(pid) if i["topic"] == topic), None)
            if not match:
                return {"ok": False, "error": "no_independent_interest"}
            boosted = self.horizons.store.boost_interest(match["interest_id"], delta=0.4)
            return {"ok": bool(boosted), "data": boosted}
        item = self.horizons.store.upsert_interest(StagedInterest(
            persona_id=pid, topic=topic, summary=str(b.get("summary") or "").strip()[:140],
            heat_score=max(0.1, min(5.0, _as_float(b.get("heat_score"), 1.2))),
        ))
        return {"ok": True, "data": item.to_dict(half_life_days=self.horizons.interest_half_life_days)}

    async def list_templates(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "data": {"items": HORIZON_SOURCE_TEMPLATES}}
