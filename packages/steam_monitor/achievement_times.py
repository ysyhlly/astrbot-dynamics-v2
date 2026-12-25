"""Preserve the names-only client API while retaining Steam's per-item timestamps."""

from __future__ import annotations

import math
from typing import Any


class UnlockedAchievements(set[str]):
    def __init__(self, achievements: list[dict[str, Any]]) -> None:
        self.unlock_times = {
            str(a["apiname"]): a.get("unlocktime")
            for a in achievements
            if isinstance(a, dict) and a.get("apiname") and int(a.get("achieved") or 0) == 1
        }
        super().__init__(self.unlock_times)


def achievement_time(raw: Any, observed: float) -> tuple[float, str]:
    """Steam uses Unix seconds. Unknown, zero or impossible values need a labelled fallback."""
    if not isinstance(raw, bool):
        try:
            stamp = float(raw)
            if math.isfinite(stamp) and 0 < stamp <= observed:
                return stamp, "steam"
        except (TypeError, ValueError, OverflowError):
            pass
    return observed, "observed"
