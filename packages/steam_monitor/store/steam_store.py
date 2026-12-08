"""WAL-mode SQLite store preserving 100% of v1 steam_monitor.db schema plus v2 achievement_events."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import SQLiteStore

from ..models import AchievementEvent, ActiveSession, GroupSettings, PlayerBinding, PlaySession
from .schema import (
    STEAM_SCHEMA_SQL,
    row_to_achievement,
    row_to_binding,
    row_to_group,
    row_to_play_session,
)


class SteamStore(SQLiteStore):
    """Thread-safe WAL SQLite store compatible with live v1 steam_monitor.db."""

    def __init__(self, db_path: str | Path) -> None:
        super().__init__(db_path, schema_version=1)

    def _apply_schema(self, conn: sqlite3.Connection, current_version: int) -> None:
        _ = current_version
        conn.executescript(STEAM_SCHEMA_SQL)

    # ---- Group ID resolution (adapter-scoped + legacy bare IDs) ----

    @staticmethod
    def _group_exists(conn: sqlite3.Connection, gid: str) -> bool:
        if not gid:
            return False
        sql = (
            "SELECT 1 FROM group_settings WHERE group_id = ? "
            "UNION ALL SELECT 1 FROM group_players WHERE group_id = ? "
            "UNION ALL SELECT 1 FROM push_routes WHERE target_group_id = ? LIMIT 1"
        )
        return conn.execute(sql, (gid, gid, gid)).fetchone() is not None

    def _resolve_group_id_conn(self, conn: sqlite3.Connection, group_id: str, preferred_adapter: str = "") -> str:
        gid = str(group_id or "").strip()
        if not gid or self._group_exists(conn, gid):
            return gid
        if ":" in gid:
            adapter, bare = gid.split(":", 1)
            if bare and self._group_exists(conn, bare):
                gs = conn.execute("SELECT notify_session FROM group_settings WHERE group_id = ?", (bare,)).fetchone()
                ns = str(gs["notify_session"] or "").strip() if gs else ""
                if not ns or ns.startswith(f"{adapter}:"):
                    return bare
            return gid
        if preferred_adapter and self._group_exists(conn, f"{preferred_adapter}:{gid}"):
            return f"{preferred_adapter}:{gid}"
        like_pat = f"%:{gid}"
        rows = conn.execute(
            "SELECT DISTINCT gid FROM ("
            "SELECT group_id AS gid FROM group_settings WHERE group_id LIKE ? "
            "UNION SELECT group_id AS gid FROM group_players WHERE group_id LIKE ? "
            "UNION SELECT target_group_id AS gid FROM push_routes WHERE target_group_id LIKE ?"
            ") ORDER BY gid ASC",
            (like_pat, like_pat, like_pat),
        ).fetchall()
        matches = [str(r["gid"]) for r in rows if str(r["gid"]).endswith(f":{gid}")]
        return matches[0] if len(matches) == 1 else gid

    def resolve_group_id(self, group_id: str, *, preferred_adapter: str = "") -> str:
        with self._lock:
            return self._resolve_group_id_conn(self._ensure(), group_id, preferred_adapter)

    # ---- kv_meta ----

    def get_kv(self, key: str, default: str | None = None) -> str | None:
        row = self.fetchone("SELECT value FROM kv_meta WHERE key = ?", (str(key),))
        return str(row["value"]) if row is not None else default

    def set_kv(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO kv_meta(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (str(key), str(value), time.time()),
        )

    # ---- group_settings ----

    def get_group_settings(self, group_id: str) -> GroupSettings:
        with self._lock:
            conn = self._ensure()
            resolved = self._resolve_group_id_conn(conn, group_id)
            row = conn.execute("SELECT * FROM group_settings WHERE group_id = ?", (resolved,)).fetchone()
            return row_to_group(row, resolved or str(group_id).strip())

    def list_group_settings(self) -> list[GroupSettings]:
        rows = self.fetchall(
            "SELECT g.group_id, COALESCE(gs.notify_session, '') AS notify_session, "
            "COALESCE(gs.monitor_enabled, 1) AS monitor_enabled, "
            "COALESCE(gs.achievement_enabled, 1) AS achievement_enabled, "
            "COALESCE(gs.rank_push_enabled, 0) AS rank_push_enabled, "
            "COALESCE(gs.rank_push_global, 0) AS rank_push_global, "
            "COALESCE(gs.updated_at, 0) AS updated_at "
            "FROM (SELECT group_id FROM group_settings UNION SELECT group_id FROM group_players "
            "UNION SELECT target_group_id AS group_id FROM push_routes) g "
            "LEFT JOIN group_settings gs ON gs.group_id = g.group_id ORDER BY g.group_id ASC"
        )
        return [row_to_group(r, str(r["group_id"])) for r in rows]

    def upsert_group_settings(
        self,
        group_id: str,
        *,
        notify_session: str | None = None,
        monitor_enabled: bool | None = None,
        achievement_enabled: bool | None = None,
        rank_push_enabled: bool | None = None,
        rank_push_global: bool | None = None,
    ) -> GroupSettings:
        gid = str(group_id or "").strip()
        if not gid:
            raise ValueError("group_id cannot be empty.")
        now = time.time()
        with self.transaction() as conn:
            resolved = self._resolve_group_id_conn(conn, gid)
            cur = row_to_group(
                conn.execute("SELECT * FROM group_settings WHERE group_id = ?", (resolved,)).fetchone(), resolved
            )
            vals = (
                resolved,
                str(notify_session).strip() if notify_session is not None else cur.notify_session,
                int(bool(monitor_enabled) if monitor_enabled is not None else cur.monitor_enabled),
                int(bool(achievement_enabled) if achievement_enabled is not None else cur.achievement_enabled),
                int(bool(rank_push_enabled) if rank_push_enabled is not None else cur.rank_push_enabled),
                int(bool(rank_push_global) if rank_push_global is not None else cur.rank_push_global),
                now,
            )
            conn.execute(
                "INSERT INTO group_settings(group_id, notify_session, monitor_enabled, achievement_enabled, "
                "rank_push_enabled, rank_push_global, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(group_id) DO UPDATE SET notify_session=excluded.notify_session, "
                "monitor_enabled=excluded.monitor_enabled, achievement_enabled=excluded.achievement_enabled, "
                "rank_push_enabled=excluded.rank_push_enabled, rank_push_global=excluded.rank_push_global, "
                "updated_at=excluded.updated_at",
                vals,
            )
            if monitor_enabled is False:
                self._prune_orphans_conn(conn)
            row = conn.execute("SELECT * FROM group_settings WHERE group_id = ?", (resolved,)).fetchone()
            return row_to_group(row, resolved)

    # ---- player_bindings & group_players ----

    def upsert_binding(
        self,
        steam_id: str,
        *,
        qq_id: str | None = None,
        nickname: str | None = None,
        last_persona_name: str | None = None,
        last_avatar_url: str | None = None,
        group_id: str | None = None,
        notify_session: str | None = None,
    ) -> PlayerBinding:
        sid = str(steam_id or "").strip()
        if not sid:
            raise ValueError("steam_id cannot be empty.")
        now = time.time()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM player_bindings WHERE steam_id = ?", (sid,)).fetchone()
            cur = row_to_binding(row) if row else PlayerBinding(steam_id=sid)
            conn.execute(
                "INSERT INTO player_bindings(steam_id, qq_id, nickname, last_persona_name, last_avatar_url, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(steam_id) DO UPDATE SET "
                "qq_id=excluded.qq_id, nickname=excluded.nickname, last_persona_name=excluded.last_persona_name, "
                "last_avatar_url=excluded.last_avatar_url, updated_at=excluded.updated_at",
                (
                    sid,
                    str(qq_id).strip() if qq_id is not None else cur.qq_id,
                    str(nickname).strip() if nickname is not None else cur.nickname,
                    str(last_persona_name).strip() if last_persona_name is not None else cur.last_persona_name,
                    str(last_avatar_url).strip() if last_avatar_url is not None else cur.last_avatar_url,
                    now,
                ),
            )
            if group_id and str(group_id).strip():
                resolved_gid = self._resolve_group_id_conn(conn, str(group_id).strip())
                conn.execute(
                    "INSERT OR IGNORE INTO group_players(group_id, steam_id, added_at) VALUES (?, ?, ?)",
                    (resolved_gid, sid, now),
                )
                ns = str(notify_session or "").strip()
                conn.execute(
                    "INSERT OR IGNORE INTO group_settings(group_id, notify_session, monitor_enabled, "
                    "achievement_enabled, rank_push_enabled, rank_push_global, updated_at) VALUES (?, ?, 1, 1, 0, 0, ?)",
                    (resolved_gid, ns, now),
                )
                if ns:
                    conn.execute(
                        "UPDATE group_settings SET notify_session = ?, updated_at = ? WHERE group_id = ?",
                        (ns, now, resolved_gid),
                    )
            updated = conn.execute("SELECT * FROM player_bindings WHERE steam_id = ?", (sid,)).fetchone()
            assert updated is not None
            return row_to_binding(updated)

    def get_binding(self, steam_id: str) -> PlayerBinding | None:
        row = self.fetchone("SELECT * FROM player_bindings WHERE steam_id = ?", (str(steam_id).strip(),))
        return row_to_binding(row) if row else None

    def find_binding_by_qq(self, qq_id: str) -> PlayerBinding | None:
        qid = str(qq_id or "").strip()
        if not qid:
            return None
        row = self.fetchone("SELECT * FROM player_bindings WHERE qq_id = ? ORDER BY updated_at DESC LIMIT 1", (qid,))
        return row_to_binding(row) if row else None

    def remove_player_from_group(self, group_id: str, steam_id: str) -> bool:
        sid = str(steam_id or "").strip()
        with self.transaction() as conn:
            resolved = self._resolve_group_id_conn(conn, group_id)
            removed = conn.execute("DELETE FROM group_players WHERE group_id = ? AND steam_id = ?", (resolved, sid)).rowcount > 0
            if removed:
                still_linked = conn.execute(
                    "SELECT 1 FROM group_players WHERE steam_id = ? "
                    "UNION ALL SELECT 1 FROM push_routes WHERE steam_id = ? LIMIT 1",
                    (sid, sid),
                ).fetchone()
                if still_linked is None:
                    conn.execute("DELETE FROM player_bindings WHERE steam_id = ?", (sid,))
                self._prune_orphans_conn(conn)
            return removed

    def delete_binding(self, steam_id: str, *, group_id: str = "") -> bool:
        sid = str(steam_id or "").strip()
        if not sid:
            return False
        if group_id.strip():
            return self.remove_player_from_group(group_id, sid)
        with self.transaction() as conn:
            c1 = conn.execute("DELETE FROM group_players WHERE steam_id = ?", (sid,)).rowcount
            c2 = conn.execute("DELETE FROM push_routes WHERE steam_id = ?", (sid,)).rowcount
            c3 = conn.execute("DELETE FROM player_bindings WHERE steam_id = ?", (sid,)).rowcount
            conn.execute("DELETE FROM active_sessions WHERE steam_id = ?", (sid,))
            return (c1 + c2 + c3) > 0

    def list_group_players(self, group_id: str) -> list[str]:
        with self._lock:
            conn = self._ensure()
            resolved = self._resolve_group_id_conn(conn, group_id)
            rows = conn.execute(
                "SELECT steam_id FROM group_players WHERE group_id = ? ORDER BY added_at ASC, steam_id ASC",
                (resolved,),
            ).fetchall()
            return [str(r["steam_id"]) for r in rows]

    def list_player_groups(self, steam_id: str) -> list[str]:
        sid = str(steam_id or "").strip()
        rows = self.fetchall(
            "SELECT DISTINCT gid FROM (SELECT group_id AS gid FROM group_players WHERE steam_id = ? "
            "UNION SELECT target_group_id AS gid FROM push_routes WHERE steam_id = ?) ORDER BY gid ASC",
            (sid, sid),
        )
        return [str(r["gid"]) for r in rows]

    def list_bindings_with_groups(self, *, group_id: str = "") -> list[dict[str, Any]]:
        with self._lock:
            conn = self._ensure()
            if group_id.strip():
                resolved = self._resolve_group_id_conn(conn, group_id)
                rows = conn.execute(
                    "SELECT gp.steam_id, COALESCE(pb.qq_id,'') AS qq_id, COALESCE(pb.nickname,'') AS nickname, "
                    "COALESCE(pb.last_persona_name,'') AS last_persona_name, COALESCE(pb.last_avatar_url,'') AS last_avatar_url, "
                    "COALESCE(pb.updated_at, gp.added_at) AS updated_at FROM group_players gp "
                    "LEFT JOIN player_bindings pb ON pb.steam_id = gp.steam_id WHERE gp.group_id = ? "
                    "ORDER BY gp.added_at ASC, gp.steam_id ASC",
                    (resolved,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT u.steam_id, COALESCE(pb.qq_id,'') AS qq_id, COALESCE(pb.nickname,'') AS nickname, "
                    "COALESCE(pb.last_persona_name,'') AS last_persona_name, COALESCE(pb.last_avatar_url,'') AS last_avatar_url, "
                    "COALESCE(pb.updated_at, 0) AS updated_at "
                    "FROM (SELECT steam_id FROM group_players UNION SELECT steam_id FROM player_bindings) u "
                    "LEFT JOIN player_bindings pb ON pb.steam_id = u.steam_id "
                    "ORDER BY COALESCE(pb.updated_at, 0) DESC, u.steam_id ASC"
                ).fetchall()
            gp_rows = conn.execute("SELECT steam_id, group_id FROM group_players ORDER BY group_id ASC").fetchall()
        groups_by_sid: dict[str, list[str]] = {}
        for r in gp_rows:
            groups_by_sid.setdefault(str(r["steam_id"]), []).append(str(r["group_id"]))
        return [{**row_to_binding(r).to_dict(), "groups": groups_by_sid.get(str(r["steam_id"]), [])} for r in rows]

    def list_monitored_steam_ids(self) -> list[str]:
        rows = self.fetchall(
            "SELECT DISTINCT sid FROM ("
            "SELECT gp.steam_id AS sid FROM group_players gp LEFT JOIN group_settings gs ON gs.group_id = gp.group_id "
            "WHERE COALESCE(gs.monitor_enabled, 1) = 1 UNION "
            "SELECT pr.steam_id AS sid FROM push_routes pr LEFT JOIN group_settings gs ON gs.group_id = pr.target_group_id "
            "WHERE COALESCE(gs.monitor_enabled, 1) = 1 UNION "
            "SELECT pb.steam_id AS sid FROM player_bindings pb "
            "WHERE NOT EXISTS (SELECT 1 FROM group_players gp2 WHERE gp2.steam_id = pb.steam_id) "
            "AND NOT EXISTS (SELECT 1 FROM push_routes pr2 WHERE pr2.steam_id = pb.steam_id)"
            ") ORDER BY sid ASC"
        )
        return [str(r["sid"]) for r in rows]

    def list_notify_targets_for_player(self, steam_id: str, *, require_achievement: bool = False) -> list[GroupSettings]:
        sid = str(steam_id or "").strip()
        ach_clause = "AND COALESCE(gs.achievement_enabled, 1) = 1" if require_achievement else ""
        rows = self.fetchall(
            f"SELECT g.group_id, COALESCE(gs.notify_session,'') AS notify_session, "
            f"COALESCE(gs.monitor_enabled,1) AS monitor_enabled, COALESCE(gs.achievement_enabled,1) AS achievement_enabled, "
            f"COALESCE(gs.rank_push_enabled,0) AS rank_push_enabled, COALESCE(gs.rank_push_global,0) AS rank_push_global, "
            f"COALESCE(gs.updated_at,0) AS updated_at FROM ("
            f"SELECT group_id FROM group_players WHERE steam_id = ? UNION "
            f"SELECT target_group_id AS group_id FROM push_routes WHERE steam_id = ?) g "
            f"LEFT JOIN group_settings gs ON gs.group_id = g.group_id "
            f"WHERE COALESCE(gs.monitor_enabled, 1) = 1 {ach_clause} ORDER BY g.group_id ASC",
            (sid, sid),
        )
        return [row_to_group(r, str(r["group_id"])) for r in rows]

    # ---- active_sessions ----

    @staticmethod
    def _prune_orphans_conn(conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            "SELECT steam_id FROM active_sessions WHERE steam_id NOT IN ("
            "SELECT DISTINCT gp.steam_id FROM group_players gp LEFT JOIN group_settings gs ON gs.group_id = gp.group_id "
            "WHERE COALESCE(gs.monitor_enabled, 1) = 1 UNION "
            "SELECT DISTINCT pr.steam_id FROM push_routes pr LEFT JOIN group_settings gs ON gs.group_id = pr.target_group_id "
            "WHERE COALESCE(gs.monitor_enabled, 1) = 1 UNION "
            "SELECT pb.steam_id FROM player_bindings pb "
            "WHERE NOT EXISTS (SELECT 1 FROM group_players gp2 WHERE gp2.steam_id = pb.steam_id) "
            "AND NOT EXISTS (SELECT 1 FROM push_routes pr2 WHERE pr2.steam_id = pb.steam_id))"
        ).fetchall()
        orphans = [str(r["steam_id"]) for r in rows]
        if orphans:
            conn.executemany("DELETE FROM active_sessions WHERE steam_id = ?", [(s,) for s in orphans])
        return orphans

    def list_active_sessions(self) -> list[ActiveSession]:
        return [ActiveSession.from_dict(r) for r in self.fetchall("SELECT * FROM active_sessions ORDER BY started_at ASC")]

    def get_active_session(self, steam_id: str) -> ActiveSession | None:
        row = self.fetchone("SELECT * FROM active_sessions WHERE steam_id = ?", (str(steam_id).strip(),))
        return ActiveSession.from_dict(row) if row else None

    def upsert_active_session(self, session: ActiveSession) -> None:
        self.execute(
            "INSERT INTO active_sessions(steam_id, game_id, game_name, started_at, state, exited_at, "
            "exit_deadline, last_seen_at, consecutive_failures, player_name, avatar_url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(steam_id) DO UPDATE SET "
            "game_id=excluded.game_id, game_name=excluded.game_name, started_at=excluded.started_at, "
            "state=excluded.state, exited_at=excluded.exited_at, exit_deadline=excluded.exit_deadline, "
            "last_seen_at=excluded.last_seen_at, consecutive_failures=excluded.consecutive_failures, "
            "player_name=excluded.player_name, avatar_url=excluded.avatar_url",
            (
                session.steam_id, session.game_id, session.game_name, float(session.started_at), session.state,
                float(session.exited_at) if session.exited_at is not None else None,
                float(session.exit_deadline) if session.exit_deadline is not None else None,
                float(session.last_seen_at), int(session.consecutive_failures), session.player_name, session.avatar_url,
            ),
        )

    def delete_active_session(self, steam_id: str) -> bool:
        return self.execute("DELETE FROM active_sessions WHERE steam_id = ?", (str(steam_id).strip(),)).rowcount > 0

    # ---- play_sessions & legacy_daily_playtime ----

    def record_play_session(
        self,
        *,
        steam_id: str,
        game_id: str,
        game_name: str,
        started_at: float,
        ended_at: float,
        duration_sec: float | None = None,
        source: str = "live",
    ) -> bool:
        dur = float(duration_sec) if duration_sec is not None else max(0.0, float(ended_at) - float(started_at))
        if dur <= 0.0:
            return False
        cur = self.execute(
            "INSERT OR IGNORE INTO play_sessions(steam_id, game_id, game_name, started_at, ended_at, duration_sec, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (str(steam_id).strip(), str(game_id).strip(), str(game_name or ""), float(started_at), float(ended_at), dur, source),
        )
        return cur.rowcount > 0

    def list_play_sessions(
        self,
        *,
        group_id: str = "",
        steam_id: str = "",
        started_after: float | None = None,
        ended_before: float | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[PlaySession], int]:
        lim, off = max(1, min(int(limit), 200)), max(0, int(offset))
        clauses, params = [], []
        if steam_id.strip():
            clauses.append("ps.steam_id = ?")
            params.append(steam_id.strip())
        if group_id.strip():
            clauses.append("ps.steam_id IN (SELECT steam_id FROM group_players WHERE group_id = ?)")
            params.append(self.resolve_group_id(group_id))
        if started_after is not None:
            clauses.append("ps.ended_at > ?")
            params.append(float(started_after))
        if ended_before is not None:
            clauses.append("ps.started_at < ?")
            params.append(float(ended_before))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        total_row = self.fetchone(f"SELECT COUNT(*) AS cnt FROM play_sessions ps{where}", params)
        total = int(total_row["cnt"]) if total_row else 0
        rows = self.fetchall(
            f"SELECT ps.* FROM play_sessions ps{where} ORDER BY ps.ended_at DESC, ps.id DESC LIMIT ? OFFSET ?",
            (*params, lim, off),
        )
        return [row_to_play_session(r) for r in rows], total

    def list_play_sessions_in_window(
        self, start_ts: float, end_ts: float, *, steam_ids: Iterable[str] | None = None
    ) -> list[dict[str, Any]]:
        sids = [str(s).strip() for s in (steam_ids or ()) if str(s).strip()]
        if steam_ids is not None and not sids:
            return []
        if sids:
            ph = ",".join("?" for _ in sids)
            return self.fetchall(
                f"SELECT * FROM play_sessions WHERE ended_at > ? AND started_at < ? AND steam_id IN ({ph})",
                (float(start_ts), float(end_ts), *sids),
            )
        return self.fetchall("SELECT * FROM play_sessions WHERE ended_at > ? AND started_at < ?", (float(start_ts), float(end_ts)))

    def list_legacy_daily_in_window(
        self, start_day: str, end_day: str, *, steam_ids: Iterable[str] | None = None
    ) -> list[dict[str, Any]]:
        sids = [str(s).strip() for s in (steam_ids or ()) if str(s).strip()]
        if steam_ids is not None and not sids:
            return []
        if sids:
            ph = ",".join("?" for _ in sids)
            return self.fetchall(
                f"SELECT * FROM legacy_daily_playtime WHERE day_key >= ? AND day_key <= ? AND steam_id IN ({ph})",
                (str(start_day), str(end_day), *sids),
            )
        return self.fetchall(
            "SELECT * FROM legacy_daily_playtime WHERE day_key >= ? AND day_key <= ?", (str(start_day), str(end_day))
        )

    # ---- game_cache & achievement_events ----

    def get_game_cache(self, game_id: str) -> dict[str, Any] | None:
        return self.fetchone("SELECT * FROM game_cache WHERE game_id = ?", (str(game_id).strip(),))

    def upsert_game_cache(self, game_id: str, name_zh: str, name_en: str = "", header_url: str = "") -> None:
        gid = str(game_id or "").strip()
        if not gid:
            return
        self.execute(
            "INSERT INTO game_cache(game_id, name_zh, name_en, header_url, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(game_id) DO UPDATE SET "
            "name_zh = CASE WHEN excluded.name_zh != '' THEN excluded.name_zh ELSE game_cache.name_zh END, "
            "name_en = CASE WHEN excluded.name_en != '' THEN excluded.name_en ELSE game_cache.name_en END, "
            "header_url = CASE WHEN excluded.header_url != '' THEN excluded.header_url ELSE game_cache.header_url END, "
            "updated_at = excluded.updated_at",
            (gid, str(name_zh or ""), str(name_en or ""), str(header_url or ""), time.time()),
        )

    def clear_game_cache(self) -> int:
        try:
            return self.execute("DELETE FROM game_cache").rowcount
        except sqlite3.OperationalError:
            return 0

    def list_recorded_achievement_apinames(self, steam_id: str, game_id: str) -> set[str]:
        sid = str(steam_id or "").strip()
        gid = str(game_id or "").strip()
        if not sid or not gid:
            return set()
        rows = self.fetchall(
            "SELECT apiname FROM achievement_events WHERE steam_id = ? AND game_id = ?",
            (sid, gid),
        )
        return {str(r["apiname"]) for r in rows if r["apiname"]}

    def record_achievement_events(
        self,
        *,
        steam_id: str,
        player_name: str,
        game_id: str,
        game_name: str,
        achievements: list[dict[str, Any]],
        unlocked_at: float | None = None,
    ) -> int:
        ts = float(unlocked_at if unlocked_at is not None else time.time())
        rows = [
            (
                str(steam_id).strip(), str(player_name or ""), str(game_id).strip(), str(game_name or ""),
                str(a.get("apiname") or "").strip(), str(a.get("display_name") or a.get("apiname") or ""),
                str(a.get("description") or ""), str(a.get("icon") or a.get("icon_url") or ""),
                a.get("percent") if a.get("percent") is not None else a.get("global_percent"), ts,
            )
            for a in achievements
            if str(a.get("apiname") or "").strip()
        ]
        if not rows:
            return 0
        cur = self.executemany(
            "INSERT OR IGNORE INTO achievement_events(steam_id, player_name, game_id, game_name, apiname, "
            "display_name, description, icon_url, global_percent, unlocked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        return max(0, cur.rowcount)

    def list_achievement_events(
        self, *, steam_id: str = "", group_id: str = "", limit: int = 50
    ) -> list[AchievementEvent]:
        lim = max(1, min(int(limit), 200))
        clauses: list[str] = []
        params: list[Any] = []
        if steam_id.strip():
            clauses.append("steam_id = ?")
            params.append(steam_id.strip())
        if group_id.strip():
            clauses.append("steam_id IN (SELECT steam_id FROM group_players WHERE group_id = ?)")
            params.append(self.resolve_group_id(group_id))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.fetchall(
            f"SELECT * FROM achievement_events{where} ORDER BY unlocked_at DESC, id DESC LIMIT ?",
            (*params, lim),
        )
        return [row_to_achievement(r) for r in rows]
