"""Long-term group activity is separate from diagnostic and content retention."""
from contextlib import closing
from types import SimpleNamespace as NS

from chat_dynamics.services.autonomy_group_profile import profile_for, refresh_profile
from chat_dynamics.store import CoreSessionStore
from chat_dynamics.store.autonomy_store import AutonomyRepository
from chat_dynamics.store.group_activity import note_input, recent

ROOM = "demo:GroupMessage:1"
NOW = 1800000000


def test_room_rotation_persona_restart_and_erasure(tmp_path, monkeypatch):
    monkeypatch.setattr("chat_dynamics.store.group_activity.time.time", lambda: NOW)
    with closing(CoreSessionStore(tmp_path / "core.db")) as db:
        db.init()
        repo = AutonomyRepository(db)
        sched = NS(store=db, runtime_tuning={"peer_bot_ids": ["peer"]}, _sessions={})
        def decision(room, i, ts):
            db.record_decision(umo=room, msg_id=str(i), user_id="user", action="ignore",
                               backend="test", reason="demo", should_reply=False, confidence=.5, created_at=ts)
        for i in range(96):
            decision(ROOM, i, NOW-(96-i)*3600)
        for i in range(501):
            decision("demo:GroupMessage:2", i, NOW-600+i)
        db.close()
        db.init()
        profile = refresh_profile(sched, repo, ROOM, now=NOW)
        assert profile["hour_total"] == 96 and profile["hour_hist"] == [4]*24
        assert db.recent_decisions(umo=ROOM) == []
        assert recent(db, "demo:GroupMessage:2", "", NOW) == 501
        room = NS(umo=ROOM, group_id="1", persona_id="p1", bot_id="realbot", is_private=False)
        sched._sessions[ROOM] = room
        for uid in ("realbot", "peer", "bot", "system", "human", "human"):
            note_input(sched, room, uid, "test"+uid, NOW-10)
        actual = profile_for(sched, repo, ROOM, now=NOW)
        assert actual["hour_total"] == actual["recent_15m"] == 1
        room.persona_id = "p2"
        assert not profile_for(sched, repo, ROOM, now=NOW)["hour_total"]
        room.persona_id = "p1"
        assert not profile_for(sched, repo, ROOM, now=NOW+31*86400)["hour_total"]
        db.delete_session(ROOM)
        for t in ["room_activity", "room_activity_seen", "autonomy_group_profile"]:
            assert not db.fetchone("SELECT 1 FROM "+t+" WHERE umo=?", (ROOM,))
        assert db.fetchone("SELECT 1 FROM room_activity WHERE umo=?", ("demo:GroupMessage:2",))


def test_no_private_or_duplicate_and_no_message_text(tmp_path):
    with closing(CoreSessionStore(tmp_path / "core.db")) as db:
        db.init()
        for room in (ROOM,"qq:FriendMessage:1","qq:private:1"):
            for _ in range(2):
                db.record_decision(umo=room, msg_id="raw-id", user_id="raw-user", action="reply",
                                   backend="test", reason="raw-reason", should_reply=True, confidence=1)
        rows = db.fetchall("SELECT * FROM room_activity_seen")
        assert len(rows)==1 and rows[0]["umo"]==ROOM and "raw-" not in repr(rows)
        assert db.fetchone("SELECT sum(messages) n FROM room_activity")["n"]==1
