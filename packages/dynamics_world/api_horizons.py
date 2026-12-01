"""Horizons REST API route handlers (sources, clippings, bookshelf/chapters, candidates, notes, discussions, interests)."""

from __future__ import annotations

import asyncio
import base64
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from .defaults import API_PREFIX, BOOK_STATUSES, HORIZON_SLOT_ID
from .models import DiscussionTopic, StagedInterest
from .services import HORIZON_SOURCE_TEMPLATES, HorizonsService


def _merge(params: dict[str, Any] | None, body: dict[str, Any] | None, kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    q = dict(params or kwargs.get("query") or {})
    b = dict(body or {})
    for k, v in kwargs.items():
        if k not in {"query", "request"} and k not in q:
            q[k] = v
    return q, b


def _pid(q: dict[str, Any], b: dict[str, Any]) -> str:
    return str(b.get("persona_id") or q.get("persona_id") or "default").strip() or "default"


class HorizonsAPIHandlers:
    """Registers and serves all `/api/dynamics/world/horizons/*` REST endpoints."""

    def __init__(self, handle: ExtensionHandle, horizons: HorizonsService) -> None:
        self.handle = handle
        self.horizons = horizons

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
        pid = _pid(q, b)
        return {"ok": True, "data": {"items": self.horizons.list_sources(pid), "slot": self.handle.slots.slot_snapshot(HORIZON_SLOT_ID)}}

    async def mutate_source(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = _pid(q, b)
        action = str(b.get("action") or "add")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.horizons.delete_source(str(b.get("source_id") or ""))}}
        if action in {"update", "toggle"}:
            updated = self.horizons.update_source(
                str(b.get("source_id") or ""),
                name=b.get("name"),
                config=b.get("config") if isinstance(b.get("config"), dict) else None,
                enabled=b.get("enabled"),
            )
            return {"ok": updated is not None, "data": updated}
        if action == "poll":
            return {"ok": True, "data": await self.horizons.poll_persona_sources(pid, force=True)}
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
            _pid(q, b), title=str(b.get("title") or "手动剪报"), text=str(b.get("text") or ""),
            creator=str(b.get("creator") or "剪报"), url=str(b.get("url") or ""),
        )
        return {"ok": True, "data": cand}

    async def list_bookshelf(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        return {"ok": True, "data": {"items": self.horizons.store.list_books(_pid(q, b))}}

    async def list_book_chapters(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        book_id = str(q.get("book_id") or b.get("book_id") or "").strip()
        meta = self.horizons.store.get_book_chapters_meta(book_id)
        if meta is None:
            raise KeyError(f"Book not found: {book_id}")
        return {"ok": True, "data": meta}

    async def get_book_chapter(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        book_id = str(q.get("book_id") or b.get("book_id") or "").strip()
        index = int(q.get("index") if q.get("index") is not None else (b.get("index") or 0))
        ch = self.horizons.store.get_book_chapter(book_id, index)
        if ch is None:
            raise KeyError(f"Chapter {index} not found in book {book_id}")
        return {"ok": True, "data": {"book_id": book_id, "index": index, **ch}}

    async def mutate_bookshelf(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = _pid(q, b)
        action = str(b.get("action") or "upload")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.horizons.store.delete_book(str(b.get("book_id") or ""))}}
        if action == "update_progress":
            book_id = str(b.get("book_id") or "").strip()
            meta = self.horizons.store.get_book_chapters_meta(book_id)
            if meta is None:
                raise KeyError(f"Book not found: {book_id}")
            status = str(b.get("status") or meta["status"])
            if status not in BOOK_STATUSES:
                raise ValueError(f"不支持的书籍状态：{status}")
            ch_idx = max(0, min(int(b.get("chapter_index", meta["chapter_index"])), int(meta["total_chapters"])))
            cont = b.get("continuity") if isinstance(b.get("continuity"), dict) else meta["continuity"]
            self.horizons.store.update_book_progress(book_id, chapter_index=ch_idx, status=status, continuity=cont)
            return {"ok": True, "data": {"book_id": book_id, "chapter_index": ch_idx, "status": status, "continuity": cont}}
        if action == "read_next":
            res = await self.horizons.run_idle_reading_cycle(pid, group_id=str(b.get("group_id") or ""), force=True)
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
        status = str(q.get("status") if q.get("status") is not None else "new")
        limit = int(q.get("limit") or 50)
        items = [c.to_dict() for c in self.horizons.store.list_candidates(_pid(q, b), status=status, limit=limit)]
        return {"ok": True, "data": {"items": items}}

    async def mutate_candidate(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = _pid(q, b)
        cid = str(b.get("candidate_id") or "").strip()
        action = str(b.get("action") or "dismiss")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.horizons.store.delete_candidate(cid)}}
        if action == "dismiss":
            self.horizons.store.set_candidate_status(cid, "skipped")
            return {"ok": True, "data": {"candidate_id": cid, "status": "skipped"}}
        if action == "restore":
            self.horizons.store.set_candidate_status(cid, "new")
            return {"ok": True, "data": {"candidate_id": cid, "status": "new"}}
        if action == "read_now":
            res = await self.horizons.run_idle_reading_cycle(pid, group_id=str(b.get("group_id") or ""), force=True)
            return {"ok": True, "data": res}
        raise ValueError(f"Unsupported candidate action: {action}")

    async def list_notes(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = _pid(q, b)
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
        pid = _pid(q, b)
        action = str(b.get("action") or "read_now")
        if action == "review":
            updated = self.horizons.review_note(
                pid, str(b.get("note_id") or ""), state=str(b.get("state") or "approved"), reason=str(b.get("reason") or "")
            )
            return {"ok": updated is not None, "data": updated}
        if action == "edit":
            updated = self.horizons.edit_note(
                pid, str(b.get("note_id") or ""), title=b.get("title"), digest=b.get("digest"), reflection=b.get("reflection")
            )
            return {"ok": updated is not None, "data": updated}
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.horizons.store.delete_note(str(b.get("note_id") or ""))}}
        result = await self.horizons.run_idle_reading_cycle(pid, group_id=str(b.get("group_id") or ""), force=bool(b.get("force", True)))
        return {"ok": True, "data": result}

    async def list_discussions(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        status = str(q.get("status") if q.get("status") is not None else "")
        items = [d.to_dict() for d in self.horizons.store.list_discussions(_pid(q, b), group_id=str(q.get("group_id") or ""), status=status)]
        return {"ok": True, "data": {"items": items}}

    async def mutate_discussion(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = _pid(q, b)
        action = str(b.get("action") or "create")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.horizons.store.delete_discussion(str(b.get("topic_id") or ""))}}
        if action == "update":
            updated = self.horizons.store.update_discussion(
                str(b.get("topic_id") or ""), topic=b.get("topic"), question=b.get("question"), status=b.get("status")
            )
            return {"ok": updated is not None, "data": updated}
        question = str(b.get("question") or "").strip()[:120]
        if not question:
            raise ValueError("待讨论问题不能为空")
        disc = self.horizons.store.save_discussion(DiscussionTopic(
            persona_id=pid, group_id=str(b.get("group_id") or "").strip(),
            note_id=str(b.get("note_id") or ""), topic=str(b.get("topic") or "随想")[:40], question=question,
        ))
        return {"ok": True, "data": disc.to_dict()}

    async def list_interests(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        return {"ok": True, "data": {"items": self.horizons.list_interests(_pid(q, b))}}

    async def mutate_interest(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q, b = _merge(params, body, kwargs)
        pid = _pid(q, b)
        action = str(b.get("action") or "upsert")
        if action == "delete":
            return {"ok": True, "data": {"deleted": self.horizons.store.delete_interest(str(b.get("interest_id") or ""))}}
        if action == "boost":
            updated = self.horizons.store.boost_interest(str(b.get("interest_id") or ""), delta=float(b.get("delta", 0.8)))
            return {"ok": updated is not None, "data": updated}
        topic = str(b.get("topic") or "").strip()[:30]
        if not topic:
            raise ValueError("兴趣话题不能为空")
        item = self.horizons.store.upsert_interest(StagedInterest(
            persona_id=pid, topic=topic, summary=str(b.get("summary") or "").strip()[:140],
            heat_score=max(0.1, min(5.0, float(b.get("heat_score", 1.2)))),
        ))
        return {"ok": True, "data": item.to_dict(half_life_days=self.horizons.interest_half_life_days)}

    async def list_templates(self, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "data": {"items": HORIZON_SOURCE_TEMPLATES}}
