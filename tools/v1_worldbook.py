"""Validate and normalize the complete v1 worldbook file before committing any entries."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

from .v1_common import _dumps, _to_epoch


def _timestamp(value: Any, field: str, context: str, default: float) -> float:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        epoch = _to_epoch(value, math.nan)
    except (OSError, OverflowError, ValueError):
        epoch = math.nan
    if isinstance(value, bool) or not math.isfinite(epoch):
        raise ValueError(f"{context}: invalid {field}, expected epoch seconds or ISO-8601")
    return epoch


def worldbook_rows(path: Path) -> tuple[list[tuple], list[tuple]]:
    from dynamics_world.models import CharacterCard, WorldBook

    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("worldbook_store.json: expected an object")
    books, cards = [], []
    for bucket, model in (("books", WorldBook), ("cards", CharacterCard)):
        entries = data.get(bucket, {})
        if not isinstance(entries, dict):
            raise ValueError(f"worldbook_store.json: expected an object for {bucket}")
        for index, (key, raw) in enumerate(entries.items(), 1):
            context = f"worldbook_store.json {bucket} #{index}"
            if not isinstance(raw, dict):
                raise ValueError(f"{context}: expected an object")
            identifier = str(raw.get("id") or key).strip() or str(key).strip()
            if not identifier:
                raise ValueError(f"{context}: missing ID")
            updated = _timestamp(raw.get("updated_at"), "updated_at", context, time.time())
            created = _timestamp(raw.get("created_at"), "created_at", context, updated)
            try:
                obj = model.from_dict({**raw, "id": identifier, "created_at": created, "updated_at": updated})
                doc = obj.to_dict()
                # The model treats numeric 0 as missing. Its reader accepts "0".
                doc["created_at"], doc["updated_at"] = created or "0", updated or "0"
                encoded = _dumps(doc)
            except (ValueError, TypeError, OverflowError):
                raise ValueError(f"{context}: invalid {model.__name__} fields") from None
            if isinstance(obj, WorldBook):
                books.append((obj.id, obj.name, int(obj.enabled), encoded, updated))
            else:
                cards.append((obj.id, obj.persona_id, obj.name, encoded, updated))
    return books, cards
