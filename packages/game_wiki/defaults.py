"""Constants, built-in Wiki registry, and config helpers for game_wiki (Dynamics v2)."""

from __future__ import annotations

import ipaddress
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from chat_dynamics.sdk.games import BY_ID, appid, game_fields

PLUGIN_ID = "game_wiki"
PLUGIN_VERSION = "2.5.2+local.20261226.1"
API_PREFIX = "/api/dynamics/wiki"
CONFIG_ALIAS_PREFIX = "/api/dynamics/game_wiki"
TAB_ID = "game_wiki"
TAB_ORDER = 55
USER_AGENT = "AstrBotDynamicsGameWiki/2.0 (https://github.com/ysyhlly/astrbot-dynamics-v2; local-bot)"
FOREGROUND_MAX_WAIT_SEC = 6.0

_SCHEMA_CACHE: dict[str, Any] | None = None
_MANAGER_CACHE: Any = None

DEFAULT_CONFIG: dict[str, Any] = {
    "default_max_chars": 6000,
    "page_cache_ttl_hours": 24,
    "search_cache_ttl_hours": 6,
    "codex_cache_ttl_hours": 12,
    "enable_esports_liquipedia": True,
    "enable_english_fallback": True,
    "proxy_url": "",
    "custom_wikis_json": "[]",
    "max_query_variants": 3,
}


@dataclass(frozen=True, slots=True)
class WikiSourceSpec:
    source_id: str
    label: str
    lang: str  # "zh" | "en" | "multi"
    api_url: str
    page_base: str
    kind: str = "mediawiki"  # "mediawiki" | "spire_codex"
    is_esports: bool = False
    min_interval_sec: float = 0.25
    parse_interval_sec: float = 0.25
    game_id: str = ""  # Custom sources can reuse even a built-in source ID.


@dataclass(frozen=True, slots=True)
class GameWikiSpec:
    game_id: str
    name: str
    aliases: tuple[str, ...]
    sources: tuple[WikiSourceSpec, ...] = field(default_factory=tuple)
    steam_appid: str = ""


DEFAULT_GAMES: tuple[GameWikiSpec, ...] = (
    GameWikiSpec(
        **game_fields("astral_party"),
        sources=(
            WikiSourceSpec(
                source_id="astral_party:bwiki",
                label="吉星派对 BWIKI (中文)",
                lang="zh",
                api_url="https://wiki.biligame.com/starengine/api.php",
                page_base="https://wiki.biligame.com/starengine/",
            ),
            WikiSourceSpec(
                source_id="astral_party:miraheze",
                label="Astral Party Wiki (Miraheze EN)",
                lang="en",
                api_url="https://astralparty.miraheze.org/w/api.php",
                page_base="https://astralparty.miraheze.org/wiki/",
            ),
        ),
    ),
    GameWikiSpec(
        **game_fields("delta_force"),
        sources=(
            WikiSourceSpec(
                source_id="delta_force:bwiki",
                label="三角洲行动 BWIKI (中文)",
                lang="zh",
                api_url="https://wiki.biligame.com/deltaoperation2024/api.php",
                page_base="https://wiki.biligame.com/deltaoperation2024/",
            ),
        ),
    ),
    GameWikiSpec(
        **game_fields("duckov"),
        sources=(
            WikiSourceSpec(
                source_id="duckov:bwiki",
                label="逃离鸭科夫 BWIKI (中文)",
                lang="zh",
                api_url="https://wiki.biligame.com/duckov/api.php",
                page_base="https://wiki.biligame.com/duckov/",
                min_interval_sec=1.2,
            ),
            WikiSourceSpec(
                source_id="duckov:fandom",
                label="Escape From Duckov Wiki (Fandom EN)",
                lang="en",
                api_url="https://escape-from-duckov.fandom.com/api.php",
                page_base="https://escape-from-duckov.fandom.com/wiki/",
            ),
        ),
    ),
    GameWikiSpec(
        **game_fields("valorant"),
        sources=(
            WikiSourceSpec(
                source_id="valorant:bwiki",
                label="无畏契约 BWIKI (中文)",
                lang="zh",
                api_url="https://wiki.biligame.com/valorant/api.php",
                page_base="https://wiki.biligame.com/valorant/",
            ),
            WikiSourceSpec(
                source_id="valorant:playvalorant",
                label="PlayValorant Wiki (EN)",
                lang="en",
                api_url="https://wiki.playvalorant.com/api.php",
                page_base="https://wiki.playvalorant.com/wiki/",
            ),
            WikiSourceSpec(
                source_id="valorant:fandom",
                label="Valorant Fandom Wiki (EN)",
                lang="en",
                api_url="https://valorant.fandom.com/api.php",
                page_base="https://valorant.fandom.com/wiki/",
            ),
            WikiSourceSpec(
                source_id="valorant:liquipedia",
                label="Liquipedia VALORANT (电竞)",
                lang="en",
                api_url="https://liquipedia.net/valorant/api.php",
                page_base="https://liquipedia.net/valorant/",
                is_esports=True,
                min_interval_sec=2.2,
                parse_interval_sec=30.5,
            ),
        ),
    ),
    GameWikiSpec(
        **game_fields("cs"),
        sources=(
            WikiSourceSpec(
                source_id="cs:fandom",
                label="Counter-Strike Wiki (EN)",
                lang="en",
                api_url="https://counterstrike.fandom.com/api.php",
                page_base="https://counterstrike.fandom.com/wiki/",
            ),
            WikiSourceSpec(
                source_id="cs:liquipedia",
                label="Liquipedia Counter-Strike (电竞)",
                lang="en",
                api_url="https://liquipedia.net/counterstrike/api.php",
                page_base="https://liquipedia.net/counterstrike/",
                is_esports=True,
                min_interval_sec=2.2,
                parse_interval_sec=30.5,
            ),
        ),
    ),
    GameWikiSpec(
        **game_fields("minecraft"),
        sources=(
            WikiSourceSpec(
                source_id="minecraft:zh",
                label="中文 Minecraft Wiki",
                lang="zh",
                api_url="https://zh.minecraft.wiki/api.php",
                page_base="https://zh.minecraft.wiki/w/",
            ),
            WikiSourceSpec(
                source_id="minecraft:en",
                label="Minecraft Wiki (EN)",
                lang="en",
                api_url="https://minecraft.wiki/api.php",
                page_base="https://minecraft.wiki/w/",
            ),
        ),
    ),
    GameWikiSpec(
        **game_fields("arknights"),
        sources=(
            WikiSourceSpec(
                source_id="arknights:prts",
                label="PRTS 明日方舟中文 Wiki",
                lang="zh",
                api_url="https://prts.wiki/api.php",
                page_base="https://prts.wiki/w/",
            ),
            WikiSourceSpec(
                source_id="arknights:wikigg",
                label="Arknights Terra Wiki (EN)",
                lang="en",
                api_url="https://arknights.wiki.gg/api.php",
                page_base="https://arknights.wiki.gg/wiki/",
            ),
        ),
    ),
    GameWikiSpec(
        **game_fields("endfield"),
        sources=(
            WikiSourceSpec(
                source_id="endfield:bwiki",
                label="明日方舟终末地 BWIKI (中文)",
                lang="zh",
                api_url="https://wiki.biligame.com/zmd/api.php",
                page_base="https://wiki.biligame.com/zmd/",
            ),
            WikiSourceSpec(
                source_id="endfield:wikigg",
                label="Endfield Talos Wiki (EN)",
                lang="en",
                api_url="https://endfield.wiki.gg/api.php",
                page_base="https://endfield.wiki.gg/wiki/",
            ),
        ),
    ),
    GameWikiSpec(
        **game_fields("slay_the_spire"),
        sources=(
            WikiSourceSpec(
                source_id="slay_the_spire:wikigg",
                label="Slay the Spire Wiki (wiki.gg EN)",
                lang="en",
                api_url="https://slaythespire.wiki.gg/api.php",
                page_base="https://slaythespire.wiki.gg/wiki/",
            ),
            WikiSourceSpec(
                source_id="slay_the_spire:fandom",
                label="Slay the Spire Fandom Wiki (EN)",
                lang="en",
                api_url="https://slay-the-spire.fandom.com/api.php",
                page_base="https://slay-the-spire.fandom.com/wiki/",
            ),
        ),
    ),
    GameWikiSpec(
        **game_fields("slay_the_spire_2"),
        sources=(
            WikiSourceSpec(
                source_id="slay_the_spire_2:spire_codex",
                label="Spire Codex 官方解包图鉴 (简中/EN)",
                lang="multi",
                api_url="https://spire-codex.com/api",
                page_base="https://spire-codex.com/",
                kind="spire_codex",
            ),
        ),
    ),
    GameWikiSpec(
        **game_fields("terraria"),
        sources=(
            WikiSourceSpec(
                source_id="terraria:zh",
                label="中文 Terraria Wiki (wiki.gg)",
                lang="zh",
                api_url="https://terraria.wiki.gg/zh/api.php",
                page_base="https://terraria.wiki.gg/zh/wiki/",
            ),
            WikiSourceSpec(
                source_id="terraria:en",
                label="Terraria Wiki (wiki.gg EN)",
                lang="en",
                api_url="https://terraria.wiki.gg/api.php",
                page_base="https://terraria.wiki.gg/wiki/",
            ),
        ),
    ),
)

ESPORTS_KEYWORDS: tuple[str, ...] = (
    "major",
    "vct",
    "masters",
    "champions",
    "iem",
    "blast",
    "esl",
    "pgl",
    "hltv",
    "navi",
    "faze",
    "vitality",
    "g2",
    "spirit",
    "edg",
    "fpx",
    "blg",
    "prx",
    "fnatic",
    "sentinels",
    "战队",
    "选手",
    "赛事",
    "冠军",
    "转会",
    "赛程",
    "联赛",
    "大师赛",
)

# Chinese -> English term glossary for games whose wiki sources are English-only.
# Used by the query rewriter when the original Chinese term returns no hit.
TERM_GLOSSARY: dict[str, dict[str, str]] = {
    "slay_the_spire": {
        "铁甲战士": "Ironclad",
        "静默猎手": "The Silent",
        "故障机器人": "Defect",
        "观者": "Watcher",
        "壁垒": "Barricade",
        "愤怒": "Anger",
        "撕裂": "Rupture",
        "燃烧": "Combust",
        "恶魔形态": "Demon Form",
        "旋风斩": "Whirlwind",
        "死亡收割": "Reaper",
        "重锤": "Heavy Blade",
        "完美": "Perfected Strike",
        "腐化": "Corruption",
        "灵动": "Finesse",
        "刀刃之舞": "Blade Dance",
        "催化剂": "Catalyst",
        "电击": "Zap",
        "偏差认知": "Biased Cognition",
        "集中": "Focus",
        "发泄": "Vent Steam",
        "神化": "Devotion",
        "暴怒": "Wrath",
        "心灵堡垒": "Mental Fortress",
        "易经": "I Ching",
    },
    "slay_the_spire_2": {
        "亡灵契约师": "Necrobinder",
        "储君": "Regent",
        "铁甲战士": "Ironclad",
        "静默猎手": "The Silent",
        "故障机器人": "Defect",
    },
    "cs": {
        "沙鹰": "Desert Eagle",
        "沙漠之鹰": "Desert Eagle",
        "大狙": "AWP",
        "鸟狙": "SSG 08",
        "小手枪": "USP-S",
        "燃烧瓶": "Molotov",
        "闪光弹": "Flashbang",
        "烟雾弹": "Smoke grenade",
        "高爆手雷": "HE grenade",
        "诱饵弹": "Decoy grenade",
        "护甲": "Kevlar",
        "头盔": "Helmet",
        "拆弹器": "Defuse kit",
        "钳子": "Defuse kit",
        "沙二": "Dust II",
        "荒漠迷城": "Mirage",
        "炼狱小镇": "Inferno",
        "核子危机": "Nuke",
        "死亡游乐园": "Overpass",
        "殒命大厦": "Vertigo",
        "远古遗迹": "Ancient",
        "阿努比斯": "Anubis",
        "炙热沙城": "Dust II",
    },
    "valorant": {
        "捷风": "Jett",
        "猎枭": "Sova",
        "幽影": "Omen",
        "不死鸟": "Phoenix",
        "奇乐": "Killjoy",
        "零": "Cypher",
        "贤者": "Sage",
        "炼狱": "Brimstone",
        "雷兹": "Raze",
        "夜露": "Yoru",
        "星礈": "Astra",
        "霓虹": "Neon",
        "尚勃勒": "Chamber",
        "钢锁": "KAY/O",
        "黑梦": "Fade",
        "盖可": "Gekko",
        "暮蝶": "Clove",
        "壹决": "Iso",
        "暮尚": "Vyse",
        "钛狐": "Tejo",
        "幻棱": "Waylay",
    },
}


def get_config_manager() -> Any:
    global _MANAGER_CACHE
    if _MANAGER_CACHE is None:
        from chat_dynamics.sdk import ConfigSchemaManager

        _MANAGER_CACHE = ConfigSchemaManager.from_file(Path(__file__).resolve().parent / "config_schema.json")
    return _MANAGER_CACHE


def load_conf_schema() -> dict[str, Any]:
    global _SCHEMA_CACHE
    if _SCHEMA_CACHE is not None:
        return dict(_SCHEMA_CACHE)
    schema_path = Path(__file__).resolve().parent / "_conf_schema.json"
    if schema_path.is_file():
        try:
            loaded = json.loads(schema_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                _SCHEMA_CACHE = loaded
                return dict(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val == 1
    return str(val or "").strip().lower() in {"true", "1", "yes", "on"}


def normalize_wiki_config(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    mgr = get_config_manager()
    normalized = mgr.normalize(raw if isinstance(raw, dict) else {})
    normalized["proxy_url"] = str(normalized.get("proxy_url") or "").strip()
    normalized["custom_wikis_json"] = str(normalized.get("custom_wikis_json") or "[]").strip() or "[]"
    return normalized


def load_wiki_config(config_path: Path, base_config: dict[str, Any] | None = None) -> dict[str, Any]:
    merged = normalize_wiki_config(base_config)
    if config_path.is_file():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                merged = normalize_wiki_config({**merged, **loaded})
        except (OSError, json.JSONDecodeError):
            pass
    return merged


def save_wiki_config(config_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_wiki_config(config)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
    return normalized


def apply_wiki_config_patch(
    current: dict[str, Any],
    patch: dict[str, Any] | None,
    config_path: Path,
) -> dict[str, Any]:
    raw = dict(patch or {})
    if _is_truthy(raw.get("reset")):
        gid = str(raw.get("group_id") or "").strip() or None
        return reset_wiki_config(current, config_path, group_id=gid)
    body = raw.get("config") if isinstance(raw.get("config"), dict) else raw
    mgr = get_config_manager()
    clean_patch = {k: v for k, v in dict(body).items() if k in mgr.items_by_key}
    merged = mgr.merge_patch(current, clean_patch)
    return save_wiki_config(config_path, merged)


def reset_wiki_config(
    current: dict[str, Any],
    config_path: Path,
    *,
    group_id: str | None = None,
) -> dict[str, Any]:
    mgr = get_config_manager()
    gid = str(group_id or "").strip() or None
    updated = mgr.reset_group(current, group_id=gid)
    return save_wiki_config(config_path, updated)


def build_wiki_config_payload(cfg: dict[str, Any]) -> dict[str, Any]:
    mgr = get_config_manager()
    normalized = normalize_wiki_config(cfg)
    payload = mgr.to_api_payload(normalized)
    payload["values"] = dict(payload["config"])
    payload["schema"] = load_conf_schema()
    return payload


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if host.startswith(("0x", "0o")) or host.isdigit():
        try:
            return ipaddress.ip_address(int(host, 0))
        except ValueError:
            return None
    return None


def validate_public_http_url(raw_url: str) -> str:
    """Validate that ``raw_url`` is a public http(s) URL (SSRF protection)."""
    url = str(raw_url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Wiki URL 仅支持公网 http/https 协议：{url or '(empty)'}")
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or host in {"localhost", "0.0.0.0"} or host.endswith((".localhost", ".local", ".internal", ".home.arpa")):
        raise ValueError(f"禁止访问本地或内网 Wiki 地址：{host}")
    ip = _parse_ip_literal(host)
    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            if not ip.ipv4_mapped.is_global:
                raise ValueError(f"禁止访问私有或保留 IP Wiki 地址：{host}")
        if not ip.is_global:
            raise ValueError(f"禁止访问私有或保留 IP Wiki 地址：{host}")
    return url


def is_safe_public_http_url(raw_url: str) -> bool:
    try:
        validate_public_http_url(raw_url)
        return True
    except ValueError:
        return False


def parse_custom_games(raw_json: str) -> list[GameWikiSpec]:
    try:
        items = json.loads(raw_json or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    out: list[GameWikiSpec] = []
    reserved = {g.steam_appid for g in DEFAULT_GAMES if g.steam_appid}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        gid = str(entry.get("id") or entry.get("game_id") or "").strip().lower()
        name = str(entry.get("name") or gid).strip()
        if not gid or not name:
            continue
        base = BY_ID.get(gid)
        extras = entry.get("aliases")
        extras = extras if isinstance(extras, list) else []
        aliases = tuple(dict.fromkeys([gid, name.lower(), *((base.name, base.label, *base.aliases) if base else ()),
                                      *(v.strip().lower() for v in extras if isinstance(v, str) and v.strip())]))
        steam_id = appid(entry.get("steam_appid") or entry.get("appid"))
        if steam_id in reserved:
            steam_id = ""
        if base and base.steam_appid:
            steam_id = base.steam_appid
        srcs: list[WikiSourceSpec] = []
        sources = entry.get("sources")
        for idx, s in enumerate(sources if isinstance(sources, list) else []):
            if not isinstance(s, dict):
                continue
            api_url = str(s.get("api_url") or "").strip()
            if not is_safe_public_http_url(api_url):
                continue
            raw_page_base = str(s.get("page_base") or "").strip()
            if raw_page_base and not is_safe_public_http_url(raw_page_base):
                continue
            page_base = raw_page_base or (api_url.rsplit("/", 1)[0] + "/")
            srcs.append(
                WikiSourceSpec(
                    source_id=str(s.get("source_id") or f"{gid}:custom_{idx}").strip(),
                    label=str(s.get("label") or f"{name} Wiki").strip(),
                    lang=str(s.get("lang") or "zh").strip().lower(),
                    api_url=api_url,
                    page_base=page_base,
                    kind=str(s.get("kind") or "mediawiki").strip().lower(),
                    is_esports=bool(s.get("is_esports", False)),
                    game_id=gid,
                )
            )
        if srcs:
            reserved.add(steam_id)
            out.append(GameWikiSpec(gid, name, aliases, tuple(srcs), steam_id))
    return out
