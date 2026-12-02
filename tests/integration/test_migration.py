"""Integration tests for tools/migrate_v1_to_v2.py against real v2 stores."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from chat_dynamics.store.session_store import CoreSessionStore
from dynamics_memory.store.memory_store import UnifiedMemoryStore
from dynamics_world.store.world_store import WorldSQLiteStore
from visual_media.store.visual_store import VisualStore

ROOT = Path(__file__).resolve().parents[2]


def _load_migrator() -> Any:
    mod_name = "dynamics_tool_migrate_v1_to_v2"
    spec = importlib.util.spec_from_file_location(mod_name, ROOT / "tools" / "migrate_v1_to_v2.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _seed_v1_fixture(v1_root: Path) -> None:
    (v1_root / "config").mkdir(parents=True, exist_ok=True)
    # 1. Core v1 config (including legacy keys to drop)
    (v1_root / "config" / "astrbot_plugin_chat_dynamics_config.json").write_text(
        json.dumps({
            "enable": True,
            "takeover_groups": ["10001"],
            "bot_names": ["Mika"],
            "reply_probability_threshold": 65,
            "show_advanced_options": True,
            "narrative_all_groups": True,
        }),
        encoding="utf-8",
    )

    # 2. dynamics_memory (livingmemory.db)
    mem_dir = v1_root / "plugin_data" / "astrbot_plugin_dynamics_memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(mem_dir / "livingmemory.db") as conn:
        conn.execute(
            "CREATE TABLE memory_atoms (id TEXT PRIMARY KEY, atom_type TEXT, content TEXT, entities TEXT, "
            "importance REAL, confidence REAL, created_at REAL, last_accessed_at REAL, ttl_days REAL, "
            "status TEXT, reinforcement_count INTEGER, decay_type TEXT, session_id TEXT, persona_id TEXT)"
        )
        conn.execute(
            "INSERT INTO memory_atoms VALUES ('a1', 'factual', 'Alice loves matcha latte', '[\"Alice\"]', "
            "0.8, 0.9, 1700000000, 1700000100, 60, 'active', 2, 'exponential', 'qq:group:10001', 'mika')"
        )
        conn.execute("CREATE TABLE graph_nodes (id TEXT PRIMARY KEY, label TEXT)")
        conn.execute("INSERT INTO graph_nodes VALUES ('g1', 'dropped-graph-node')")

    # 3. dynamics_learning (learning.sqlite3)
    learn_dir = v1_root / "plugin_data" / "astrbot_plugin_dynamics_learning"
    learn_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(learn_dir / "learning.sqlite3") as conn:
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, group_id TEXT, user_id TEXT, name TEXT, text TEXT, ts REAL)")
        conn.execute("INSERT INTO messages VALUES (1, 'qq:group:10001', 'u1', 'Alice', 'Good morning everyone!', 1700000200)")
        conn.execute("CREATE TABLE entries (id TEXT PRIMARY KEY, body TEXT)")
        conn.execute(
            "INSERT INTO entries VALUES ('t1', ?)",
            (json.dumps({"scope": "qq:group:10001", "persona": "mika", "category": "slang", "key": "greeting", "phrase": "早安"}),),
        )

    # 4. group_chronicle (history.sqlite3)
    chron_dir = v1_root / "plugin_data" / "astrbot_plugin_group_chronicle"
    chron_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(chron_dir / "history.sqlite3") as conn:
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, umo TEXT, status TEXT, payload TEXT, event_at REAL, updated REAL)")
        conn.execute(
            "INSERT INTO events VALUES (1, 'qq:group:10001', 'admitted', ?, 1700000300, 1700000300)",
            (json.dumps({"kind": "milestone", "title": "First Meetup", "detail": "Group met online", "importance": 3}),),
        )
        conn.execute("CREATE TABLE culture_entries (id INTEGER PRIMARY KEY, umo TEXT, name TEXT, status TEXT, payload TEXT, updated REAL)")
        conn.execute(
            "INSERT INTO culture_entries VALUES (1, 'qq:group:10001', 'matcha_time', 'admitted', ?, 1700000300)",
            (json.dumps({"kind": "meme", "meaning": "Afternoon tea break"}),),
        )
        conn.execute("CREATE TABLE reports (id INTEGER PRIMARY KEY, umo TEXT, cache_key TEXT, entry TEXT, created REAL)")
        conn.execute(
            "INSERT INTO reports VALUES (1, 'qq:group:10001', 'vol1', ?, 1700000400)",
            (json.dumps({"volume_no": 1, "title": "Vol 1", "content": "Chronicle text"}),),
        )
        conn.execute("CREATE TABLE hides (umo TEXT, uid TEXT, event_id TEXT)")
        conn.execute("INSERT INTO hides VALUES ('qq:group:10001', 'u99', '')")

    # 5. dynamics_world (narrative.sqlite3)
    w_dir = v1_root / "plugin_data" / "astrbot_plugin_dynamics_world"
    w_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(w_dir / "narrative.sqlite3") as conn:
        conn.execute("CREATE TABLE lives (identity TEXT PRIMARY KEY, scope TEXT, revision INTEGER, state TEXT, updated REAL)")
        conn.execute("INSERT INTO lives VALUES ('mika', 'global', 1, ?, 1700000500)", (json.dumps({"phase": "idle", "mood": "calm"}),))
        conn.execute("CREATE TABLE events (event_id TEXT PRIMARY KEY, identity TEXT, umo TEXT, occurred REAL, payload TEXT, created REAL)")
        conn.execute("INSERT INTO events VALUES ('ev1', 'mika', 'qq:group:10001', 1700000500, ?, 1700000500)", (json.dumps({"title": "Morning Walk", "detail": "Walked in park"}),))
        conn.execute("CREATE TABLE intents (intent_id TEXT PRIMARY KEY, identity TEXT, umo TEXT, payload TEXT, status TEXT, expires REAL, updated REAL)")
        conn.execute("INSERT INTO intents VALUES ('in1', 'mika', 'qq:group:10001', ?, 'pending', 1800000000, 1700000500)", (json.dumps({"topic": "park", "draft_text": "Saw cherry blossoms!"}),))

    # 6. dynamics_horizons (horizons.sqlite3)
    h_dir = v1_root / "plugin_data" / "astrbot_plugin_dynamics_horizons"
    h_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(h_dir / "horizons.sqlite3") as conn:
        conn.execute("CREATE TABLE books (book_id TEXT PRIMARY KEY, identity TEXT, source_kind TEXT, title TEXT, creator TEXT, chapter_cursor INTEGER, total_chapters INTEGER, status TEXT, meta_json TEXT, updated_at REAL)")
        conn.execute("INSERT INTO books VALUES ('b1', 'mika', 'ebook', 'Dune', 'Frank Herbert', 2, 10, 'reading', '{}', 1700000600)")
        conn.execute("CREATE TABLE candidate_items (candidate_id TEXT PRIMARY KEY, source_id TEXT, external_id TEXT, identity TEXT, source_kind TEXT, title TEXT, creator TEXT, summary TEXT, raw_url TEXT, published_at REAL, content_ready INTEGER, full_text TEXT)")
        conn.execute("INSERT INTO candidate_items VALUES ('c1', 's1', 'ext1', 'mika', 'rss', 'AI News', 'Editor', 'Summary', 'https://example.com/1', 1700000600, 1, 'Full article')")
        conn.execute("CREATE TABLE reading_logs (log_id TEXT PRIMARY KEY, identity TEXT, source_kind TEXT, citation_json TEXT, raw_url TEXT, digest TEXT, reflection TEXT, fact_kind TEXT, created_at REAL)")
        conn.execute("INSERT INTO reading_logs VALUES ('l1', 'mika', 'rss', ?, 'https://example.com/1', 'Short digest', 'Interesting!', 'external_media', 1700000600)", (json.dumps({"title": "AI News", "creator": "Editor"}),))
        conn.execute("CREATE TABLE discussion_questions (question_id TEXT PRIMARY KEY, identity TEXT, log_id TEXT, topic TEXT, question TEXT, status TEXT)")
        conn.execute("INSERT INTO discussion_questions VALUES ('q1', 'mika', 'l1', 'AI', 'What do you think?', 'open')")

    # 7. visual_media (emoji.db + visual_library.sqlite3 + media_behavior.sqlite3 + jobs.sqlite3)
    v_dir = v1_root / "plugin_data" / "astrbot_plugin_visual_media"
    (v_dir / "memes").mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(v_dir / "memes" / "emoji.db") as conn:
        conn.execute("CREATE TABLE emoji (path TEXT PRIMARY KEY, hash TEXT, phash TEXT, category TEXT, desc TEXT, overlay_text TEXT, emotions_json TEXT, character TEXT, scope_mode TEXT, origin_target TEXT, width INTEGER, height INTEGER, format TEXT, bytes INTEGER, is_favorite INTEGER, use_count INTEGER, last_used_at INTEGER, created_at INTEGER)")
        conn.execute("INSERT INTO emoji VALUES ('memes/happy.png', 'abc123def4567890', 'ff00', 'reaction', 'happy cat', 'yay', '[\"happy\"]', 'mika', 'public', '', 128, 128, 'png', 2048, 1, 3, 1700000700, 1700000000)")
        conn.execute("CREATE TABLE emoji_tag (path TEXT, tag TEXT)")
        conn.execute("INSERT INTO emoji_tag VALUES ('memes/happy.png', 'cat')")
        conn.execute("CREATE TABLE emoji_scene (path TEXT, scene TEXT)")
        conn.execute("INSERT INTO emoji_scene VALUES ('memes/happy.png', 'celebrate')")
    with sqlite3.connect(v_dir / "visual_library.sqlite3") as conn:
        conn.execute("CREATE TABLE profiles (key TEXT PRIMARY KEY, data TEXT)")
        conn.execute("INSERT INTO profiles VALUES ('mika', ?)", (json.dumps({"name": "Mika", "appearance": "silver hair", "references": ["ref1.png"]}),))
    with sqlite3.connect(v_dir / "media_behavior.sqlite3") as conn:
        conn.execute("CREATE TABLE preferences (scope TEXT, member TEXT, data TEXT, updated REAL)")
        conn.execute("INSERT INTO preferences VALUES ('qq:group:10001', 'mika', ?, 1700000700)", (json.dumps({"frequency": "high", "auto_collect": True}),))
    with sqlite3.connect(v_dir / "jobs.sqlite3") as conn:
        conn.execute("CREATE TABLE jobs (job_id TEXT PRIMARY KEY, state TEXT, request_json TEXT, result_json TEXT, error_message TEXT, created_at REAL, updated_at REAL)")
        conn.execute("INSERT INTO jobs VALUES ('j1', 'done', ?, ?, '', 1700000700, 1700000710)", (json.dumps({"mode": "generate", "prompt": "cat tea"}), json.dumps({"output_paths": ["out.png"]})))


def test_migration_dry_run_execute_idempotent_and_backup(tmp_path: Path) -> None:
    migrator = _load_migrator()
    v1_root = tmp_path / "v1"
    v2_root = tmp_path / "v2"
    _seed_v1_fixture(v1_root)

    # 1. Dry-run creates nothing in v2_root and reports exact counts
    dry = migrator.migrate_all(v1_root, v2_root, dry_run=True)
    assert not v2_root.exists()
    assert dry["domains"]["core"]["config_migrated"] is True
    assert dry["domains"]["memory"]["memories"] == 1
    assert dry["domains"]["memory"]["evidence"] == 1
    assert dry["domains"]["memory"]["chronicle_events"] == 1
    assert dry["domains"]["world"]["horizon_books"] == 1
    assert dry["domains"]["visual"]["stickers"] == 1

    # 2. Real migration writes valid v2 SQLite DBs readable by the real v2 Store classes
    res1 = migrator.migrate_all(v1_root, v2_root, dry_run=False)
    assert res1["backup_dir"] is None
    assert res1["domains"]["memory"]["memories"] == 1
    assert res1["domains"]["world"]["reading_notes"] == 1
    assert res1["domains"]["visual"]["stickers"] == 1

    core_cfg = json.loads((v2_root / "config" / "chat_dynamics_config.json").read_text(encoding="utf-8"))
    assert core_cfg["presence_knob"] == "sensible"
    assert "narrative_all_groups" not in core_cfg

    core_store = CoreSessionStore(v2_root / "chat_dynamics" / "chat_dynamics.db")
    core_store.init()
    try:
        assert core_store.fetchone("SELECT key FROM core_kv WHERE key = 'config_override'") is not None
    finally:
        core_store.close()

    mem_store = UnifiedMemoryStore(v2_root / "dynamics_memory" / "dynamics_memory.db")
    mem_store.init()
    try:
        assert len(mem_store.fetchall("SELECT * FROM memories")) == 1
        assert len(mem_store.fetchall("SELECT * FROM memories_fts")) == 1
        assert len(mem_store.fetchall("SELECT * FROM evidence")) == 1
        assert len(mem_store.fetchall("SELECT * FROM learning_traits")) == 1
        assert len(mem_store.fetchall("SELECT * FROM chronicle_events")) == 1
        assert len(mem_store.fetchall("SELECT * FROM chronicle_culture")) == 1
        assert len(mem_store.fetchall("SELECT * FROM chronicle_volumes")) == 1
        assert len(mem_store.fetchall("SELECT * FROM privacy_hides")) == 1
    finally:
        mem_store.close()

    world_store = WorldSQLiteStore(v2_root / "dynamics_world" / "dynamics_world.db")
    try:
        assert world_store.get_clock("mika").persona_id == "mika"
        assert len(world_store.fetchall("SELECT * FROM life_events")) == 1
        assert len(world_store.fetchall("SELECT * FROM outreach_intents")) == 1
        assert len(world_store.fetchall("SELECT * FROM horizon_books")) == 1
        assert len(world_store.fetchall("SELECT * FROM horizon_candidates")) == 1
        assert len(world_store.fetchall("SELECT * FROM reading_notes")) == 1
        assert len(world_store.fetchall("SELECT * FROM discussion_topics")) == 1
    finally:
        world_store.close()

    vis_store = VisualStore(v2_root / "visual_media" / "visual_media.sqlite3")
    vis_store.init()
    try:
        stickers = vis_store.fetchall("SELECT * FROM stickers")
        assert len(stickers) == 1
        assert json.loads(stickers[0]["tags_json"]) == ["cat"]
        assert len(vis_store.fetchall("SELECT * FROM character_profiles")) == 1
        assert len(vis_store.fetchall("SELECT * FROM media_preferences")) == 1
        assert len(vis_store.fetchall("SELECT * FROM generation_jobs")) == 1
    finally:
        vis_store.close()

    # 3. Second run creates automatic backup AND is 100% idempotent (zero duplicate rows!)
    res2 = migrator.migrate_all(v1_root, v2_root, dry_run=False)
    assert res2["backup_dir"] is not None and Path(res2["backup_dir"]).exists()
    assert res2["domains"]["memory"]["memories"] == 0
    assert res2["domains"]["memory"]["skipped_duplicates"] >= 5
    assert res2["domains"]["world"]["horizon_books"] == 0
    assert res2["domains"]["visual"]["stickers"] == 0

    mem_store2 = UnifiedMemoryStore(v2_root / "dynamics_memory" / "dynamics_memory.db")
    mem_store2.init()
    try:
        assert len(mem_store2.fetchall("SELECT * FROM memories")) == 1
        assert len(mem_store2.fetchall("SELECT * FROM evidence")) == 1
        assert len(mem_store2.fetchall("SELECT * FROM chronicle_events")) == 1
    finally:
        mem_store2.close()


def test_migration_live_astrbot_layout_active_json_and_nested_visual_dbs(tmp_path: Path) -> None:
    migrator = _load_migrator()
    v1_root = tmp_path / "v1_live"
    v2_root = tmp_path / "v2_live"

    # World active.json generation layout with JSON tuple identity, worldbook_store.json, diary, maps, weather, scenes, keepsakes
    w_base = v1_root / "plugin_data" / "astrbot_plugin_dynamics_world"
    gen_dir = w_base / "import-d17a794e"
    gen_dir.mkdir(parents=True)
    (w_base / "active.json").write_text(json.dumps({"generation": "import-d17a794e"}), encoding="utf-8")
    (gen_dir / "worldbook_store.json").write_text(
        json.dumps({
            "books": {
                "wb1": {
                    "id": "wb1",
                    "name": "魔女审判世界书",
                    "enabled": True,
                    "entries": [{"uid": "e1", "name": "规则", "keys": ["审判"], "content": "内容"}],
                }
            },
            "cards": {
                "c1": {"id": "c1", "name": "夏目安安", "persona_id": "wb_natsuume_anan", "description": "宅居少女"}
            },
        }),
        encoding="utf-8-sig",
    )
    tuple_id = '["wb_natsuume_anan","wb_natsuume_anan"]'
    with sqlite3.connect(gen_dir / "narrative.sqlite3") as conn:
        conn.execute("CREATE TABLE lives (identity TEXT PRIMARY KEY, revision INTEGER, state TEXT, updated REAL)")
        conn.execute("INSERT INTO lives VALUES (?, 5, '{\"activity\":\"用餐\",\"mood\":\"开心\"}', 1700000500)", (tuple_id,))
        conn.execute("CREATE TABLE events (event_id TEXT PRIMARY KEY, identity TEXT, occurred REAL, payload TEXT)")
        conn.execute("INSERT INTO events VALUES ('ev_gen', ?, 1700000500, '{\"title\": \"Gen Event\"}')", (tuple_id,))
        conn.execute("CREATE TABLE diary (entry_id TEXT PRIMARY KEY, identity TEXT, occurred REAL, text TEXT, fact_kind TEXT)")
        conn.execute("INSERT INTO diary VALUES ('d1', ?, 1700000510, '今天在书房写小说。', 'fiction')", (tuple_id,))
        conn.execute("CREATE TABLE world_maps (identity TEXT PRIMARY KEY, revision INTEGER, document TEXT, created REAL)")
        conn.execute("INSERT INTO world_maps VALUES (?, 1, '{\"seed\":\"20261111-anan\"}', 1700000500)", (tuple_id,))
        conn.execute("CREATE TABLE world_weather_cache (cache_key TEXT PRIMARY KEY, payload TEXT, updated REAL)")
        conn.execute("INSERT INTO world_weather_cache VALUES ('met|22,114', '{\"temp\":24.5}', 1700000500)")
        conn.execute("CREATE TABLE world_scene_state (identity TEXT PRIMARY KEY, revision INTEGER, state TEXT)")
        conn.execute("INSERT INTO world_scene_state VALUES (?, 2, '{\"places\":{}}')", (tuple_id + "|virtual",))
        conn.execute("CREATE TABLE world_cabin_homes (world_key TEXT PRIMARY KEY, payload TEXT)")
        conn.execute("INSERT INTO world_cabin_homes VALUES ('default', '{\"style\":\"cottage\"}')")
        conn.execute("CREATE TABLE world_keepsakes (identity TEXT PRIMARY KEY, slots TEXT, archive TEXT)")
        conn.execute("INSERT INTO world_keepsakes VALUES (?, '{\"vase\":{\"title\":\"鲜花\"}}', '[]')", (tuple_id,))
        conn.execute("CREATE TABLE commitments (commitment_id TEXT PRIMARY KEY, identity TEXT, umo TEXT, payload TEXT, status TEXT)")
        conn.execute("INSERT INTO commitments VALUES ('cmt1', ?, '', '{\"description\":\"写完草稿给对方看\"}', 'committed')", (tuple_id,))
        conn.execute("CREATE TABLE world_positions (identity TEXT PRIMARY KEY, revision INTEGER, state TEXT)")
        conn.execute("INSERT INTO world_positions VALUES (?, 1, '{\"place_id\":\"p1\"}')", (tuple_id,))
        conn.execute("CREATE TABLE world_environment (identity TEXT PRIMARY KEY, revision INTEGER, settings TEXT)")
        conn.execute("INSERT INTO world_environment VALUES (?, 1, '{\"mode\":\"real\",\"climate\":\"temperate\"}')", (tuple_id,))

    # Horizons sources & staged_interests with tuple identity
    h_base = v1_root / "plugin_data" / "astrbot_plugin_dynamics_horizons"
    h_base.mkdir(parents=True)
    with sqlite3.connect(h_base / "horizons.sqlite3") as conn:
        conn.execute("CREATE TABLE sources (source_id TEXT PRIMARY KEY, identity TEXT, source_kind TEXT, name TEXT, enabled INTEGER, config_json TEXT, cursor_json TEXT, last_poll_at REAL, cooldown_until REAL, last_error TEXT, created_at REAL)")
        conn.execute("INSERT INTO sources VALUES ('s1', ?, 'bilibili', '综合热门', 1, '{}', '{}', 0, 0, '', 1700000000)", (tuple_id,))
        conn.execute("CREATE TABLE staged_interests (interest_id TEXT PRIMARY KEY, identity TEXT, topic TEXT, summary TEXT, heat_score REAL, last_reinforced_at REAL)")
        conn.execute("INSERT INTO staged_interests VALUES ('i1', ?, '写作', '写小说', 1.0, 1700000000)", (tuple_id,))

    # Memory documents + chronicle biographies & chronicles.json
    m_base = v1_root / "plugin_data" / "astrbot_plugin_dynamics_memory"
    m_base.mkdir(parents=True)
    with sqlite3.connect(m_base / "livingmemory.db") as conn:
        conn.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY, doc_id TEXT, text TEXT, metadata TEXT, created_at TEXT, updated_at TEXT)")
        conn.execute("INSERT INTO documents VALUES (1, 'doc1', '一起讨论照片整理', '{\"session_id\":\"qq:group:6205\",\"persona_id\":\"mika\"}', '2026-05-26 00:25:42', '2026-05-26 00:25:42')")

    # Learning member + active=False status mapping + Chronicle approved->admitted status mapping
    l_base = v1_root / "plugin_data" / "astrbot_plugin_dynamics_learning"
    l_base.mkdir(parents=True)
    with sqlite3.connect(l_base / "learning.sqlite3") as conn:
        conn.execute("CREATE TABLE entries (id TEXT PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO entries VALUES ('e_mem', ?)", (json.dumps({"scope": "qq:group:6205", "member": "u_alice", "category": "slang", "key": "k1", "active": False}),))

    c_base = v1_root / "plugin_data" / "astrbot_plugin_group_chronicle"
    (c_base / "chronicles").mkdir(parents=True)
    with sqlite3.connect(c_base / "history.sqlite3") as conn:
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, umo TEXT, status TEXT, payload TEXT, event_at REAL, updated REAL)")
        conn.execute("INSERT INTO events VALUES (1, 'qq:group:6205', 'approved', '{\"title\":\"批准事件\"}', 1700000000, 1700000000)")
        conn.execute("INSERT INTO events VALUES (2, 'qq:group:6205', 'merged', '{\"title\":\"合并事件\"}', 1700000000, 1700000000)")
        conn.execute("CREATE TABLE reports (id INTEGER PRIMARY KEY, umo TEXT, cache_key TEXT, entry TEXT, created REAL)")
        conn.execute(
            "INSERT INTO reports VALUES (1, 'qq:group:6205', 'legacy:1', ?, 1700000000)",
            (json.dumps({"archive": True, "biographies": [{"sender_id": "u1", "sender_name": "鹿耳呢", "text": "# 鹿耳呢 传记"}]}),),
        )
    (c_base / "chronicles" / "chronicles.json").write_text(
        json.dumps({"qq:group:6205|2026-W32": {"umo": "qq:group:6205", "iso_year": 2026, "iso_week": 32, "created_at": 1700000000, "chronicle_text": "# W32 周志"}}),
        encoding="utf-8-sig",
    )

    # Visual memes/cache/emoji.db and v2/jobs.sqlite3 layout
    v_base = v1_root / "plugin_data" / "astrbot_plugin_visual_media"
    (v_base / "memes" / "cache").mkdir(parents=True)
    (v_base / "v2").mkdir(parents=True)
    with sqlite3.connect(v_base / "memes" / "cache" / "emoji.db") as conn:
        conn.execute("CREATE TABLE emoji (path TEXT PRIMARY KEY, hash TEXT, category TEXT, desc TEXT)")
        conn.execute("INSERT INTO emoji VALUES ('memes/a.png', 'deadbeef12345678', 'reaction', 'nice')")
    with sqlite3.connect(v_base / "v2" / "jobs.sqlite3") as conn:
        conn.execute("CREATE TABLE jobs (job_id TEXT PRIMARY KEY, state TEXT, request_json TEXT, result_json TEXT, error_message TEXT, created_at TEXT, updated_at TEXT)")
        conn.execute(
            "INSERT INTO jobs VALUES ('j_v2', 'done', '{\"prompt\": \"tea\"}', '{}', '', "
            "'2026-11-11T14:46:07.300390+00:00', '2026-11-11T14:46:17Z')"
        )

    (v_base / "memes" / "character_info.json").write_text(
        json.dumps({"anan": {"name": "夏目安安", "desc": "银白长发蓝紫眼"}}),
        encoding="utf-8-sig",
    )
    (v_base / "generation_history.json").write_text(
        json.dumps({"version": 1, "items": [{"id": "hist_1", "prompt": "starry night", "created_at": "2026-11-11T10:00:00Z"}]}),
        encoding="utf-8-sig",
    )
    (v1_root / "config").mkdir(parents=True)
    # Write with UTF-8 BOM (\xef\xbb\xbf) matching real AstrBot config files
    (v1_root / "config" / "astrbot_plugin_chat_dynamics_config.json").write_text(
        json.dumps({"enable": True, "reply_probability_threshold": 80, "takeover_groups": ["999"]}),
        encoding="utf-8-sig",
    )

    res = migrator.migrate_all(v1_root, v2_root, astrbot_layout=True)
    assert res["domains"]["core"]["config_migrated"] is True
    assert res["domains"]["core"]["config_keys"] == 3
    assert res["domains"]["memory"]["documents"] == 1
    assert res["domains"]["memory"]["chronicle_biographies"] == 1
    assert res["domains"]["memory"]["chronicle_volumes"] == 1
    assert res["domains"]["world"]["worldbooks"] == 1
    assert res["domains"]["world"]["character_cards"] == 1
    assert res["domains"]["world"]["creative_projects"] == 1
    assert res["domains"]["world"]["life_events"] == 1
    assert res["domains"]["world"]["diary_events"] == 1
    assert res["domains"]["world"]["world_maps"] == 1
    assert res["domains"]["world"]["weather_cache"] == 1
    assert res["domains"]["world"]["room_scenes"] == 1
    assert res["domains"]["world"]["horizon_sources"] == 1
    assert res["domains"]["world"]["staged_interests"] == 1
    assert res["domains"]["visual"]["stickers"] == 1
    assert res["domains"]["visual"]["characters"] == 1
    assert res["domains"]["visual"]["jobs"] == 2

    # Verify Learning member/archived and Chronicle approved->admitted / merged->archived mappings
    mstore = UnifiedMemoryStore(v2_root / "plugin_data" / "astrbot_plugin_dynamics_memory" / "dynamics_memory.db")
    mstore.init()
    try:
        traits = mstore.fetchall("SELECT member_id, status FROM learning_traits")
        assert traits == [{"member_id": "u_alice", "status": "archived"}]
        cevs = {r["title"]: r["status"] for r in mstore.fetchall("SELECT title, status FROM chronicle_events")}
        assert cevs == {"批准事件": "admitted", "合并事件": "archived"}
    finally:
        mstore.close()

    # Verify normalized persona_id (not JSON tuple!) in World store
    wstore = WorldSQLiteStore(v2_root / "plugin_data" / "astrbot_plugin_dynamics_world" / "dynamics_world.db")
    try:
        assert wstore.get_clock("wb_natsuume_anan").activity_label == "用餐"
        assert len(wstore.list_worldbooks()) == 1
        assert len(wstore.list_cards()) == 1
        assert wstore.get_map("wb_natsuume_anan") is not None
        assert wstore.get_scene("wb_natsuume_anan") is not None
        assert len(wstore.list_horizon_sources("wb_natsuume_anan")) == 1
    finally:
        wstore.close()

    assert (v2_root / "plugin_data" / "astrbot_plugin_chat_dynamics" / "chat_dynamics.db").exists()
    assert (v2_root / "plugin_data" / "astrbot_plugin_visual_media" / "visual_media.sqlite3").exists()
    core_cfg_out = v2_root / "config" / "astrbot_plugin_chat_dynamics_config.json"
    assert core_cfg_out.exists()
    parsed_core = json.loads(core_cfg_out.read_text(encoding="utf-8"))
    assert parsed_core["presence_knob"] == "quiet"
    assert parsed_core["takeover_groups"] == ["999"]


def test_world_supplement_migrates_stories_notes_schedule_body_and_keyframes_idempotently(tmp_path: Path) -> None:
    migrator = _load_migrator()
    v1_root = tmp_path / "v1"
    v2_root = tmp_path / "v2"

    w_base = v1_root / "plugin_data" / "astrbot_plugin_dynamics_world"
    gen_dir = w_base / "gen1"
    gen_dir.mkdir(parents=True)
    (w_base / "active.json").write_text(json.dumps({"generation": "gen1"}), encoding="utf-8")
    tid = '["wb_natsuume_anan","wb_natsuume_anan"]'

    scene_state = {
        "items": {
            "item_pad": {
                "id": "item_pad",
                "name": "随身素描本",
                "notes": [
                    {"id": "n_outline", "title": "不肯问答案的猫", "text": "故事大纲正文", "created_at": 1794710000.0},
                    {"id": "n_d1", "title": "不肯问答案的猫", "text": "第一段初稿内容", "created_at": 1794710100.0},
                    {"id": "n_r1", "title": "不肯问答案的猫", "text": "第一段修订稿内容", "created_at": 1794710200.0},
                    {"id": "n_free", "title": "未命名记录", "text": "随手记下的零散灵感", "created_at": 1794710300.0},
                ],
            }
        },
        "projects": {
            "project_cat": {
                "id": "project_cat",
                "title": "不肯问答案的猫",
                "status": "completed",
                "stage": "completed",
                "target_parts": 1,
                "outline": {"item_id": "item_pad", "record_id": "n_outline"},
                "parts": [
                    {
                        "number": 1,
                        "title": "不肯问答案的猫",
                        "draft": {"item_id": "item_pad", "record_id": "n_d1"},
                        "revision": {"item_id": "item_pad", "record_id": "n_r1"},
                    }
                ],
                "created_at": 1794710000.0,
                "updated_at": 1794710200.0,
            }
        },
    }
    life_state = {
        "activity": "用餐",
        "plan_date": "2026-12-01",
        "subjective_state": "肚子空得发慌，先吃午饭",
        "plan": [{"id": "p1", "start": 1796054460.0, "end": 1796077800.0, "activity": "深夜熟睡", "fact_kind": "plan"}],
    }
    life_doc = {
        "body": {"energy": 0.93, "satiety": 0.15, "hydration": 0.53, "reasons": []},
        "growth": {"gardening": {"sessions": 22}, "writing": {"sessions": 11}},
        "agenda": [{"id": "a1", "start": 1794906000.0, "end": 1794913200.0, "activity": "写一段故事", "status": "planned"}],
    }

    with sqlite3.connect(gen_dir / "narrative.sqlite3") as conn:
        conn.execute("CREATE TABLE lives (identity TEXT PRIMARY KEY, revision INTEGER, state TEXT, updated REAL)")
        conn.execute("INSERT INTO lives VALUES (?, 1, ?, 1796099000.0)", (tid, json.dumps(life_state, ensure_ascii=False)))
        conn.execute("CREATE TABLE world_scene_state (identity TEXT PRIMARY KEY, revision INTEGER, state TEXT)")
        conn.execute("INSERT INTO world_scene_state VALUES (?, 1, ?)", (tid + "|virtual", json.dumps(scene_state, ensure_ascii=False)))
        conn.execute("CREATE TABLE world_life_documents (identity TEXT PRIMARY KEY, revision INTEGER, state TEXT)")
        conn.execute("INSERT INTO world_life_documents VALUES (?, 1, ?)", (tid, json.dumps(life_doc, ensure_ascii=False)))
        conn.execute("CREATE TABLE world_timeline_keyframes (id TEXT PRIMARY KEY, identity TEXT, occurred REAL, kind TEXT, payload TEXT)")
        conn.execute("INSERT INTO world_timeline_keyframes VALUES ('kf1', ?, 1796099082.0, 'ambient', '{\"clock_label\":\"12:24\",\"weather_label\":\"多云\"}')", (tid,))

    # Pre-seed a live v2 DB with an existing live life_event + old commitment + live clock state
    db_path = v2_root / "plugin_data" / "astrbot_plugin_dynamics_world" / "dynamics_world.db"
    wstore = WorldSQLiteStore(db_path)
    try:
        wstore.execute(
            "INSERT INTO life_events(event_id, persona_id, kind, title, detail, occurred_at) VALUES ('live_ev1', 'wb_natsuume_anan', 'chat', 'Live Event', 'Keep me', 1796100000.0)"
        )
        wstore.execute(
            "INSERT INTO creative_projects(project_id, persona_id, title, status, stage, project_json, updated_at) VALUES ('cmt_1', 'wb_natsuume_anan', '写完给对方看', 'active', 'draft', '{\"project_id\":\"cmt_1\"}', 1796000000.0)"
        )
        wstore.execute(
            "INSERT INTO persona_clock(persona_id, state_json, updated_at) VALUES ('wb_natsuume_anan', '{\"persona_id\":\"wb_natsuume_anan\",\"state\":\"idle\",\"mood\":\"平静\"}', 1796100000.0)"
        )
    finally:
        wstore.close()

    # Run --world-supplement-only twice -> preserves live_ev1 & live clock.state, populates stories/notes/schedule/body/keyframes idempotently!
    r1 = migrator.migrate_all(v1_root, v2_root, astrbot_layout=True, world_supplement_only=True)
    assert r1["domains"]["world_supplement"]["written_stories"] == 1
    assert r1["domains"]["world_supplement"]["commitments_tagged"] == 1
    assert r1["domains"]["world_supplement"]["carrier_notes"] == 4
    assert r1["domains"]["world_supplement"]["daily_plan_items"] == 1
    assert r1["domains"]["world_supplement"]["agenda_items"] == 1
    assert r1["domains"]["world_supplement"]["timeline_keyframes"] == 1

    r2 = migrator.migrate_all(v1_root, v2_root, astrbot_layout=True, world_supplement_only=True)
    assert r2["backup_dir"] is not None

    wstore2 = WorldSQLiteStore(db_path)
    try:
        assert len(wstore2.fetchall("SELECT * FROM life_events WHERE event_id = 'live_ev1'")) == 1
        projs = {r["project_id"]: json.loads(r["project_json"]) for r in wstore2.fetchall("SELECT project_id, project_json FROM creative_projects")}
        cat = projs["project_cat"]
        assert cat["kind"] == "story" and cat["carrier_name"] == "随身素描本"
        assert [c["stage"] for c in cat["chapters"]] == ["concept", "draft", "revision"]
        assert cat["chapters"][2]["text"] == "第一段修订稿内容"
        assert projs["cmt_1"]["kind"] == "commitment" and projs["cmt_1"]["stage"] == "commitment"

        scene = json.loads(wstore2.fetchone("SELECT scene_json FROM room_scenes WHERE persona_id = 'wb_natsuume_anan'")["scene_json"])
        assert len(scene["carrier_notes"]) == 4
        assert any(n["id"] == "n_free" and n["linked_project_id"] == "" for n in scene["carrier_notes"])

        clock = json.loads(wstore2.fetchone("SELECT state_json FROM persona_clock WHERE persona_id = 'wb_natsuume_anan'")["state_json"])
        assert clock["state"] == "idle"  # Live state preserved!
        assert clock["plan_date"] == "2026-12-01"
        assert clock["subjective_state"] == "肚子空得发慌，先吃午饭"
        assert len(clock["daily_plan"]) == 1
        assert len(clock["agenda"]) == 1
        assert clock["body"]["energy"] == 0.93
        assert clock["growth"]["gardening"]["sessions"] == 22
        assert clock["timeline_keyframes"][0]["clock_label"] == "12:24"
    finally:
        wstore2.close()


def test_supplement_all_configs_world_v4_memory_relations_and_visual_governance(tmp_path: Path) -> None:
    migrator = _load_migrator()
    v1_root = tmp_path / "v1_all"
    v2_root = tmp_path / "v2_all"

    # 1. Seed v1 configs across all 4 domains (including BOM + nested keys + secret)
    (v1_root / "config").mkdir(parents=True)
    (v1_root / "config" / "astrbot_plugin_chat_dynamics_config.json").write_text(
        json.dumps({"enable": True, "debounce_base_cooldown": 5.5, "chars_per_second": 9.0, "reply_probability_threshold": 40}),
        encoding="utf-8-sig",
    )
    (v1_root / "config" / "astrbot_plugin_dynamics_memory_config.json").write_text(
        json.dumps({"recall_engine": {"max_k": 14}, "provider_settings": {"embedding_provider_id": "emb-v1"}}),
        encoding="utf-8-sig",
    )
    (v1_root / "config" / "astrbot_plugin_dynamics_learning_config.json").write_text(
        json.dumps({"enabled": True, "analysis_interval": 900}),
        encoding="utf-8-sig",
    )
    (v1_root / "config" / "astrbot_plugin_dynamics_world_config.json").write_text(
        json.dumps({"max_entries": 12, "max_inject_chars": 3600}),
        encoding="utf-8-sig",
    )
    (v1_root / "config" / "astrbot_plugin_visual_media_config.json").write_text(
        json.dumps({
            "memes": {"steal_meme": True, "embedding_provider_id": "vis-emb"},
            "generation": {"provider_settings": {"provider": "openai", "api_key": "v1-old-key"}},
            "media": {"make_meme_daily_limit": 25},
        }),
        encoding="utf-8-sig",
    )

    # 2. Seed v1 World v4 tables + avatar-models
    w_base = v1_root / "plugin_data" / "astrbot_plugin_dynamics_world"
    gen_dir = w_base / "gen_v4"
    gen_dir.mkdir(parents=True)
    (w_base / "active.json").write_text(json.dumps({"generation": "gen_v4"}), encoding="utf-8")
    (w_base / "avatar-models" / "selections").mkdir(parents=True)
    (w_base / "avatar-models" / "catalog.json").write_text(
        json.dumps({"m1": {"id": "m1", "name": "鲸鱼娘", "format": "bbmodel"}}),
        encoding="utf-8-sig",
    )
    (w_base / "avatar-models" / "selections" / "sel1.json").write_text(
        json.dumps({"persona_id": "wb_natsuume_anan", "model_id": "m1", "texture_index": 0}),
        encoding="utf-8-sig",
    )
    tid = '["wb_natsuume_anan","wb_natsuume_anan"]'
    with sqlite3.connect(gen_dir / "narrative.sqlite3") as conn:
        conn.execute("CREATE TABLE lives (identity TEXT PRIMARY KEY, state TEXT, updated REAL)")
        conn.execute("INSERT INTO lives VALUES (?, '{}', 1796099000.0)", (tid,))
        conn.execute("CREATE TABLE world_life_documents (identity TEXT PRIMARY KEY, state TEXT)")
        conn.execute(
            "INSERT INTO world_life_documents VALUES (?, ?)",
            (tid, json.dumps({
                "residents": {"r1": {"id": "r1", "card_id": "c1", "name": "樱羽艾玛", "enabled": True, "profile": {"bio": "少女"}}},
                "invitations": {"inv1": {"id": "inv1", "host": "r1", "guest": "r2", "place_id": "p1", "when": 1794697200, "status": "completed", "reason": "喝茶"}},
            }, ensure_ascii=False)),
        )
        conn.execute("CREATE TABLE world_visitor_policy (identity TEXT PRIMARY KEY, mode TEXT, updated REAL)")
        conn.execute("INSERT INTO world_visitor_policy VALUES (?, 'pixel_avatar', 1794608937.0)", (tid,))
        conn.execute("CREATE TABLE world_ecology (identity TEXT PRIMARY KEY, revision INTEGER, state TEXT, updated REAL)")
        conn.execute("INSERT INTO world_ecology VALUES (?, 2, '{\"flowerbed\":{\"species\":[\"洋甘菊\"]}}', 1795218949.0)", (tid,))
        conn.execute("CREATE TABLE world_keepsakes (identity TEXT PRIMARY KEY, revision INTEGER, slots TEXT, archive TEXT, updated REAL)")
        conn.execute("INSERT INTO world_keepsakes VALUES (?, 5, '{\"vase\":{\"title\":\"鲜花\"}}', '[{\"title\":\"沙拉\"}]', 1796098331.0)", (tid,))
        conn.execute("CREATE TABLE world_life_receipts (id TEXT PRIMARY KEY, identity TEXT, occurred REAL, kind TEXT, payload TEXT)")
        conn.execute("INSERT INTO world_life_receipts VALUES ('rc1', ?, 1796100846.0, 'speech.perceived', '{\"summary\":\"打招呼\"}')", (tid,))
        conn.execute("CREATE TABLE world_scene_events (event_id TEXT PRIMARY KEY, identity TEXT, kind TEXT, occurred REAL, payload TEXT)")
        conn.execute("INSERT INTO world_scene_events VALUES ('sc1', ?, 'action.eat', 1796099030.0, '{\"summary\":\"吃饭\"}')", (tid + "|virtual",))
        conn.execute("CREATE TABLE world_map_events (id TEXT PRIMARY KEY, identity TEXT, kind TEXT, payload TEXT, occurred REAL)")
        conn.execute("INSERT INTO world_map_events VALUES ('mp1', ?, 'movement.arrived', '{\"place_id\":\"garden\"}', 1795871899.0)", (tid,))

    # 3. Seed v1 Learning social relations & users (note unsorted b < a to test canonical ordering!)
    l_base = v1_root / "plugin_data" / "astrbot_plugin_dynamics_learning"
    l_base.mkdir(parents=True)
    with sqlite3.connect(l_base / "learning.sqlite3") as conn:
        conn.execute("CREATE TABLE users (group_id TEXT, user_id TEXT, name TEXT, message_count INTEGER, last_seen REAL)")
        conn.execute("INSERT INTO users VALUES ('qq:group:1', 'u1', 'Alice', 42, 1794145276)")
        conn.execute("INSERT INTO users VALUES ('qq:group:1', 'u2', 'Bob', 18, 1794145276)")
        conn.execute(
            "CREATE TABLE relations (group_id TEXT, a TEXT, b TEXT, score REAL, hits INTEGER, "
            "friendly_score REAL, hostile_score REAL, directed_hits INTEGER, reply_hits INTEGER, "
            "at_hits INTEGER, active_days INTEGER, reasons TEXT, last_ts REAL)"
        )
        conn.execute("INSERT INTO relations VALUES ('qq:group:1', 'u2', 'u1', 0.85, 19, 12.0, 0.5, 4, 6, 3, 5, '常互动', 1794145276)")

    # 4. Pre-seed a live v2 visual secret & a live v2 core override to verify non-clobbering merge!
    vis_cfg_file = v2_root / "plugin_data" / "astrbot_plugin_visual_media" / "visual_config.json"
    vis_cfg_file.parent.mkdir(parents=True)
    vis_cfg_file.write_text(json.dumps({"image_api_key": "v2-live-secret-keep"}), encoding="utf-8")

    # 5. Run --supplement-all (dry-run first, then real, then repeat for idempotency)
    dry = migrator.migrate_all(v1_root, v2_root, astrbot_layout=True, supplement_all=True, dry_run=True)
    assert dry["domains"]["world_v4"]["residents"] == 1
    assert dry["domains"]["memory_relations"]["social_relations"] == 1

    r1 = migrator.migrate_all(v1_root, v2_root, astrbot_layout=True, supplement_all=True)
    assert r1["domains"]["configs"]["core"]["filled_non_default"] >= 2
    assert r1["domains"]["configs"]["memory"]["filled_non_default"] >= 2
    assert r1["domains"]["world_v4"]["residents"] == 1
    assert r1["domains"]["world_v4"]["invitations"] == 1
    assert r1["domains"]["world_v4"]["activity_feed"] == 3
    assert r1["domains"]["world_v4"]["avatar_models"] == 1
    assert r1["domains"]["memory_relations"]["social_relations"] == 1
    assert r1["domains"]["memory_relations"]["social_members"] == 2
    assert r1["domains"]["visual_governance"]["templates_seeded"] >= 4
    assert r1["domains"]["visual_governance"]["quota_rules_migrated"] == 1

    # Verify secret NOT clobbered by v1-old-key
    saved_vis = json.loads(vis_cfg_file.read_text(encoding="utf-8"))
    assert saved_vis["image_api_key"] == "v2-live-secret-keep"
    assert saved_vis["auto_collect_stickers"] is True

    # Verify World v4 tables & Memory v3 social_relations canonical order
    wstore = WorldSQLiteStore(v2_root / "plugin_data" / "astrbot_plugin_dynamics_world" / "dynamics_world.db")
    try:
        assert len(wstore.fetchall("SELECT * FROM world_residents")) == 1
        assert len(wstore.fetchall("SELECT * FROM world_invitations")) == 1
        assert len(wstore.fetchall("SELECT * FROM world_ecology")) == 1
        assert len(wstore.fetchall("SELECT * FROM world_keepsakes")) == 1
        cats = {r["category"] for r in wstore.fetchall("SELECT category FROM world_activity_feed")}
        assert cats == {"residents", "room", "movement"}
    finally:
        wstore.close()

    mstore = UnifiedMemoryStore(v2_root / "plugin_data" / "astrbot_plugin_dynamics_memory" / "dynamics_memory.db")
    mstore.init()
    try:
        rels = mstore.fetchall("SELECT member_a, member_b, score FROM social_relations")
        assert rels == [{"member_a": "u1", "member_b": "u2", "score": 0.85}]
        assert len(mstore.fetchall("SELECT * FROM social_members")) == 2
    finally:
        mstore.close()

    # Second run is 100% idempotent
    r2 = migrator.migrate_all(v1_root, v2_root, astrbot_layout=True, supplement_all=True)
    assert r2["domains"]["memory_relations"]["social_relations"] == 0
    assert r2["domains"]["visual_governance"]["quota_rules_migrated"] == 0


def test_steam_supplement_migration_from_tarball_and_release_split(tmp_path: Path) -> None:
    import tarfile

    from steam_monitor.store import SteamStore

    migrator = _load_migrator()
    rs_spec = importlib.util.spec_from_file_location("dynamics_tool_release_split", ROOT / "tools" / "release_split.py")
    assert rs_spec and rs_spec.loader
    release_split = importlib.util.module_from_spec(rs_spec)
    sys.modules["dynamics_tool_release_split"] = release_split
    rs_spec.loader.exec_module(release_split)

    v1_root = tmp_path / "v1_backup"
    v2_root = tmp_path / "v2_astrbot"
    (v1_root / "plugin_data").mkdir(parents=True)
    (v1_root / "config").mkdir(parents=True)

    # 1. Create realistic v1 steam_monitor.db and pack inside astrbot_plugin_dynamics_games.tar.gz
    raw_db = tmp_path / "steam_monitor_src.db"
    conn = sqlite3.connect(raw_db)
    conn.executescript(
        """
        CREATE TABLE kv_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL DEFAULT 0);
        CREATE TABLE group_settings (
            group_id TEXT PRIMARY KEY, notify_session TEXT NOT NULL DEFAULT '',
            monitor_enabled INTEGER NOT NULL DEFAULT 1, achievement_enabled INTEGER NOT NULL DEFAULT 1,
            rank_push_enabled INTEGER NOT NULL DEFAULT 0, rank_push_global INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE group_players (group_id TEXT NOT NULL, steam_id TEXT NOT NULL, added_at REAL NOT NULL DEFAULT 0, PRIMARY KEY (group_id, steam_id));
        CREATE TABLE player_bindings (
            steam_id TEXT PRIMARY KEY, qq_id TEXT NOT NULL DEFAULT '', nickname TEXT NOT NULL DEFAULT '',
            last_persona_name TEXT NOT NULL DEFAULT '', last_avatar_url TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE active_sessions (
            steam_id TEXT PRIMARY KEY, game_id TEXT NOT NULL, game_name TEXT NOT NULL DEFAULT '',
            started_at REAL NOT NULL, state TEXT NOT NULL DEFAULT 'playing', exited_at REAL,
            exit_deadline REAL, last_seen_at REAL NOT NULL DEFAULT 0, consecutive_failures INTEGER NOT NULL DEFAULT 0,
            player_name TEXT NOT NULL DEFAULT '', avatar_url TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE play_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, steam_id TEXT NOT NULL, game_id TEXT NOT NULL,
            game_name TEXT NOT NULL DEFAULT '', started_at REAL NOT NULL, ended_at REAL NOT NULL,
            duration_sec REAL NOT NULL, source TEXT NOT NULL DEFAULT 'live',
            UNIQUE(steam_id, game_id, started_at, ended_at)
        );
        CREATE TABLE legacy_daily_playtime (
            day_key TEXT NOT NULL, steam_id TEXT NOT NULL, game_id TEXT NOT NULL,
            game_name TEXT NOT NULL DEFAULT '', seconds REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (day_key, steam_id, game_id)
        );
        CREATE TABLE game_cache (
            game_id TEXT PRIMARY KEY, name_zh TEXT NOT NULL DEFAULT '', name_en TEXT NOT NULL DEFAULT '',
            header_url TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL DEFAULT 0
        );
        INSERT INTO kv_meta VALUES ('schema_ver', '1', 1700000000.0);
        INSERT INTO group_settings VALUES ('g100', 'aiocqhttp:GroupMessage:g100', 1, 1, 1, 0, 1700000000.0);
        INSERT INTO group_players VALUES ('g100', '76561198000000001', 1700000000.0);
        INSERT INTO player_bindings VALUES ('76561198000000001', '123456', 'Alice', 'AliceSteam', 'https://a.png', 1700000000.0);
        INSERT INTO active_sessions VALUES ('76561198000000001', '730', 'CS2', 1700000100.0, 'playing', NULL, NULL, 1700000200.0, 0, 'AliceSteam', 'https://a.png');
        INSERT INTO play_sessions(steam_id, game_id, game_name, started_at, ended_at, duration_sec, source)
            VALUES ('76561198000000001', '730', 'CS2', 1700000000.0, 1700003600.0, 3600.0, 'live');
        INSERT INTO legacy_daily_playtime VALUES ('2026-12-01', '76561198000000001', '730', 'CS2', 3600.0);
        INSERT INTO game_cache VALUES ('730', '反恐精英 2', 'Counter-Strike 2', 'https://h.jpg', 1700000000.0);
        """
    )
    conn.commit()
    conn.close()

    tar_path = v1_root / "plugin_data" / "astrbot_plugin_dynamics_games.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(raw_db, arcname="astrbot_plugin_dynamics_games/steam_monitor.db")

    (v1_root / "config" / "astrbot_plugin_dynamics_games_config.json").write_text(
        json.dumps(
            {
                "steam_monitor": {
                    "steam_api_key": "STEAM_TEST_KEY_32CHARS_ABCDEF012",
                    "sgdb_api_key": "SGDB_TEST_KEY_32CHARS_1234567890",
                    "itad_api_key": "ITAD_TEST_KEY_40CHARS_123456789012345678",
                    "poll_interval_seconds": 45,
                    "exit_debounce_seconds": 120,
                    "enable_game_start_notify": True,
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 2. Dry-run reports exact counts without writing
    dry = migrator.migrate_all(v1_root, v2_root, astrbot_layout=True, steam_supplement_only=True, dry_run=True)
    assert dry["domains"]["steam"]["db_found"] is True
    assert dry["domains"]["steam"]["player_bindings"] == 1
    assert dry["domains"]["steam"]["play_sessions"] == 1
    assert dry["domains"]["steam"]["config_migrated"] is True
    assert not (v2_root / "plugin_data" / "astrbot_plugin_steam_monitor" / "steam_monitor.db").exists()

    # 3. Real migration preserves all tables + secrets
    r1 = migrator.migrate_all(v1_root, v2_root, astrbot_layout=True, steam_supplement_only=True)
    st = r1["domains"]["steam"]
    assert st["player_bindings"] == 1
    assert st["group_players"] == 1
    assert st["group_settings"] == 1
    assert st["play_sessions"] == 1
    assert st["legacy_daily_playtime"] == 1
    assert st["game_cache"] == 1
    assert st["active_sessions"] == 1
    assert st["secrets_preserved"] == ["itad_api_key", "sgdb_api_key", "steam_api_key"]

    cfg_out = json.loads((v2_root / "config" / "astrbot_plugin_steam_monitor_config.json").read_text(encoding="utf-8"))
    runtime_cfg = json.loads((v2_root / "plugin_data" / "astrbot_plugin_steam_monitor" / "steam_config.json").read_text(encoding="utf-8"))
    assert cfg_out["steam_api_key"] == "STEAM_TEST_KEY_32CHARS_ABCDEF012"
    assert runtime_cfg["poll_interval_seconds"] == 45
    assert runtime_cfg["enable_game_start_notify"] is True

    store = SteamStore(v2_root / "plugin_data" / "astrbot_plugin_steam_monitor" / "steam_monitor.db")
    store.init()
    try:
        assert len(store.fetchall("SELECT * FROM player_bindings")) == 1
        assert len(store.fetchall("SELECT * FROM play_sessions")) == 1
        assert store.fetchone("SELECT name FROM sqlite_master WHERE type='table' AND name='achievement_events'") is not None
    finally:
        store.close()

    # 4. Second run is 100% idempotent & does not clobber newer v2 secrets
    runtime_cfg["steam_api_key"] = "NEWER_V2_LIVE_KEY"
    (v2_root / "plugin_data" / "astrbot_plugin_steam_monitor" / "steam_config.json").write_text(
        json.dumps(runtime_cfg), encoding="utf-8"
    )
    r2 = migrator.migrate_all(v1_root, v2_root, astrbot_layout=True, steam_supplement_only=True)
    assert r2["domains"]["steam"]["play_sessions"] == 0
    assert r2["domains"]["steam"]["skipped_duplicates"] >= 8
    cfg_after = json.loads((v2_root / "config" / "astrbot_plugin_steam_monitor_config.json").read_text(encoding="utf-8"))
    assert cfg_after["steam_api_key"] == "NEWER_V2_LIVE_KEY"

    # 5. release_split packages all 5 standalone AstrBot plugins cleanly
    summary = release_split.package_release(out_dir=tmp_path / "dist", skip_web_build=True)
    assert summary["errors"] == [], summary["errors"]
    assert set(summary["packages"]) == {
        "astrbot_plugin_chat_dynamics",
        "astrbot_plugin_dynamics_memory",
        "astrbot_plugin_dynamics_world",
        "astrbot_plugin_visual_media",
        "astrbot_plugin_steam_monitor",
    }
    assert (tmp_path / "dist" / "astrbot_plugin_steam_monitor" / "config_schema.json").exists()
    assert (tmp_path / "dist" / "astrbot_plugin_steam_monitor.zip").exists()


def test_visual_image_provider_migration_normalizes_xai_and_dashscope_aliases(tmp_path: Path) -> None:
    migrator = _load_migrator()
    assert migrator._normalize_visual_image_provider("xAI") == "xai"
    assert migrator._normalize_visual_image_provider("grok") == "xai"
    assert migrator._normalize_visual_image_provider("dashscope") == "dashscope"
    assert migrator._normalize_visual_image_provider("aliyun") == "dashscope"
    assert migrator._normalize_visual_image_provider("alibaba") == "dashscope"
    assert migrator._normalize_visual_image_provider("qwen") == "dashscope"
    assert migrator._normalize_visual_image_provider("wanx") == "dashscope"

    for raw_prov, expected in (("aliyun", "dashscope"), ("xai", "xai")):
        v1 = tmp_path / f"v1_{raw_prov}"
        v2 = tmp_path / f"v2_{raw_prov}"
        (v1 / "config").mkdir(parents=True)
        (v1 / "config" / "astrbot_plugin_visual_media_config.json").write_text(
            json.dumps({"generation": {"provider_settings": {"provider": raw_prov, "model": "test-model"}}}),
            encoding="utf-8",
        )
        rep = migrator.migrate_all(v1, v2, astrbot_layout=True, supplement_all=True)
        assert rep["domains"]["configs"]["visual"]["filled_non_default"] >= 1
        saved = json.loads((v2 / "config" / "astrbot_plugin_visual_media_config.json").read_text(encoding="utf-8"))
        assert saved["image_provider"] == expected
