"""Integration tests for the World autonomy state + intent-ledger routes."""

from __future__ import annotations

import asyncio
from pathlib import Path

from chat_dynamics.sdk import get_hub, reset_hub
from dynamics_world.main import DynamicsWorldRuntime


def test_world_autonomy_state_and_intent_routes(tmp_path: Path) -> None:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world_autonomy.db")
    hub = get_hub()
    pid = "wb_anan"
    try:
        state = asyncio.run(hub.panel.dispatch(
            "GET", "/api/dynamics/world/autonomy/state", query={"persona_id": pid},
        ))
        assert state["ok"] is True
        data = state["data"]
        assert data["persona_id"] == pid
        assert all(0 <= data["autonomy"][k] <= 100 for k in ("boredom", "social_drive", "curiosity", "focus"))
        assert "quiet_now" in data["clock"] and "energy" in data["clock"]

        adjusted = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/autonomy/state",
            body={"persona_id": pid, "action": "adjust", "deltas": {"boredom": 10.0}},
        ))
        assert adjusted["ok"] is True
        assert adjusted["data"]["autonomy"]["boredom"] >= data["autonomy"]["boredom"]

        created = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/autonomy/intents", body={
                "action": "create", "persona_id": pid, "topic": "海边的书", "draft_text": "那本书的结尾",
                "kind": "discussion", "source": "reading", "source_ref": "note-1",
                "audience_scope": "group:1", "target_umos": ["qq:group:1"], "heat": 0.7,
                "dedupe_key": "reading:note-1",
            },
        ))
        assert created["ok"] is True
        intent = created["data"]["intent"]
        assert intent["audience_scope"] == "group:1" and intent["target_umos"] == ["qq:group:1"]
        same = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/autonomy/intents", body={
                "action": "create", "persona_id": pid, "topic": "重复", "draft_text": "重复",
                "dedupe_key": "reading:note-1",
            },
        ))
        assert same["data"]["intent"]["intent_id"] == intent["intent_id"]

        listed = asyncio.run(hub.panel.dispatch(
            "GET", "/api/dynamics/world/autonomy/intents",
            query={"persona_id": pid, "status": "pending", "limit": 10},
        ))
        assert listed["ok"] is True
        assert any(it["intent_id"] == intent["intent_id"] for it in listed["data"]["items"])

        claimed = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/autonomy/intents", body={
                "action": "claim", "persona_id": pid, "intent_id": intent["intent_id"], "claimed_by": "cycle-test",
            },
        ))
        assert claimed["ok"] is True and claimed["data"]["intent"]["status"] == "claimed"
        again = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/autonomy/intents", body={
                "action": "claim", "persona_id": pid, "intent_id": intent["intent_id"], "claimed_by": "cycle-test-2",
            },
        ))
        assert again["ok"] is False

        released = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/autonomy/intents", body={
                "action": "release", "persona_id": pid, "intent_id": intent["intent_id"],
            },
        ))
        assert released["data"]["intent"]["status"] == "pending"
        dropped = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/autonomy/intents", body={
                "action": "drop", "persona_id": pid, "intent_id": intent["intent_id"], "reason": "算了",
            },
        ))
        assert dropped["data"]["intent"]["status"] == "dropped"
    finally:
        rt.dispose()
        reset_hub()


def test_world_life_thread_routes(tmp_path: Path) -> None:
    reset_hub()
    rt = DynamicsWorldRuntime(db_path=tmp_path / "world_threads.db")
    hub = get_hub()
    pid = "wb_anan"
    try:
        made = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/autonomy/threads", body={
                "action": "create", "persona_id": pid, "title": "想弄懂潮汐", "kind": "curiosity",
                "origin": "reading", "source_refs": ["note-1"], "note": "从海边回来想到的",
            },
        ))
        assert made["ok"] is True
        thread = made["data"]["thread"]
        assert thread["title"] == "想弄懂潮汐" and thread["status"] == "active"
        advanced = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/autonomy/threads", body={
                "action": "advance", "persona_id": pid, "thread_id": thread["thread_id"],
                "stage": "reading:full_text", "note": "读完第一章", "evidence_ref": "note-2", "heat_delta": 0.2,
            },
        ))
        assert advanced["ok"] is True and advanced["data"]["thread"]["progress"]["entries"]
        listed = asyncio.run(hub.panel.dispatch(
            "GET", "/api/dynamics/world/autonomy/threads", query={"persona_id": pid, "status": "active"},
        ))
        assert listed["ok"] is True and len(listed["data"]["items"]) == 1
        dropped = asyncio.run(hub.panel.dispatch(
            "POST", "/api/dynamics/world/autonomy/threads", body={
                "action": "drop", "persona_id": pid, "thread_id": thread["thread_id"], "note": "先放一放",
            },
        ))
        assert dropped["data"]["thread"]["status"] == "dropped"
        listed2 = asyncio.run(hub.panel.dispatch(
            "GET", "/api/dynamics/world/autonomy/threads", query={"persona_id": pid, "status": "active"},
        ))
        assert listed2["data"]["items"] == []
    finally:
        rt.dispose()
        reset_hub()
