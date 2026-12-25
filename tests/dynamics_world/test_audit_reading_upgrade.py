"""The v10 Horizons layout and direct offline imports must remain usable."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock

from chat_dynamics.sdk import reset_hub
from dynamics_world.models import ReadingNote
from dynamics_world.runtime import DynamicsWorldRuntime
from dynamics_world.store import WorldSQLiteStore
from dynamics_world.store.schema import SCHEMA_SQL, SCHEMA_V3_SQL, SCHEMA_V7_SQL


def test_v10_horizons_upgrade_and_offline_import(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA_SQL + SCHEMA_V3_SQL + SCHEMA_V7_SQL)
        conn.execute("CREATE TABLE _sdk_schema_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        conn.execute("INSERT INTO _sdk_schema_meta VALUES ('schema_version','10')")
        conn.execute("INSERT INTO horizon_sources VALUES ('src','p','demo','demo','旧订阅','{}','{}',1,0,0,'',10)")
        conn.execute(
            """INSERT INTO horizon_books VALUES ('book','p','旧书','','ebook','reading',1,3,?,?,11)""",
            (json.dumps({"summary": "未经核验"}), json.dumps([{"label": "第一章"}, {"label": "第二章"}])),
        )
        conn.execute(
            """INSERT INTO reading_notes(note_id,persona_id,candidate_id,source_kind,title,digest,reflection,created_at)
               VALUES ('n','p','book','ebook','旧书','内容','旧随感',100)"""
        )
        conn.execute(
            """INSERT INTO life_threads(thread_id,persona_id,title,origin,progress_json,created_at,updated_at)
               VALUES ('t','p','原有阅读兴趣','horizons',?,100,100)""",
            (json.dumps({"entries": [{"at": 100, "stage": "reading:metadata_only", "evidence_ref": "n"}]}),),
        )
        conn.execute("INSERT INTO staged_interests VALUES ('i','p','原有阅读兴趣','旧兴趣',1.2,100)")
        conn.execute("INSERT INTO staged_interests VALUES ('manual','p','人工','原始摘要',1.2,100)")
        conn.execute(
            """INSERT INTO reading_notes(note_id,persona_id,source_kind,title,digest,reflection,review_state,created_at)
               VALUES ('withdrawn','p','rss','撤审旧闻','已撤审','无效随感','revoked',80)"""
        )
        conn.execute(
            """INSERT INTO life_threads(thread_id,persona_id,title,origin,progress_json,created_at,updated_at)
               VALUES ('other','p','混合来源','horizons',?,100,120)""",
            (json.dumps({"entries": [
                {"at": 100, "stage": "reading:metadata_only", "evidence_ref": "n"},
                {"at": 120, "stage": "reading:metadata_only", "evidence_ref": "withdrawn"},
            ]}),),
        )
        conn.execute("INSERT INTO staged_interests VALUES ('mixed','p','混合来源','无效随感',1.8,120)")
        conn.commit()
    finally:
        conn.close()

    store = WorldSQLiteStore(path)
    try:
        assert store.count_reads_since("p", 90) == 1
        assert store.count_reads_since("p", 101) == 0
        mixed = next(i for i in store.list_interests("p") if i.interest_id == "mixed")
        assert (mixed.summary, mixed.heat_score, mixed.last_reinforced_at) == ("旧随感", 1.2, 100)
        assert store.get_book_chapters_meta("book")["chapter_index"] == 1
        assert store.verified_continuity("p", "book") == {}
        src, revision = store.poll_snapshot("p", "src")
        src.cursor = {"page": 1}
        assert store.commit_horizon_poll(src, revision, [])
        assert store.get_horizon_source("src").cursor == {"page": 1}
        note = store.get_note("p", "n")
        note.review_state = "revoked"
        store.save_note(note)
        assert [i.interest_id for i in store.list_interests("p")] == ["manual"]
        # Same SQL path as the offline importer, after schema initialization.
        store.execute(
            """INSERT INTO reading_notes(note_id,persona_id,source_kind,title,digest,reflection,created_at)
               VALUES ('imported','p','rss','迁移','内容','新随感',120)"""
        )
        assert store.count_reads_since("p", 90) == 2
        assert store.delete_note("imported")
        store.close()
        assert store.count_reads_since("p", 90) == 2
        assert store.fetchone("PRAGMA quick_check")["quick_check"] == "ok"
    finally:
        store.close()


def test_no_legacy_summary_without_approved_provenance_in_prompt(tmp_path, monkeypatch):
    reset_hub()
    world = DynamicsWorldRuntime(db_path=tmp_path / "world.db")
    try:
        world.store.execute(
            "INSERT INTO horizon_books VALUES ('old','p','旧书','','ebook','reading',1,2,?,?,10)",
            (json.dumps({"summary": "不能当作已核验前情"}), json.dumps([{}, {"label": "第二章", "text": "星夜"}])),
        )
        world.store.save_note(ReadingNote(persona_id="p", candidate_id="old", source_kind="ebook", review_state="rejected"))
        chat = AsyncMock(return_value='{"worth_recording":false}')
        monkeypatch.setattr(world.handle.hub.llm, "chat", chat)
        result = asyncio.run(world.horizons.run_idle_reading_cycle("p", book_id="old", force=True))
        assert result["reason"] == "not_worth_recording"
        assert "已核验前文摘要" not in chat.await_args.args[0]
        assert "不能当作已核验前情" not in chat.await_args.args[0]
    finally:
        world.dispose()
        reset_hub()
