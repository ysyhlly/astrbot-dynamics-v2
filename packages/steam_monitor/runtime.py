"""Framework-agnostic Steam Monitor v2 runtime wiring store, client, poller, SDK hooks, and REST API."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import ExtensionHandle, ReplyContext, register_extension

from .api import register_steam_api
from .defaults import (
    API_PREFIX,
    PLUGIN_ID,
    PLUGIN_VERSION,
    _is_truthy_clear,
    apply_steam_config_patch,
    build_steam_config_payload,
    load_config_overrides,
    normalize_base_steam_config,
)
from .services import SteamApiClient, SteamCardRenderer, SteamCommandService, SteamLibraryService, SteamPollerService
from .services.html_renderer import is_http_url
from .services.poller import SendCallback, derive_scoped_group_id
from .store import SteamStore

logger = logging.getLogger("steam_monitor.runtime")

CORE_OUTREACH_DISPATCH_PATH = "/api/dynamics/core/outreach/dispatch"

# Lightweight alias/AppID table for known game_wiki titles (order matters: specific variants first).
_WIKI_GAME_MATCHERS: tuple[tuple[str, str, frozenset[str], tuple[str, ...]], ...] = (
    ("slay_the_spire_2", "杀戮尖塔 2", frozenset({"2868840"}), ("slay the spire 2", "slay the spire ii", "杀戮尖塔2", "杀戮尖塔 2")),
    ("slay_the_spire", "杀戮尖塔", frozenset({"646570"}), ("slay the spire", "杀戮尖塔")),
    ("endfield", "明日方舟：终末地", frozenset(), ("endfield", "终末地")),
    ("arknights", "明日方舟", frozenset(), ("arknights", "明日方舟")),
    ("cs", "CS / CS2", frozenset({"730"}), ("counter-strike", "cs2", "cs:go", "csgo", "反恐精英")),
    ("terraria", "泰拉瑞亚", frozenset({"105600"}), ("terraria", "泰拉瑞亚")),
    ("minecraft", "我的世界", frozenset(), ("minecraft", "我的世界")),
    ("delta_force", "三角洲行动", frozenset({"2507950"}), ("delta force", "三角洲行动", "三角洲")),
    ("astral_party", "吉星派对", frozenset({"2622000"}), ("astral party", "吉星派对", "星引擎")),
    ("valorant", "无畏契约", frozenset(), ("valorant", "无畏契约")),
)

_CACHE_SENSITIVE_KEYS = frozenset(
    {
        "steam_api_key",
        "sgdb_api_key",
        "itad_api_key",
        "steam_api_base",
        "steam_store_base",
        "sgdb_api_base",
        "itad_api_base",
        "price_region",
        "cache_cover_hours",
    }
)


def match_wiki_games(players: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Match active Steam players' games against known game_wiki titles without cross-plugin imports."""
    matched: list[tuple[str, str]] = []
    seen: set[str] = set()
    for p in players:
        gid = str(p.get("game_id") or "").strip()
        gname = str(p.get("game_name") or "").strip().casefold()
        for wiki_id, label, appids, keywords in _WIKI_GAME_MATCHERS:
            if wiki_id in seen:
                continue
            if (gid and gid in appids) or (gname and any(kw in gname for kw in keywords)):
                seen.add(wiki_id)
                matched.append((wiki_id, label))
                break
    return matched


def _resolve_local_image_path(ref: str) -> str:
    p = Path(ref)
    return str(p.resolve()) if p.is_file() else ""


def _extract_outreach_group_id(target_umo: str) -> str:
    raw = str(target_umo or "").strip()
    parts = raw.split(":", 2)
    if len(parts) == 3:
        msg_type = parts[1].strip().lower()
        if any(tok in msg_type for tok in ("friend", "private", "direct", "dm", "c2c")):
            return ""
        return parts[2].strip()
    return raw


class SteamMonitorRuntime:
    """Wires SteamStore, SteamApiClient, SteamCardRenderer, SteamPollerService, commands, SDK hooks, and REST API."""

    def __init__(
        self,
        data_dir: str | Path,
        config: dict[str, Any] | None = None,
        *,
        send_callback: SendCallback | None = None,
        html_render_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._config_path = self.data_dir / "steam_config.json"
        self._base_config: dict[str, Any] = normalize_base_steam_config(config)
        self.config: dict[str, Any] = load_config_overrides(self._config_path, self._base_config)
        self.store = SteamStore(self.data_dir / "steam_monitor.db")
        self.client = SteamApiClient(lambda: self.config, store=self.store)
        self.renderer = SteamCardRenderer(html_render_fn=html_render_fn, cards_dir=self.data_dir / "cards")
        self._fallback_send_callback = send_callback
        self.poller = SteamPollerService(
            self.store,
            self.client,
            lambda: self.config,
            self.data_dir / "cards",
            send_callback=self._dispatch_notification if send_callback is not None else None,
            renderer=self.renderer,
        )
        self.commands = SteamCommandService(
            self.store,
            self.client,
            self.poller,
            lambda: self.config,
            renderer=self.renderer,
        )
        self.library = SteamLibraryService(self.store, self.client, lambda: self.config)
        self.handle: ExtensionHandle | None = None

    def get_config_payload(self) -> dict[str, Any]:
        return build_steam_config_payload(self.config)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        prev_cfg = dict(self.config)
        self.config = apply_steam_config_patch(
            self.config, patch, self._config_path, base_config=self._base_config
        )
        if _is_truthy_clear(patch.get("clear_cache")) or any(
            prev_cfg.get(k) != self.config.get(k) for k in _CACHE_SENSITIVE_KEYS
        ):
            self.client.clear_caches()
        return build_steam_config_payload(self.config)

    async def try_dispatch_outreach(
        self,
        target_umo: str,
        text: str,
        image_ref: Path | str | None,
        *,
        reason: str = "steam_monitor",
    ) -> bool:
        """Dispatch proactive Steam alert through Core Outreach if registered.

        Returns True when Core Outreach handled (sent or intentionally suppressed) the notification,
        or False when Core Outreach is unavailable/unregistered and caller should fall back.
        """
        if not target_umo or self.handle is None:
            return False
        panel = self.handle.panel
        if panel.resolve_route("POST", CORE_OUTREACH_DISPATCH_PATH) is None:
            return False

        attachments: list[dict[str, Any]] = []
        ref = str(image_ref or "").strip() if image_ref is not None else ""
        if ref:
            if is_http_url(ref):
                attachments.append({"type": "image", "url": ref})
            elif local_path := await asyncio.to_thread(_resolve_local_image_path, ref):
                attachments.append({"type": "image", "file_path": local_path})

        clean_text = str(text or "").strip()
        if not clean_text and not attachments:
            return True

        try:
            await panel.dispatch(
                "POST",
                CORE_OUTREACH_DISPATCH_PATH,
                body={
                    "umo": target_umo,
                    "group_id": _extract_outreach_group_id(target_umo),
                    "text": clean_text,
                    "reason": reason,
                    "attachments": attachments,
                },
            )
            return True
        except Exception as exc:
            logger.warning("Core outreach dispatch failed (%s), falling back to direct send: %s", target_umo, exc)
            return False

    async def _dispatch_notification(self, target_umo: str, text: str, image_ref: Path | str | None) -> None:
        if await self.try_dispatch_outreach(target_umo, text, image_ref):
            return
        if self._fallback_send_callback is not None:
            await self._fallback_send_callback(target_umo, text, image_ref)

    def _is_game_wiki_available(self) -> bool:
        if self.handle is None:
            return False
        try:
            caps = self.handle.hub.get_capabilities_payload()
            return any(
                str(p.get("plugin_id") or "") == "game_wiki" and bool(p.get("healthy", True))
                for p in (caps.get("plugins") or ())
                if isinstance(p, dict)
            )
        except Exception:
            return False

    def _active_players_for_group(self, umo: str, group_id: str) -> list[dict[str, Any]]:
        if not bool(self.config.get("enabled", True)) or not bool(self.config.get("enable_context_injection", True)):
            return []
        scoped = derive_scoped_group_id(umo, group_id)
        if not scoped:
            return []
        players = self.poller.get_active_players_view(group_id=scoped)
        if not players and group_id and group_id != scoped:
            players = self.poller.get_active_players_view(group_id=group_id)
        return players

    async def before_decision_context(self, ctx: Any) -> Any:
        """Inject lightweight in-memory/SQLite active-playing signal into Core's decision stage (<500ms, zero HTTP)."""
        players = await asyncio.to_thread(
            self._active_players_for_group,
            str(getattr(ctx, "umo", "") or ""),
            str(getattr(ctx, "group_id", "") or ""),
        )
        if not players:
            return ctx
        top = players[:4]
        games = list(dict.fromkeys(str(p.get("game_name") or "").strip() for p in players[:6] if str(p.get("game_name") or "").strip()))
        summary = "；".join(f"{p['player_name']}在玩《{p['game_name']}》({p['duration_text']})" for p in top)
        signal = {
            "active_count": len(players),
            "games": games[:4],
            "players": [
                {
                    "player": p["player_name"],
                    "game": p["game_name"],
                    "game_id": p["game_id"],
                    "duration": p["duration_text"],
                }
                for p in top
            ],
            "summary": summary,
        }
        extra = getattr(ctx, "extra", None)
        if isinstance(extra, dict):
            extra["steam_playing"] = signal
        blocks = getattr(ctx, "context_blocks", None)
        if isinstance(blocks, dict):
            blocks["steam_playing"] = summary
        return ctx

    async def before_reply_context(self, ctx: ReplyContext) -> ReplyContext:
        tier = str(ctx.extra.get("context_tier") or "full").strip().lower()
        if tier == "minimal":
            return ctx
        players = await asyncio.to_thread(self._active_players_for_group, ctx.umo, ctx.group_id)
        if not players:
            return ctx
        if ctx.group_id and ctx.trigger_text.strip():
            scan_parts = [ctx.trigger_text]
            scan_parts.extend(str(r.get("text") or "") for r in (ctx.history or ())[-3:] if isinstance(r, dict))
            scan = " ".join(scan_parts).casefold()
            cues = ("steam", "开黑", "打游戏", "玩游戏", "在玩", "玩啥", "玩什么", "上线", "组队", "联机", "成就", "游玩", "cs2", "dota")
            if not any(c in scan for c in cues) and not any(
                (len(tok := str(p.get(k) or "").strip().casefold()) >= 2 and tok in scan)
                for p in players[:6]
                for k in ("player_name", "game_name")
            ):
                return ctx
        lines = [f"- {p['player_name']} 正在玩《{p['game_name']}》（已玩 {p['duration_text']}）" for p in players[:6]]
        block = "当前群友 Steam 游玩动态：\n" + "\n".join(lines)
        if self._is_game_wiki_available():
            matched = match_wiki_games(players[:6])
            if matched:
                names = "、".join(label for _, label in matched)
                block += f"\n提示：《{names}》已接入游戏百科，如需查图鉴/机制/数值可调用 wiki_search。"
                ctx.extra["steam_wiki_games"] = [gid for gid, _ in matched]
        ctx.add_block("steam_playing", block)
        return ctx

    def start(self, *, start_poller: bool = False) -> ExtensionHandle:
        self.store.init()
        handle = register_extension(
            plugin_id=PLUGIN_ID,
            version=PLUGIN_VERSION,
            title="Steam 监控",
            description="实时 Steam 玩家状态轮询、退出防抖通知、成就追踪、时长统计与群聊游玩感知。",
            official=True,
            api_prefix=API_PREFIX,
        )
        self.handle = handle
        self.poller.set_send_callback(self._dispatch_notification)
        handle.use("before_decision_context", self.before_decision_context, priority=55)
        handle.use("before_reply_context", self.before_reply_context, priority=55)
        register_steam_api(
            handle,
            store=self.store,
            client=self.client,
            poller=self.poller,
            get_config_dict=lambda: self.config,
            get_config_payload=self.get_config_payload,
            update_config=self.update_config,
        )
        if start_poller:
            self.poller.start()
        return handle

    async def astop(self) -> None:
        await self.poller.stop()
        if self.handle is not None:
            self.handle.dispose()
            self.handle = None
        self.store.close()

    def stop(self) -> None:
        self.poller.stop_sync()
        if self.handle is not None:
            self.handle.dispose()
            self.handle = None
        self.store.close()
