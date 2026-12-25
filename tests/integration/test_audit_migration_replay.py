"""Replay uses the installed split Core and returns counters only (R13)."""

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("with_group", [None, False, True], ids=["stdin-empty", "no-group", "matched"])
def test_replay_in_clean_process(tmp_path, with_group):
    plugin = tmp_path / "data/plugins/astrbot_plugin_chat_dynamics"
    shutil.copytree(ROOT / "packages/chat_dynamics", plugin, ignore=shutil.ignore_patterns("__pycache__", "web_dist"))

    def database(name):
        path = tmp_path / "data/plugin_data" / f"astrbot_plugin_{name}" / f"{name}.db"
        path.parent.mkdir(parents=True)
        return path

    chat, memory = database("chat_dynamics"), database("dynamics_memory")
    group, now = "test:GroupMessage:12", time.time()
    with closing(sqlite3.connect(chat)) as conn, conn:
        conn.execute("CREATE TABLE decision_snapshots(umo, msg_id, created_at, trigger_text, reply_to_text, decision_json)")
        decision = {"should_reply": True, "action": "reply", "state": "casual", "length": "normal"}
        conn.execute("INSERT INTO decision_snapshots VALUES (?, '1', ?, 'private-sentinel', '', ?)",
                     (group, now, json.dumps(decision)))
    with closing(sqlite3.connect(memory)) as conn, conn:
        conn.executescript("""
            CREATE TABLE review_queue(target_id, payload_json, status, kind);
            CREATE TABLE evidence(umo, metadata_json, timestamp, role);
            CREATE TABLE memories(id, umo, evidence_ids_json);
            INSERT INTO review_queue VALUES (1, '{"new_memory_id":2}', 'pending', 'memory_conflict');
        """)
        conn.execute("INSERT INTO memories VALUES (2, ?, '[17]')", (group,))
        metadata = json.dumps({"trigger_msg_id": "1", "injected_memory_ids": [2, 3]})
        conn.execute("INSERT INTO evidence VALUES ('test:FriendMessage:1', ?, ?, 'assistant')", (metadata, now))
        if with_group:
            conn.execute("INSERT INTO evidence VALUES (?, ?, ?, 'assistant')", (group, metadata, now))

    tool = ROOT / "tools/replay_group_context.py"
    if with_group is None:
        # Fresh, uninitialized SQLite files, using the documented stdin launcher.
        chat.write_bytes(b"")
        memory.write_bytes(b"")
    before = [db.read_bytes() for db in (chat, memory)]
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-" if with_group is None else str(tool)],
        input=tool.read_text(encoding="utf-8") if with_group is None else None,
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "private-sentinel" not in result.stdout + result.stderr
    assert [db.read_bytes() for db in (chat, memory)] == before
    expected = {"sent": 0}
    if with_group:
        expected = {"sent": 1, "minimal": 1, "predicted_tier_matches": 1, "historical_links": 2,
                    "pending_conflict": 1, "missing_source": 1}
    assert json.loads(result.stdout) == expected
