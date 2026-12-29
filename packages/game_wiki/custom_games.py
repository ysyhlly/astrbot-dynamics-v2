"""Load historic Wiki entries and validate changes against the enabled game catalog."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from chat_dynamics.sdk.games import BY_ID, DEFAULT_CATALOG, appid, key

from .defaults import DEFAULT_GAMES, GameWikiSpec, WikiSourceSpec, _is_truthy, validate_public_http_url


def _canonical_url(raw_url: str) -> str:
    parsed = urlsplit(str(raw_url or "").strip())
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/") or "/", parsed.query, ""))


def _stable_source_id(game_id: str, api_url: str, page_base: str) -> str:
    identity = _canonical_url(api_url) + "|" + _canonical_url(page_base)
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    return f"{game_id}:custom_{digest}"


def _derive_mediawiki_urls(raw_url: str) -> tuple[str, str]:
    """Infer the MediaWiki script and article paths without fetching the supplied URL."""
    parsed = urlsplit(validate_public_http_url(raw_url))
    origin = f"{parsed.scheme}://{parsed.netloc}"
    host = parsed.hostname.lower().rstrip(".")
    path = parsed.path.rstrip("/")
    if host in {"wiki.biligame.com", "liquipedia.net"}:
        site = path.lstrip("/").partition("/")[0]
        if not site or site in {"api.php", "index.php"}:
            raise ValueError("请填写含游戏目录的 Wiki 网址。")
        base = f"{origin}/{site}/"
        return base + "api.php", base
    if host.endswith(".miraheze.org"):
        return origin + "/w/api.php", origin + "/wiki/"
    if path.endswith(("/api.php", "/index.php")):
        path = path.rsplit("/", 1)[0]
    marker = re.search(r"/(wiki|w)(?:/|$)", path)
    if marker:
        base = origin + path[:marker.start()]
        return base + "/api.php", base + f"/{marker[1]}/"
    prefix = "/w/" if host in {"prts.wiki", "minecraft.wiki"} or host.endswith(".minecraft.wiki") else "/wiki/"
    return origin + path + "/api.php", origin + path + prefix


def _custom_source(source: Any, gid: str, name: str, index: int) -> WikiSourceSpec:
    if not isinstance(source, dict):
        raise ValueError("来源必须是对象。")
    api = str(source.get("api_url") or "").strip()
    page = str(source.get("page_base") or "").strip()
    if source.get("url"):
        inferred_api, inferred_page = _derive_mediawiki_urls(source["url"])
        api = api or inferred_api
        page = page or inferred_page
        fallback_id = _stable_source_id(gid, api, page)
    else:
        # Legacy API-only entries already have positional cache keys and pinned links.
        fallback_id = f"{gid}:custom_{index}"
        page = page or api.rsplit("/", 1)[0] + "/"
    validate_public_http_url(api)
    validate_public_http_url(page)
    return WikiSourceSpec(
        source_id=str(source.get("source_id") or "").strip() or fallback_id,
        label=str(source.get("label") or "").strip() or (urlsplit(api).hostname if source.get("url") else f"{name} Wiki"),
        lang=str(source.get("lang") or "zh").strip().lower(),
        api_url=api,
        page_base=page,
        kind=str(source.get("kind") or "mediawiki").strip().lower(),
        is_esports=bool(source.get("is_esports", False)),
        game_id=gid,
    )


def parse_registry(
    raw_json: str, *, strict: bool, allow_builtin_identity_collisions: bool, include_builtin_sources: bool,
    warnings: list[str] | None,
) -> list[GameWikiSpec]:
    def issue(message: str, *, fatal: bool = True) -> None:
        if strict and fatal:
            raise ValueError(message)
        if warnings is not None:
            warnings.append(message)

    try:
        items = json.loads(raw_json)
    except (ValueError, TypeError):
        issue("自定义 Wiki 需要有效的 JSON 数组。")
        return []
    if not isinstance(items, list):
        issue("自定义 Wiki 配置必须是数组。")
        return []
    games: list[GameWikiSpec] = []
    builtin = {g.game_id: g for g in DEFAULT_GAMES}
    names: dict[str, str] = {}
    appids: dict[str, str] = {}
    if not allow_builtin_identity_collisions:
        names.update((alias, game.game_id) for alias, game in DEFAULT_CATALOG.by_name.items())
        appids.update((number, game.game_id) for number, game in DEFAULT_CATALOG.by_app.items())
    seen_ids: set[str] = set()
    for index, entry in enumerate(items):
        pos = f"第 {index + 1} 款游戏"
        if not isinstance(entry, dict):
            issue(f"{pos}必须是对象。")
            continue
        custom_id = str(entry.get("id") or entry.get("game_id") or "").strip().lower()
        base = BY_ID.get(custom_id)
        name = str(entry.get("name") or (base.name if base else custom_id)).strip()
        if not key(name):
            issue(f"请填写{pos}的名称。")
            continue
        gid = custom_id or "custom_" + hashlib.sha256(key(name).encode()).hexdigest()[:12]
        label = f"{pos}「{name}」"
        if gid in seen_ids:
            issue(f"{label}的 ID 重复。请在同一游戏下添加多个来源。")
            continue
        sources = entry.get("sources", [entry] if entry.get("url") or entry.get("api_url") else [])
        if not isinstance(sources, list):
            issue(f"{label}的 sources 必须是数组。")
            continue
        extras = entry.get("aliases", [])
        if not isinstance(extras, list):
            issue(f"{label}的 aliases 必须是数组。")
            extras = []
        aliases = tuple(dict.fromkeys([
            gid, name.lower(), *((base.name, base.label, *base.aliases) if base else ()),
            *(v.strip().lower() for v in extras if isinstance(v, str) and v.strip()),
        ]))
        defaults = (
            builtin[gid].sources
            if include_builtin_sources and gid in builtin and _is_truthy(entry.get("include_builtin_sources"))
            else ()
        )
        srcs: list[WikiSourceSpec] = []
        for idx, source in enumerate(sources):
            try:
                spec = _custom_source(source, gid, name, idx)
            except ValueError as exc:
                issue(f"{label}第 {idx + 1} 个来源无效。{exc}")
                continue
            if any(
                s.source_id.casefold() == spec.source_id.casefold()
                or _canonical_url(s.api_url) == _canonical_url(spec.api_url)
                for s in (*srcs, *defaults)
            ):
                issue(f"{label}的第 {idx + 1} 个来源与已有来源重复。")
                continue
            srcs.append(spec)
        if not srcs:
            issue(f"{label}至少需要一个有效的 Wiki 来源。")
            continue

        # Keep legacy API-only entries loadable. The SDK reserves preset identities first.
        legacy = not any(isinstance(s, dict) and s.get("url") for s in sources)
        raw_appid = entry.get("steam_appid") or entry.get("appid")
        steam_id = appid(raw_appid)
        if raw_appid not in (None, "", False) and not steam_id:
            issue(f"{label}的 Steam AppID 无效。", fatal=not legacy)
        if base and base.steam_appid:
            steam_id = base.steam_appid
        owner = appids.get(steam_id)
        if owner and owner != gid:
            issue(f"{label}的 Steam AppID {steam_id} 与 {owner} 冲突。", fatal=not (legacy and owner in builtin))
            steam_id = ""
        identities = dict.fromkeys(key(a) for a in (*aliases, name.partition(" (")[0], steam_id) if key(a))
        for identity in identities:
            owner = names.get(identity) or appids.get(identity)
            if owner and owner != gid:
                issue(f"{label}的名称、别名或 ID「{identity}」与 {owner} 冲突。", fatal=not (legacy and owner in builtin))
            names.setdefault(identity, gid)
        if steam_id:
            appids[steam_id] = gid
        seen_ids.add(gid)
        games.append(GameWikiSpec(gid, name, aliases, (*srcs, *defaults), steam_id, index, custom_id))
    return games
