"""Legacy exports and SDK clients can pass a full UMO as a Steam group key."""

import pytest
from steam_monitor.store import SteamStore

A, B = "76561198010000001", "76561198010000002"


@pytest.mark.parametrize("session", ["8888", "101_8888"])
@pytest.mark.parametrize("existing", [True, False])
def test_t01_t03_full_group_key_is_scoped_on_write_and_reopen(tmp_path, session, existing):
    db = SteamStore(tmp_path / "steam-test.db")
    key = f"bot1:GroupMessage:{session}"
    try:
        db.init()
        db.upsert_binding(B, group_id="bot2:8888", nickname="同号群")
        if existing:
            db.upsert_binding(A, group_id="bot1:8888", nickname="本群")
            db.execute("UPDATE group_players SET group_id=? WHERE steam_id=?", (key, A))
            db.execute("UPDATE group_settings SET group_id=? WHERE group_id='bot1:8888'", (key,))
            db.close()
            db.init()
        else:
            db.upsert_binding(A, group_id=key, nickname="本群")
        assert db.list_group_players("bot1:8888") == [A]
        assert db.list_group_players(key) == [A]
        assert db.list_group_players("bot2:8888") == [B]
        assert db.list_group_players("bot3:8888") == []
        assert not db.list_group_players("bot1:FriendMessage:8888")
        assert len(db.fetchall("SELECT steam_id FROM group_players")) == 2
    finally:
        db.close()
