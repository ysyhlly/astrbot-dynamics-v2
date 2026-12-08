"""Steam Monitor HTML/CSS dark-theme card renderer (Jinja2 + AstrBot html_render)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import secrets
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .card_renderer import prune_old_cards, render_status_card_file
from .html_render_cards import (
    TEMPLATE_PREPARERS,
    prepare_achievement,
    prepare_game_end,
    prepare_game_start,
    prepare_player_list,
    prepare_rank,
)
from .state_machine import end_game_tip, format_duration

logger = logging.getLogger("steam_monitor.html_renderer")

_DEFAULT_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"


def is_http_url(ref: Any) -> bool:
    """Return True if ``ref`` is an HTTP(S) image URL."""
    if not isinstance(ref, str):
        return False
    return ref.strip().startswith(("http://", "https://"))


def normalize_image_ref(ref: str | Path | None) -> Path | str | None:
    """Convert local path strings to Path while preserving HTTP(S) URLs as str."""
    if ref is None:
        return None
    if isinstance(ref, Path):
        return ref
    text = str(ref).strip()
    if not text:
        return None
    if is_http_url(text):
        return text
    return Path(text)


def _escape_jinja_delimiters(html: str) -> str:
    """Escape literal ``{{`` / ``{%`` / ``{#`` in rendered HTML so remote Jinja2 t2i servers never misparse player/game names."""
    return html.replace("{{", "&#123;&#123;").replace("{%", "&#123;%").replace("{#", "&#123;#")


def _persist_rendered_png(raw: bytes, output_dir: Path) -> str:
    output_dir.mkdir(parents=True, exist_ok=True)
    filename = f"steam_html_{int(time.time() * 1000)}_{secrets.token_hex(4)}.png"
    target = output_dir / filename
    tmp_path = output_dir / f".{filename}.tmp"
    tmp_path.write_bytes(raw)
    os.replace(tmp_path, target)
    prune_old_cards(output_dir)
    return str(target)


class SteamCardRenderer:
    """Renders dark-theme Steam cards via lazy Jinja2 + AstrBot ``html_render`` with graceful fallback."""

    def __init__(
        self,
        html_render_fn: Callable[..., Any] | None = None,
        template_dir: Path | None = None,
        cards_dir: Path | None = None,
    ) -> None:
        self._html_render_fn = html_render_fn
        self._template_dir = Path(template_dir) if template_dir else _DEFAULT_TEMPLATE_DIR
        self._cards_dir = Path(cards_dir) if cards_dir else None
        self._env: Any = None

    @property
    def template_dir(self) -> Path:
        return self._template_dir

    @property
    def has_html_renderer(self) -> bool:
        return callable(self._html_render_fn)

    def set_html_render_fn(self, html_render_fn: Callable[..., Any] | None) -> None:
        self._html_render_fn = html_render_fn

    def _get_env(self) -> Any:
        if self._env is None:
            from jinja2 import Environment, FileSystemLoader, select_autoescape

            self._env = Environment(
                loader=FileSystemLoader(str(self._template_dir)),
                autoescape=select_autoescape(["html", "xml"]),
                trim_blocks=True,
                lstrip_blocks=True,
            )
        return self._env

    def _render_html(self, template_name: str, context: dict[str, Any]) -> str:
        template = self._get_env().get_template(template_name)
        return str(template.render(**context))

    async def _html_to_image(self, html: str, *, width: int = 760) -> str | None:
        if not callable(self._html_render_fn):
            return None

        opts: dict[str, Any] = {
            "type": "png",
            "full_page": True,
            "scale": "device",
            "timeout": 30000,
        }
        _ = width  # Card width is strictly enforced in HTML/CSS (.steam-card width)
        safe_html = _escape_jinja_delimiters(html)

        try:
            try:
                result = self._html_render_fn(safe_html, {}, return_url=False, options=opts)
            except TypeError:
                try:
                    result = self._html_render_fn(safe_html, {}, options=opts)
                except TypeError:
                    result = self._html_render_fn(safe_html, {}, False, opts)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # noqa: BLE001
            logger.warning("Steam card html_render failed, falling back: %s", exc)
            return None

        if result is None:
            return None
        if isinstance(result, (Path, str)):
            ref = str(result).strip()
            if not ref:
                return None
            if is_http_url(ref):
                return ref
            if await asyncio.to_thread(Path(ref).is_file):
                return ref
            logger.warning("html_render returned non-existent local path (%s), falling back", ref)
            return None
        if isinstance(result, (bytes, bytearray)):
            raw_bytes = bytes(result)
            if not raw_bytes:
                return None
            try:
                out_dir = self._cards_dir or (Path(tempfile.gettempdir()) / "steam_monitor_cards")
                return await asyncio.to_thread(_persist_rendered_png, raw_bytes, out_dir)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to persist rendered PNG bytes: %s", exc)
                return None

        logger.warning("Unexpected html_render return type: %s", type(result).__name__)
        return None

    def render_template_html(self, template_name: str, data: dict[str, Any]) -> str:
        """Synchronously render a named template with normalized context (for unit tests/inspection)."""
        preparer = TEMPLATE_PREPARERS.get(template_name)
        if preparer is not None:
            ctx, _ = preparer(data)
            return self._render_html(template_name, ctx)
        return self._render_html(template_name, dict(data))

    async def _render_card(
        self,
        template_name: str,
        preparer: Callable[[dict[str, Any]], tuple[dict[str, Any], str]],
        data: dict[str, Any],
    ) -> tuple[str | None, str]:
        ctx, fallback_text = preparer(data)
        try:
            html = self._render_html(template_name, ctx)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to render template %s: %s", template_name, exc)
            return None, fallback_text
        image_ref = await self._html_to_image(html, width=int(ctx.get("card_width", 760)))
        return image_ref, fallback_text

    async def render_game_start(self, data: dict[str, Any]) -> tuple[str | None, str]:
        return await self._render_card("game_start.html", prepare_game_start, data)

    async def render_game_end(self, data: dict[str, Any]) -> tuple[str | None, str]:
        return await self._render_card("game_end.html", prepare_game_end, data)

    async def render_achievement(self, data: dict[str, Any]) -> tuple[str | None, str]:
        return await self._render_card("achievement.html", prepare_achievement, data)

    async def render_player_list(self, data: dict[str, Any]) -> tuple[str | None, str]:
        return await self._render_card("player_list.html", prepare_player_list, data)

    async def render_rank(self, data: dict[str, Any]) -> tuple[str | None, str]:
        return await self._render_card("rank.html", prepare_rank, data)


async def enrich_rank_entries(
    ranked: list[dict[str, Any]],
    *,
    store: Any,
    client: Any,
    last_statuses: dict[str, Any] | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Enrich aggregated playtime rows with display name, avatar URL, and top game cover URL."""
    statuses = last_statuses or {}
    entries: list[dict[str, Any]] = []
    for idx, row in enumerate(ranked[: max(1, int(limit))], start=1):
        sid = str(row.get("steam_id") or "").strip()
        binding = await asyncio.to_thread(store.get_binding, sid) if sid else None
        st = statuses.get(sid)
        pname = (binding.display_name if binding else "") or (st.persona_name if st else "") or sid
        avatar_url = (binding.last_avatar_url if binding else "") or (st.avatar_url if st else "")
        top_gid = str(row.get("top_game_id") or "").strip()
        top_cover = await client.get_cover_url(top_gid) if top_gid and hasattr(client, "get_cover_url") else ""
        entries.append(
            {
                "rank": idx,
                "steam_id": sid,
                "player_name": pname,
                "avatar_url": avatar_url,
                "total_seconds": float(row.get("total_seconds") or 0.0),
                "total_minutes": float(row.get("total_minutes") or 0.0),
                "top_game_id": top_gid,
                "top_game_name": str(row.get("top_game_name") or "").strip(),
                "top_cover_url": top_cover,
                "games": list(row.get("games") or []),
            }
        )
    return entries


async def render_card_with_pillow_fallback(
    renderer: SteamCardRenderer | None,
    *,
    render_html: Callable[[SteamCardRenderer], Awaitable[tuple[str | None, str]]],
    cards_dir: Path,
    pillow_filename: str,
    pillow_kwargs: dict[str, Any],
) -> Path | str | None:
    """Prefer HTML/CSS card rendering, gracefully degrading to Pillow card, then None (plain text)."""
    if renderer is not None and renderer.has_html_renderer:
        try:
            img_ref, _ = await render_html(renderer)
            norm = normalize_image_ref(img_ref)
            if norm is not None:
                if isinstance(norm, str) or await asyncio.to_thread(norm.is_file):
                    return norm
                logger.warning("HTML card path missing on disk (%s), degrading to Pillow", norm)
        except Exception as exc:  # noqa: BLE001
            logger.warning("HTML card render raised error, degrading to Pillow: %s", exc)
    try:
        return await asyncio.to_thread(render_status_card_file, cards_dir, pillow_filename, **pillow_kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Pillow fallback card render failed: %s", exc)
        return None


async def render_daily_rank_card(
    renderer: SteamCardRenderer | None,
    *,
    cards_dir: Path,
    group_id: str,
    is_global: bool,
    yday_key: str,
    yday_label: str,
    now_ts: float,
    total_players: int,
    total_seconds: float,
    entries: list[dict[str, Any]],
    fallback_lines: list[str],
) -> Path | str | None:
    grp_lbl = "全群汇总" if is_global else f"群 {group_id.rsplit(':', 1)[-1]}"
    payload = {
        "title": "全群昨日 Steam 游玩时长榜" if is_global else "昨日 Steam 游玩时长榜",
        "date_label": yday_label,
        "group_label": grp_lbl,
        "player_count": total_players,
        "total_seconds": total_seconds,
        "timestamp": now_ts,
        "entries": entries,
    }
    return await render_card_with_pillow_fallback(
        renderer,
        render_html=lambda r: r.render_rank(payload),
        cards_dir=cards_dir,
        pillow_filename=f"card_rank_{group_id.replace(':', '_')}_{yday_key}.png",
        pillow_kwargs={
            "badge": "昨日时长榜",
            "title": f"Steam 昨日排行（{yday_label}）",
            "subtitle": f"{'全服' if is_global else '本群'}共 {total_players} 位玩家上榜",
            "lines": fallback_lines,
            "accent": "blue",
            "max_lines": 20,
        },
    )


async def render_switch_card(
    renderer: SteamCardRenderer | None,
    *,
    cards_dir: Path,
    steam_id: str,
    player_name: str,
    avatar_url: str,
    closed_game_name: str,
    closed_dur_str: str,
    started_game_id: str,
    started_game_name: str,
    cover_url: str,
    started_at: float,
    ts_int: int,
) -> Path | str | None:
    switch_note = f"刚结束：《{closed_game_name}》（{closed_dur_str}）"
    payload = {
        "player_name": player_name,
        "avatar_url": avatar_url,
        "game_name": started_game_name,
        "appid": started_game_id,
        "cover_url": cover_url,
        "started_at": started_at,
        "steam_id": steam_id,
        "status_badge": "切换游戏",
        "switch_note": switch_note,
    }
    return await render_card_with_pillow_fallback(
        renderer,
        render_html=lambda r: r.render_game_start(payload),
        cards_dir=cards_dir,
        pillow_filename=f"card_switch_{steam_id}_{ts_int}.png",
        pillow_kwargs={
            "badge": "切换游戏",
            "title": player_name,
            "subtitle": f"正在游玩《{started_game_name}》",
            "lines": [switch_note, f"AppID: {started_game_id}"],
            "accent": "green",
        },
    )


async def render_session_card(
    renderer: SteamCardRenderer | None,
    *,
    cards_dir: Path,
    ev: Any,
    player_name: str,
    avatar_url: str,
    cover_url: str,
    ts_int: int,
) -> Path | str | None:
    if ev.kind == "closed":
        dur_str, tip = format_duration(ev.duration_sec), end_game_tip(ev.duration_sec / 60.0)
        payload = {
            "player_name": player_name,
            "avatar_url": avatar_url,
            "game_name": ev.game_name,
            "appid": ev.game_id,
            "cover_url": cover_url,
            "duration_sec": ev.duration_sec,
            "duration_text": dur_str,
            "ended_at": ev.ended_at or float(ts_int),
            "tip": tip,
        }
        return await render_card_with_pillow_fallback(
            renderer,
            render_html=lambda r: r.render_game_end(payload),
            cards_dir=cards_dir,
            pillow_filename=f"card_closed_{ev.steam_id}_{ts_int}.png",
            pillow_kwargs={
                "badge": "结束游玩",
                "title": player_name,
                "subtitle": f"《{ev.game_name}》 · 本次 {dur_str}",
                "lines": [tip],
                "accent": "amber",
            },
        )
    is_start = ev.kind == "started"
    payload = {
        "player_name": player_name,
        "avatar_url": avatar_url,
        "game_name": ev.game_name,
        "appid": ev.game_id,
        "cover_url": cover_url,
        "started_at": ev.started_at,
        "steam_id": ev.steam_id,
        "status_badge": "正在游玩" if is_start else "状态恢复",
        "switch_note": "" if is_start else "防抖窗口内自动续接会话",
    }
    return await render_card_with_pillow_fallback(
        renderer,
        render_html=lambda r: r.render_game_start(payload),
        cards_dir=cards_dir,
        pillow_filename=f"card_{ev.kind}_{ev.steam_id}_{ts_int}.png",
        pillow_kwargs={
            "badge": "开始游玩" if is_start else "状态恢复",
            "title": player_name,
            "subtitle": f"{'正在游玩' if is_start else '继续游玩'}《{ev.game_name}》",
            "lines": [f"SteamID: {ev.steam_id}", f"AppID: {ev.game_id}"] if is_start else ["防抖窗口内自动续接会话"],
            "accent": "green" if is_start else "blue",
        },
    )


async def render_achievement_card(
    renderer: SteamCardRenderer | None,
    *,
    cards_dir: Path,
    steam_id: str,
    player_name: str,
    avatar_url: str,
    game_id: str,
    game_name: str,
    cover_url: str,
    items: list[dict[str, Any]],
    ts_int: int,
) -> Path | str | None:
    payload = {
        "player_name": player_name,
        "avatar_url": avatar_url,
        "game_name": game_name,
        "appid": game_id,
        "cover_url": cover_url,
        "timestamp": float(ts_int),
        "achievements": items,
    }
    lines = [
        f"• {it['display_name']}" + (f" ({it['percent']:.1f}%)" if isinstance(it.get("percent"), (int, float)) else "")
        for it in items[:10]
    ]
    return await render_card_with_pillow_fallback(
        renderer,
        render_html=lambda r: r.render_achievement(payload),
        cards_dir=cards_dir,
        pillow_filename=f"card_ach_{steam_id}_{ts_int}.png",
        pillow_kwargs={
            "badge": "成就解锁",
            "title": player_name,
            "subtitle": f"《{game_name}》 新解锁 {len(items)} 项成就",
            "lines": lines,
            "accent": "blue",
        },
    )

