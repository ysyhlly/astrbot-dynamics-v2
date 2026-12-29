"""Persistent cache keys for one game and provider configuration."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from ..defaults import DEFAULT_GAMES, WikiSourceSpec

_BUILTINS = {(game.game_id, source) for game in DEFAULT_GAMES for source in game.sources}


def _endpoint(url: str, *, base: bool = False) -> str:
    parts = urlsplit(url.strip())
    netloc = parts.netloc.lower()
    default_port = ":443" if parts.scheme == "https" else ":80"
    path = parts.path.rstrip("/") if base else parts.path
    return parts._replace(netloc=netloc.removesuffix(default_port), path=path or "/", fragment="").geturl()


@dataclass(frozen=True, slots=True)
class CacheKey:
    value: str
    game_id: str
    source_id: str
    legacy: str = ""
    legacy_base: str = ""
    legacy_title: str = ""

    def owns_legacy_payload(self, payload: object) -> bool:
        if self.legacy_title and isinstance(payload, dict) and payload.get("title", self.legacy_title) != self.legacy_title:
            return False
        if not self.legacy_base:
            return True
        rows = payload if isinstance(payload, list) else [payload]
        return all(
            isinstance(row, dict) and row.get("source_id", self.source_id) == self.source_id
            and (not row.get("url") or str(row["url"]).startswith(self.legacy_base))
            for row in rows
        )


class SourceKeys:
    """The old unscoped format is only readable by the original built-in owner."""

    def __init__(self, game_id: str, source: WikiSourceSpec) -> None:
        self.game_id = game_id
        self.source_id = source.source_id
        self.builtin = (game_id, source) in _BUILTINS
        self.legacy_base = source.page_base.rstrip("/") + "/" if self.builtin and source.kind == "mediawiki" else ""
        identity = (
            game_id, source.source_id, source.kind, _endpoint(source.api_url), _endpoint(source.page_base, base=True),
            source.lang, source.is_esports, source.label,
        )
        self.scope = "wiki3:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def _key(self, suffix: str, legacy: str, *, title: str = "") -> CacheKey:
        return CacheKey(f"{self.scope}:{suffix}", self.game_id, self.source_id, legacy if self.builtin else "",
                        self.legacy_base, title)

    def page(self, title: str, section: str, cap: int) -> CacheKey:
        title, section = title.strip(), section.strip().lower()
        return self._key(
            f"page4:{quote(title)}:sec={quote(section)}:max={cap}",
            f"page:{self.source_id}:{title.lower()}:sec={section}:max={cap}", title=title,
        )

    def search(self, query: str, limit: int) -> CacheKey:
        term = query.strip()
        return self._key(f"search:{quote(term)}:{limit}", f"search:{self.source_id}:{term}:{limit}")

    def codex(self, lang: str, category: str) -> CacheKey:
        suffix = f"spire_codex:{lang}:{category}"
        return self._key(suffix, suffix)
