"""Source-level search metadata, including for an empty list of hits."""

from __future__ import annotations

from typing import Any


class SearchHits(list[dict[str, Any]]):
    """Keep the clients' list API and carry status without manufacturing a hit."""

    def __init__(
        self, hits: list[dict[str, Any]], *, warning: str = "", cached: bool = False, stale: bool = False,
    ) -> None:
        super().__init__(hits)
        self.warning = warning
        self.cached = cached
        self.stale = stale
