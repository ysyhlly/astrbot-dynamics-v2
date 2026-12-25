"""Domain data models for Steam Monitor v2."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

SessionState = Literal["playing", "confirming_exit"]
EventKind = Literal["started", "closed", "fluctuation"]


@dataclass(frozen=True, slots=True)
class PlayerBinding:
    steam_id: str
    qq_id: str = ""
    nickname: str = ""
    last_persona_name: str = ""
    last_avatar_url: str = ""
    updated_at: float = 0.0
    profile_synced_at: float = 0.0

    @property
    def display_name(self) -> str:
        return self.nickname or self.last_persona_name or self.steam_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "steam_id": self.steam_id,
            "qq_id": self.qq_id,
            "nickname": self.nickname,
            "last_persona_name": self.last_persona_name,
            "last_avatar_url": self.last_avatar_url,
            "display_name": self.display_name,
            "updated_at": float(self.updated_at),
            "profile_synced_at": float(self.profile_synced_at),
        }


@dataclass(frozen=True, slots=True)
class GroupSettings:
    group_id: str
    notify_session: str = ""
    monitor_enabled: bool = True
    achievement_enabled: bool = True
    rank_push_enabled: bool = False
    rank_push_global: bool = False
    updated_at: float = 0.0
    monitor_epoch: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "notify_session": self.notify_session,
            "monitor_enabled": bool(self.monitor_enabled),
            "achievement_enabled": bool(self.achievement_enabled),
            "rank_push_enabled": bool(self.rank_push_enabled),
            "rank_push_global": bool(self.rank_push_global),
            "updated_at": float(self.updated_at),
        }


@dataclass(frozen=True, slots=True)
class ActiveSession:
    """Single-source-of-truth active playing session for a Steam player."""

    steam_id: str
    game_id: str
    game_name: str
    started_at: float
    state: SessionState = "playing"
    exited_at: float | None = None
    exit_deadline: float | None = None
    last_seen_at: float = 0.0
    consecutive_failures: int = 0
    player_name: str = ""
    avatar_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "steam_id": self.steam_id,
            "game_id": self.game_id,
            "game_name": self.game_name,
            "started_at": float(self.started_at),
            "state": self.state,
            "exited_at": float(self.exited_at) if self.exited_at is not None else None,
            "exit_deadline": float(self.exit_deadline) if self.exit_deadline is not None else None,
            "last_seen_at": float(self.last_seen_at),
            "consecutive_failures": int(self.consecutive_failures),
            "player_name": self.player_name,
            "avatar_url": self.avatar_url,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ActiveSession:
        state_raw = str(data.get("state") or "playing")
        state: SessionState = "confirming_exit" if state_raw == "confirming_exit" else "playing"
        exited_raw = data.get("exited_at")
        deadline_raw = data.get("exit_deadline")
        return cls(
            steam_id=str(data.get("steam_id") or data.get("sid") or ""),
            game_id=str(data.get("game_id") or data.get("gameid") or ""),
            game_name=str(data.get("game_name") or ""),
            started_at=float(data.get("started_at") or 0.0),
            state=state,
            exited_at=float(exited_raw) if exited_raw is not None else None,
            exit_deadline=float(deadline_raw) if deadline_raw is not None else None,
            last_seen_at=float(data.get("last_seen_at") or 0.0),
            consecutive_failures=int(data.get("consecutive_failures") or 0),
            player_name=str(data.get("player_name") or ""),
            avatar_url=str(data.get("avatar_url") or ""),
        )


@dataclass(frozen=True, slots=True)
class SessionEvent:
    """State transition event emitted by the pure session state machine."""

    kind: EventKind
    steam_id: str
    game_id: str
    game_name: str
    started_at: float
    ended_at: float | None = None
    duration_sec: float = 0.0
    player_name: str = ""
    avatar_url: str = ""
    stale: bool = False


@dataclass(frozen=True, slots=True)
class PlaySession:
    id: int
    steam_id: str
    game_id: str
    game_name: str
    started_at: float
    ended_at: float
    duration_sec: float
    source: str = "live"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": int(self.id),
            "steam_id": self.steam_id,
            "game_id": self.game_id,
            "game_name": self.game_name,
            "started_at": float(self.started_at),
            "ended_at": float(self.ended_at),
            "duration_sec": float(self.duration_sec),
            "duration_min": round(float(self.duration_sec) / 60.0, 1),
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class AchievementEvent:
    id: int
    steam_id: str
    player_name: str
    game_id: str
    game_name: str
    apiname: str
    display_name: str
    description: str
    icon_url: str
    global_percent: float | None
    unlocked_at: float
    time_source: str = "legacy"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": int(self.id),
            "steam_id": self.steam_id,
            "player_name": self.player_name,
            "game_id": self.game_id,
            "game_name": self.game_name,
            "apiname": self.apiname,
            "display_name": self.display_name,
            "description": self.description,
            "icon_url": self.icon_url,
            "global_percent": self.global_percent,
            "unlocked_at": float(self.unlocked_at),
            "time_source": self.time_source,
        }


@dataclass(frozen=True, slots=True)
class PlayerStatus:
    steam_id: str
    persona_name: str
    personastate: int = 0
    game_id: str | None = None
    game_name: str | None = None
    avatar_url: str = ""
    profile_url: str = ""
    last_logoff: int | None = None
    visibility: int = 1

    @property
    def is_online(self) -> bool:
        return self.personastate > 0 or bool(self.game_id)

    @property
    def is_playing(self) -> bool:
        return bool(self.game_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "steam_id": self.steam_id,
            "persona_name": self.persona_name,
            "personastate": int(self.personastate),
            "is_online": self.is_online,
            "is_playing": self.is_playing,
            "game_id": self.game_id,
            "game_name": self.game_name,
            "avatar_url": self.avatar_url,
            "profile_url": self.profile_url,
            "last_logoff": self.last_logoff,
            "visibility": int(self.visibility),
        }
