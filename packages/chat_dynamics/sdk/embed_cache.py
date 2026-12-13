"""Short-TTL LRU + in-flight singleflight deduplication cache for SDK embeddings."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from typing import Any


class _FlightCancelled(Exception):
    """Internal sentinel raised on shared futures when the leader coroutine is cancelled."""


def normalize_embed_text(text: str) -> str:
    """Collapse surrounding and repeated whitespace for stable embedding cache keys."""
    return " ".join(str(text or "").split())


def _consume_future_exc(fut: asyncio.Future[Any]) -> None:
    if not fut.cancelled():
        with contextlib.suppress(Exception):
            fut.exception()


class EmbedCache:
    """Bounded short-TTL LRU embedding cache with per-key in-flight singleflight deduplication."""

    def __init__(self, *, ttl_seconds: float = 30.0, maxsize: int = 64) -> None:
        self._ttl = max(0.0, float(ttl_seconds))
        self._maxsize = max(1, int(maxsize))
        self._entries: OrderedDict[tuple[str, str], tuple[float, tuple[float, ...]]] = OrderedDict()
        self._inflight: dict[tuple[str, str], tuple[asyncio.AbstractEventLoop, asyncio.Future[tuple[float, ...]]]] = {}
        self._hits = 0
        self._misses = 0
        self._dedup = 0

    def _get_cached(self, key: tuple[str, str], now: float) -> tuple[float, ...] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires_at, vec = entry
        if expires_at <= now:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return vec

    def _put_cached(self, key: tuple[str, str], vec: Sequence[float], now: float) -> tuple[float, ...]:
        frozen = tuple(float(v) for v in vec)
        if self._ttl > 0.0:
            self._entries[key] = (now + self._ttl, frozen)
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)
        return frozen

    async def get_or_fetch(
        self,
        texts: list[str],
        *,
        provider_id: str = "",
        fetch: Callable[[list[str]], Awaitable[list[list[float]]]],
    ) -> list[list[float]]:
        """Resolve embeddings via LRU cache and in-flight singleflight dedup, fetching misses in one batch."""
        if not texts:
            return []
        norm_provider = str(provider_id or "").strip()
        keys = [(norm_provider, normalize_embed_text(t)) for t in texts]
        resolved: dict[tuple[str, str], tuple[float, ...]] = {}

        while True:
            loop = asyncio.get_running_loop()
            now = time.monotonic()
            to_wait: dict[tuple[str, str], asyncio.Future[tuple[float, ...]]] = {}
            to_fetch: list[tuple[tuple[str, str], str, asyncio.Future[tuple[float, ...]]]] = []

            for idx, key in enumerate(keys):
                if key in resolved:
                    continue
                if (cached := self._get_cached(key, now)) is not None:
                    resolved[key] = cached
                    self._hits += 1
                    continue
                existing = self._inflight.get(key)
                if existing is not None:
                    existing_loop, existing_fut = existing
                    if existing_loop is loop and not existing_fut.done():
                        if key not in to_wait:
                            to_wait[key] = existing_fut
                            self._dedup += 1
                        continue
                    self._inflight.pop(key, None)
                fut: asyncio.Future[tuple[float, ...]] = loop.create_future()
                fut.add_done_callback(_consume_future_exc)
                self._inflight[key] = (loop, fut)
                to_fetch.append((key, texts[idx], fut))
                self._misses += 1

            if to_fetch:
                fetch_texts = [raw for _, raw, _ in to_fetch]
                try:
                    vectors = await fetch(fetch_texts)
                    if len(vectors) != len(to_fetch):
                        raise RuntimeError(
                            f"Embedding backend returned {len(vectors)} vector(s) for {len(to_fetch)} text(s)."
                        )
                    done_now = time.monotonic()
                    for (key, _, fut), vec in zip(to_fetch, vectors, strict=True):
                        frozen = self._put_cached(key, vec, done_now)
                        resolved[key] = frozen
                        if not fut.done():
                            fut.set_result(frozen)
                except asyncio.CancelledError:
                    for _, _, fut in to_fetch:
                        if not fut.done():
                            fut.set_exception(_FlightCancelled())
                    raise
                except Exception as exc:
                    for _, _, fut in to_fetch:
                        if not fut.done():
                            fut.set_exception(exc)
                    raise
                finally:
                    for key, _, fut in to_fetch:
                        cur = self._inflight.get(key)
                        if cur is not None and cur[1] is fut:
                            self._inflight.pop(key, None)

            if not to_wait:
                break

            retry_needed = False
            for key, fut in to_wait.items():
                try:
                    resolved[key] = await asyncio.shield(fut)
                except _FlightCancelled:
                    retry_needed = True
            if not retry_needed:
                break

        return [list(resolved[k]) for k in keys]

    def clear(self) -> None:
        self._entries.clear()
        self._inflight.clear()

    def stats(self) -> dict[str, int]:
        return {
            "embed_cache_hits": self._hits,
            "embed_cache_misses": self._misses,
            "embed_cache_dedup": self._dedup,
            "embed_cache_size": len(self._entries),
        }
