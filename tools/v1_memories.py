"""Import v1 atoms and documents using the runtime's memory index format."""

from __future__ import annotations

import sqlite3
import time
from contextlib import nullcontext
from typing import Any

from .v1_common import _claim, _dumps, _ensure_ledger, _loads, _tables, _to_epoch


def index_content(content: str, tokenizer: str) -> str:
    from dynamics_memory.services.text_utils import index_text

    return index_text(content, tokenizer=tokenizer) or content


def _status(row: dict, meta: dict) -> str:
    for source in (row, meta):
        if source.get("hidden") in (True, "1", "true") or source.get("deleted") in (True, "1", "true"):
            return "hidden"
        if source.get("superseded_by") is not None:
            return "superseded"
        status = str(source.get("status") or "active")
        if status != "active":
            return status
    return "active"


def _insert(
    dst: sqlite3.Connection, row: dict, meta: dict, document: bool, key: Any,
    content: str, status: str, tokenizer: str,
) -> None:
    source = meta if document else row
    created = _to_epoch(row.get("created_at"), time.time())
    cursor = dst.execute(
        """INSERT INTO memories(
            umo, persona_id, atom_type, content, entities_json, evidence_ids_json,
            importance, confidence, decay_type, ttl_days, reinforcement_count,
            status, created_at, last_accessed_at, metadata_json
        ) VALUES (?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            str(source.get("session_id") or source.get("umo") or row.get("session_id") or row.get("umo") or "default"),
            str(source.get("persona_id") or row.get("persona_id") or ""),
            "episodic" if document else str(row.get("atom_type") or "factual"),
            content, "[]" if document else _dumps(_loads(row.get("entities"), [])),
            float(source.get("importance") or (0.6 if document else 0.5)),
            0.8 if document else float(row.get("confidence") or 0.7),
            "exponential" if document else str(row.get("decay_type") or "exponential"),
            90.0 if document else float(row.get("ttl_days") or 60.0),
            0 if document else int(row.get("reinforcement_count") or 0),
            status, created,
            _to_epoch(row.get("updated_at"), created) if document else _to_epoch(row.get("last_accessed_at")),
            _dumps({"v1_doc_id" if document else "v1_id": key}),
        ),
    )
    if status == "active":
        # Runtime deletes by integer ID. Older imports stored text IDs in the
        # untyped FTS5 column and were consequently missed by DELETE ... = ?.
        dst.execute("INSERT INTO memories_fts(content, memory_id) VALUES (?, ?)",
                    (index_content(content, tokenizer), cursor.lastrowid))


def migrate_memories(
    src: sqlite3.Connection, store: Any, dry_ledger: set[str], stats: dict, tokenizer: str, batch_size: int,
) -> None:
    tables = _tables(src)
    stats["memory_sources"] = {}
    for table, prefix, counter in (
        ("memory_atoms", "v1_mem_atom", "memories"),
        ("documents", "v1_mem_doc", "documents"),
    ):
        if table not in tables:
            continue
        details = stats["memory_sources"][table] = {
            "source": 0, "imported": 0, "indexed": 0, "skipped_inactive_index": 0,
            "skipped_duplicates": 0, "skipped_invalid": 0,
        }
        document = table == "documents"
        cursor = src.execute(f"SELECT * FROM {table}")
        while batch := cursor.fetchmany(batch_size):
            with store.transaction() if store else nullcontext() as dst:
                if dst is not None:
                    _ensure_ledger(dst)
                for item in batch:
                    row = dict(item)
                    details["source"] += 1
                    key = row.get("doc_id") if document else None
                    if key is None or key == "":
                        key = row.get("id")
                    content = str(row.get("text" if document else "content") or "").strip()
                    if not content or key is None or not str(key).strip():
                        details["skipped_invalid"] += 1
                        continue
                    identity = f"{prefix}:{key}"
                    duplicate = identity in dry_ledger if dst is None else not _claim(dst, identity)
                    if duplicate:
                        details["skipped_duplicates"] += 1
                        stats["skipped_duplicates"] += 1
                        continue
                    meta = _loads(row.get("metadata"), {}) if document else {}
                    status = _status(row, meta)
                    if dst is None:
                        dry_ledger.add(identity)
                    else:
                        _insert(dst, row, meta, document, key, content, status, tokenizer)
                    details["indexed" if status == "active" else "skipped_inactive_index"] += 1
                    details["imported"] += 1
                    stats[counter] += 1
