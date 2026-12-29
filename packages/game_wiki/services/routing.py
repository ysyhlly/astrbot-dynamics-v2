"""Match SDK game identities and filter source eligibility before preferences."""

from __future__ import annotations

from typing import Any

from chat_dynamics.sdk.games import GameCatalog, key

from ..defaults import ESPORTS_KEYWORDS, GameWikiSpec, WikiSourceSpec


def split_command(catalog: GameCatalog, args: str) -> tuple[str, str]:
    """Normalize only the game prefix so that query case and punctuation survive."""
    words = args.split()
    if not words:
        return "", ""
    max_words = max((name.count(" ") + 1 for name in catalog.by_name), default=1)
    for end in range(min(len(words), max_words), 0, -1):
        candidate = key(" ".join(words[:end]))
        if catalog.match(candidate, candidate):
            return candidate, " ".join(words[end:])
    return words[0], " ".join(words[1:])


def enabled_sources(game: GameWikiSpec, config: dict[str, Any]) -> list[WikiSourceSpec]:
    allow_esports = config.get("enable_esports_liquipedia", True)
    return [s for s in game.sources if not s.is_esports or allow_esports]


def find_source(sources: list[WikiSourceSpec], source_id: str) -> WikiSourceSpec | None:
    sid = source_id.strip().casefold()
    return next((s for s in sources if s.source_id.casefold() == sid), None)


def select_sources(
    game: GameWikiSpec, config: dict[str, Any], *, query: str = "", lang: str = "auto",
    include_esports: bool = False, source_id: str = "",
) -> list[WikiSourceSpec]:
    enabled = enabled_sources(game, config)
    if source_id:
        hit = find_source(enabled, source_id)
        return [hit] if hit else []

    general = [s for s in enabled if not s.is_esports]
    lang_mode = str(lang or "auto").strip().lower()
    if lang_mode in {"zh", "en"}:
        ordered = [s for s in general if s.lang in (lang_mode, "multi")]
    else:
        ordered = [s for s in general if s.lang in ("zh", "multi")]
        if not ordered or config.get("enable_english_fallback", True):
            ordered.extend(s for s in general if s.lang == "en")
        # In append mode user sources take precedence, then built-in fallbacks.
        if game.custom_index is not None:
            ordered.sort(key=lambda source: not source.game_id)

    qlow = str(query or "").lower()
    if include_esports or any(kw in qlow for kw in ESPORTS_KEYWORDS):
        esports = [s for s in enabled if s.is_esports]
        return [*esports, *ordered] if include_esports else [*ordered, *esports]
    if not ordered and lang_mode == "auto":
        return enabled
    return ordered


def no_source(game: GameWikiSpec, source_id: str, lang: str = "auto") -> dict[str, Any]:
    if source_id:
        reason = "已停用" if find_source(list(game.sources), source_id) else "不存在"
        message = f"数据源「{source_id}」{reason}。"
    elif lang in ("zh", "en"):
        message = f"没有可用的{('中文' if lang == 'zh' else '英文')}数据源。"
    else:
        message = "没有已启用的数据源。"
    return {"ok": False, "error": f"游戏「{game.name}」{message}"}
