#!/usr/bin/env python3
"""Standalone offline v1 -> v2 migrator for AstrBot Dynamics v2 (zero runtime coupling).

Migrates ALL active v1 datasets and preserved user configs from the 7 active v1 plugins:
  - Core:    astrbot_plugin_chat_dynamics -> chat_dynamics.db + config
  - Memory:  dynamics_memory (memory_atoms + documents) + dynamics_learning (messages + entries)
             + group_chronicle (events + culture + biographies + chronicles.json + hides) -> dynamics_memory.db + config
  - World:   dynamics_world (active.json generation: narrative.sqlite3 lives/events/diary/intents/
             world_maps/world_weather_cache/world_scene_state/world_cabin_homes/world_keepsakes +
             worldbook_store.json books & cards) + dynamics_horizons (sources/books/candidates/
             reading_logs/staged_interests/discussion_questions) -> dynamics_world.db + config
  - Visual:  visual_media (memes/cache/emoji.db + visual_library.sqlite3 + media_behavior.sqlite3 +
             v2/jobs.sqlite3) -> visual_media.sqlite3 + config

Supports --dry-run, --astrbot-layout, automatic pre-migration backups, UTF-8 BOM,
ISO-8601 timestamps, batched SQLite commits, and strict idempotency.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "packages") not in sys.path:
    sys.path.insert(0, str(ROOT / "packages"))

ALL_DOMAINS = ("core", "memory", "world", "visual", "steam")
BATCH_SIZE = 2000

_DB_TARGETS: dict[str, tuple[str, str, str]] = {
    "core": ("chat_dynamics", "astrbot_plugin_chat_dynamics", "chat_dynamics.db"),
    "memory": ("dynamics_memory", "astrbot_plugin_dynamics_memory", "dynamics_memory.db"),
    "world": ("dynamics_world", "astrbot_plugin_dynamics_world", "dynamics_world.db"),
    "visual": ("visual_media", "astrbot_plugin_visual_media", "visual_media.sqlite3"),
    "steam": ("steam_monitor", "astrbot_plugin_steam_monitor", "steam_monitor.db"),
}


def _target_db_path(v2_root: Path, domain: str, astrbot_layout: bool) -> Path:
    short, full, filename = _DB_TARGETS[domain]
    if astrbot_layout:
        return v2_root / "plugin_data" / full / filename
    return v2_root / short / filename


def _target_config_path(v2_root: Path, domain: str, astrbot_layout: bool) -> Path:
    short, full, _ = _DB_TARGETS[domain]
    name = f"{full}_config.json" if astrbot_layout else f"{short}_config.json"
    return v2_root / "config" / name


def _open_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def _loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        return json.loads(str(raw).lstrip("\ufeff"))
    except Exception:
        return default


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _to_epoch(value: Any, default: float | None = None) -> float:
    fallback = time.time() if default is None else float(default)
    if value is None or value == "":
        return fallback
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return fallback
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return fallback


def _normalize_persona_id(raw: Any, default: str = "default") -> str:
    """Normalize v1 JSON tuple identities like '[\"wb_natsuume_anan\",\"wb_natsuume_anan\"]|virtual'."""
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        return default
    if "|" in text and text.startswith("["):
        text = text.split("|", 1)[0].strip()
    if text.startswith("[") and text.endswith("]"):
        parsed = _loads(text, None)
        if isinstance(parsed, list):
            for item in parsed:
                cleaned = str(item or "").strip()
                if cleaned:
                    return cleaned
    if text.startswith("{") and text.endswith("}"):
        parsed = _loads(text, None)
        if isinstance(parsed, dict):
            for key in ("persona_id", "instance_id", "identity"):
                cleaned = str(parsed.get(key) or "").strip()
                if cleaned:
                    return cleaned
    return text or default


def _find_first(v1_root: Path, candidates: Iterable[str]) -> Path | None:
    for rel in candidates:
        p = v1_root / rel
        if p.exists():
            return p
    return None


def _chunks(rows: list[sqlite3.Row], size: int = BATCH_SIZE) -> Iterator[list[sqlite3.Row]]:
    for i in range(0, len(rows), size):
        yield rows[i : i + size]


def _ensure_ledger(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS _v1_migration_ledger (source_key TEXT PRIMARY KEY, migrated_at REAL NOT NULL)")


def _claim(conn: sqlite3.Connection, key: str) -> bool:
    cur = conn.execute("INSERT OR IGNORE INTO _v1_migration_ledger(source_key, migrated_at) VALUES (?, ?)", (key, time.time()))
    return cur.rowcount > 0


def _flatten_v1_config(raw: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten nested v1 config dicts into flat underscore keys + leaf aliases for ConfigSchemaManager."""
    out: dict[str, Any] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        fk = f"{prefix}_{k}" if prefix else str(k)
        if isinstance(v, dict):
            out.setdefault(fk, v)
            nested = _flatten_v1_config(v, fk)
            for nk, nv in nested.items():
                out.setdefault(nk, nv)
            for sk, sv in v.items():
                if not isinstance(sv, dict):
                    out.setdefault(str(sk), sv)
        else:
            out[fk] = v
            if prefix:
                out.setdefault(str(k), v)
    return out


def _normalize_visual_image_provider(value: Any, default: str = "google") -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return default
    aliases = {
        "aliyun": "dashscope",
        "alibaba": "dashscope",
        "alibaba_cloud": "dashscope",
        "bailian": "dashscope",
        "dashscope": "dashscope",
        "qwen": "dashscope",
        "wanx": "dashscope",
        "xai": "xai",
        "x.ai": "xai",
        "grok": "xai",
        "google": "google",
        "gemini": "google",
        "imagen": "google",
        "openai": "openai",
        "mock": "mock",
    }
    return aliases.get(raw, raw)


def _merge_non_clobbering_config(mgr: Any, existing_raw: dict[str, Any], v1_raw: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Fill v2 config keys from v1 ONLY where existing v2 still equals its default (never clobbering edits or secrets)."""
    defaults = mgr.defaults()
    existing = mgr.normalize(existing_raw)
    v1_norm = mgr.normalize(v1_raw)
    merged = dict(existing)
    filled = 0
    for key, default_val in defaults.items():
        if key in mgr.secret_keys and str(existing.get(key) or ""):
            continue
        if existing.get(key) != default_val:
            continue
        if v1_norm.get(key) != default_val:
            merged[key] = v1_norm[key]
            filled += 1
    return merged, filled


def _supplement_all_configs(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    """Migrate all 587 schema-driven v1->v2 config keys across the 4 plugins without clobbering live edits/secrets."""
    from chat_dynamics.sdk import ConfigSchemaManager
    from chat_dynamics.store.session_store import CoreSessionStore
    from dynamics_memory.store.memory_store import UnifiedMemoryStore
    from dynamics_world.store.world_store import WorldSQLiteStore

    specs: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
        ("core", "chat_dynamics", (("config/astrbot_plugin_chat_dynamics_config.json", ""), ("chat_dynamics/config.json", ""))),
        (
            "memory",
            "dynamics_memory",
            (
                ("config/astrbot_plugin_dynamics_memory_config.json", ""),
                ("config/astrbot_plugin_dynamics_learning_config.json", "learning"),
                ("config/astrbot_plugin_group_chronicle_config.json", "chronicle"),
            ),
        ),
        (
            "world",
            "dynamics_world",
            (
                ("config/astrbot_plugin_dynamics_world_config.json", ""),
                ("config/astrbot_plugin_dynamics_horizons_config.json", ""),
            ),
        ),
        ("visual", "visual_media", (("config/astrbot_plugin_visual_media_config.json", ""), ("visual_media/config.json", ""))),
        (
            "steam",
            "steam_monitor",
            (
                ("config/astrbot_plugin_dynamics_games_config.json", ""),
                ("astrbot_plugin_dynamics_games_config.json", ""),
                ("config/astrbot_plugin_steam_monitor_config.json", ""),
                ("steam_monitor/config.json", ""),
            ),
        ),
    )

    stats: dict[str, Any] = {}
    for domain, pkg_name, v1_sources in specs:
        schema_path = ROOT / "packages" / pkg_name / "config_schema.json"
        if not schema_path.exists():
            continue
        mgr = ConfigSchemaManager.from_file(schema_path)
        v1_flat: dict[str, Any] = {}
        found_any = False
        for rel, pfx in v1_sources:
            p = v1_root / rel
            if not p.exists():
                continue
            found_any = True
            raw = _loads(p.read_text(encoding="utf-8-sig"), {})
            if isinstance(raw, dict):
                if domain == "steam" and isinstance(raw.get("steam_monitor"), dict):
                    raw = raw["steam_monitor"]
                v1_flat.update(_flatten_v1_config(raw, pfx))
                if pfx:
                    for k, v in _flatten_v1_config(raw, "").items():
                        if k.startswith(f"{pfx}_"):
                            v1_flat[k] = v
                if domain == "core":
                    if "reply_probability_threshold" in raw and "presence_knob" not in v1_flat:
                        thr = float(raw["reply_probability_threshold"])
                        v1_flat["presence_knob"] = "quiet" if thr >= 75 else ("lively" if thr <= 45 else "sensible")
                    if not v1_flat.get("decision_provider") and raw.get("decision_llm_provider") and raw.get("participation_backend") == "llm":
                        v1_flat["decision_provider"] = raw["decision_llm_provider"]
                elif domain == "visual":
                    memes = raw.get("memes") if isinstance(raw.get("memes"), dict) else {}
                    gen = raw.get("generation") if isinstance(raw.get("generation"), dict) else {}
                    gen_ps = gen.get("provider_settings") if isinstance(gen.get("provider_settings"), dict) else {}
                    if "steal_meme" in memes:
                        v1_flat["auto_collect_stickers"] = bool(memes["steal_meme"])
                    raw_prov = gen_ps.get("provider") or gen.get("provider") or v1_flat.get("image_provider")
                    if raw_prov:
                        v1_flat["image_provider"] = _normalize_visual_image_provider(raw_prov)
                    if gen_ps.get("api_base"):
                        v1_flat["image_api_base"] = str(gen_ps["api_base"])
                    if gen_ps.get("api_key"):
                        v1_flat["image_api_key"] = str(gen_ps["api_key"])
                    if gen_ps.get("model"):
                        v1_flat["image_model"] = str(gen_ps["model"])
                elif domain == "world":
                    if "max_entries" in raw:
                        v1_flat["worldbook_max_entries"] = int(raw["max_entries"])
                    if "max_inject_chars" in raw:
                        v1_flat["worldbook_max_chars"] = int(raw["max_inject_chars"])
                    if "review_mode" in raw:
                        v1_flat["horizons_review_mode"] = str(raw["review_mode"])
                    if "daily_digest_quota" in raw:
                        v1_flat["horizons_daily_read_limit"] = int(raw["daily_digest_quota"])

        if not found_any:
            stats[domain] = {"matched_keys": 0, "filled_non_default": 0, "total_schema_keys": mgr.total_keys}
            continue

        cfg_file = _target_config_path(v2_root, domain, astrbot_layout)
        existing: dict[str, Any] = _loads(cfg_file.read_text(encoding="utf-8-sig"), {}) if cfg_file.exists() else {}

        # Read existing runtime override store too so newer v2 UI edits are never clobbered
        db_path = _target_db_path(v2_root, domain, astrbot_layout)
        vis_cfg_path = db_path.parent / "visual_config.json"
        steam_cfg_path = db_path.parent / "steam_config.json"
        if domain == "core" and db_path.exists():
            st = CoreSessionStore(db_path)
            st.init()
            try:
                existing = {**existing, **(st.load_config_override() or {}), **(st.get_kv("full_config", {}) or {})}
            finally:
                st.close()
        elif domain == "memory" and db_path.exists():
            st = UnifiedMemoryStore(db_path)
            st.init()
            try:
                saved = st.get_setting("plugin_config", {})
                if isinstance(saved, dict):
                    existing = {**existing, **saved}
            finally:
                st.close()
        elif domain == "world" and db_path.exists():
            st = WorldSQLiteStore(db_path)
            try:
                existing = {**existing, **(st.get_config_overrides() or {})}
            finally:
                st.close()
        elif domain == "visual" and vis_cfg_path.exists():
            existing = {**existing, **_loads(vis_cfg_path.read_text(encoding="utf-8-sig"), {})}
        elif domain == "steam" and steam_cfg_path.exists():
            existing = {**existing, **_loads(steam_cfg_path.read_text(encoding="utf-8-sig"), {})}

        merged, filled = _merge_non_clobbering_config(mgr, existing, v1_flat)
        matched = sum(1 for k in mgr.defaults() if k in v1_flat)
        stats[domain] = {"matched_keys": matched, "filled_non_default": filled, "total_schema_keys": mgr.total_keys}

        if not dry_run:
            _write_json(cfg_file, merged, dry_run=False)
            if domain == "core":
                st = CoreSessionStore(db_path)
                st.init()
                try:
                    st.save_config_override(merged)
                    st.set_kv("full_config", merged)
                finally:
                    st.close()
            elif domain == "memory":
                st = UnifiedMemoryStore(db_path)
                st.init()
                try:
                    st.set_setting("plugin_config", merged)
                finally:
                    st.close()
            elif domain == "world":
                st = WorldSQLiteStore(db_path)
                try:
                    st.save_config_overrides(merged)
                finally:
                    st.close()
            elif domain == "visual":
                _write_json(vis_cfg_path, merged, dry_run=False)
            elif domain == "steam":
                _write_json(steam_cfg_path, merged, dry_run=False)
    return stats


def _backup_existing(v2_root: Path, backup_dir: Path | None) -> Path | None:
    if not v2_root.exists():
        return None
    targets = [p for p in v2_root.rglob("*") if p.is_file() and p.suffix in {".db", ".sqlite3", ".json"} and "backups" not in p.parts]
    if not targets:
        return None
    dest = backup_dir or (v2_root / "backups" / f"pre_migrate_{int(time.time())}")
    dest.mkdir(parents=True, exist_ok=True)
    for src in targets:
        dst = dest / src.relative_to(v2_root)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    return dest


def _write_json(path: Path, payload: dict[str, Any], dry_run: bool) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _migrate_core(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    from chat_dynamics.store.session_store import CoreSessionStore

    stats: dict[str, Any] = {"config_migrated": False, "config_keys": 0, "skipped_legacy_keys": 0}
    cfg_path = _find_first(
        v1_root,
        (
            "config/astrbot_plugin_chat_dynamics_config.json",
            "astrbot_plugin_chat_dynamics_config.json",
            "astrbot_plugin_chat_dynamics/config.json",
            "chat_dynamics/config.json",
        ),
    )
    if not cfg_path:
        return stats

    raw = _loads(cfg_path.read_text(encoding="utf-8-sig"), {})
    direct_keys = (
        "enable", "takeover_all", "takeover_groups", "exclude_groups",
        "private_chat_enabled", "shadow_mode", "bot_names",
        "participation_backend", "decision_provider", "routing_backend",
        "rerank_provider", "reply_provider", "debounce_seconds", "max_concurrent_agents",
    )
    migrated: dict[str, Any] = {k: raw[k] for k in direct_keys if k in raw}
    if not migrated.get("decision_provider") and raw.get("decision_llm_provider") and migrated.get("participation_backend") == "llm":
        migrated["decision_provider"] = raw["decision_llm_provider"]
    if "reply_probability_threshold" in raw and "presence_knob" not in migrated:
        thr = float(raw["reply_probability_threshold"])
        migrated["presence_knob"] = "quiet" if thr >= 75 else ("lively" if thr <= 45 else "sensible")
    stats["config_migrated"] = True
    stats["config_keys"] = len(migrated)
    stats["skipped_legacy_keys"] = max(0, len(raw) - len(migrated))

    if not dry_run:
        _write_json(_target_config_path(v2_root, "core", astrbot_layout), migrated, dry_run=False)
        store = CoreSessionStore(_target_db_path(v2_root, "core", astrbot_layout))
        store.init()
        try:
            store.save_config_override(migrated)
        finally:
            store.close()
    return stats


def _migrate_memory(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    from dynamics_memory.store.memory_store import UnifiedMemoryStore

    stats = {
        "memories": 0, "documents": 0, "evidence": 0, "traits": 0,
        "chronicle_events": 0, "chronicle_culture": 0, "chronicle_volumes": 0,
        "chronicle_biographies": 0, "privacy_hides": 0,
        "skipped_duplicates": 0, "config_migrated": False,
    }
    mem_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_dynamics_memory/livingmemory.db", "plugin_data/astrbot_plugin_dynamics_memory/memory.db", "dynamics_memory/livingmemory.db", "dynamics_memory/memory.db", "livingmemory.db"))
    learn_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_dynamics_learning/learning.sqlite3", "dynamics_learning/learning.sqlite3", "learning.sqlite3"))
    chron_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_group_chronicle/history.sqlite3", "group_chronicle/history.sqlite3", "history.sqlite3"))
    chron_json = _find_first(v1_root, ("plugin_data/astrbot_plugin_group_chronicle/chronicles/chronicles.json", "group_chronicle/chronicles/chronicles.json", "chronicles.json"))

    store: UnifiedMemoryStore | None = None
    if not dry_run:
        store = UnifiedMemoryStore(_target_db_path(v2_root, "memory", astrbot_layout))
        store.init()

    try:
        if mem_db:
            with _open_ro(mem_db) as src:
                tbls = _tables(src)
                if "memory_atoms" in tbls:
                    rows = src.execute("SELECT * FROM memory_atoms").fetchall()
                    if dry_run:
                        stats["memories"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                _ensure_ledger(dst)
                                for row in batch:
                                    d = dict(row)
                                    if not _claim(dst, f"v1_mem_atom:{d.get('id')}"):
                                        stats["skipped_duplicates"] += 1
                                        continue
                                    content = str(d.get("content") or "").strip()
                                    if not content:
                                        continue
                                    now = time.time()
                                    cur = dst.execute(
                                        """
                                        INSERT INTO memories(
                                            umo, persona_id, atom_type, content, entities_json, evidence_ids_json,
                                            importance, confidence, decay_type, ttl_days, reinforcement_count,
                                            status, created_at, last_accessed_at, metadata_json
                                        ) VALUES (?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("session_id") or d.get("umo") or "default"),
                                            str(d.get("persona_id") or ""),
                                            str(d.get("atom_type") or "factual"),
                                            content,
                                            _dumps(_loads(d.get("entities"), [])),
                                            float(d.get("importance") or 0.5),
                                            float(d.get("confidence") or 0.7),
                                            str(d.get("decay_type") or "exponential"),
                                            float(d.get("ttl_days") or 60.0),
                                            int(d.get("reinforcement_count") or 0),
                                            str(d.get("status") or "active"),
                                            _to_epoch(d.get("created_at"), now),
                                            _to_epoch(d.get("last_accessed_at"), now),
                                            _dumps({"v1_id": d.get("id")}),
                                        ),
                                    )
                                    dst.execute("INSERT INTO memories_fts(content, memory_id) VALUES (?, ?)", (content, str(cur.lastrowid)))
                                    stats["memories"] += 1
                if "documents" in tbls:
                    rows = src.execute("SELECT * FROM documents").fetchall()
                    if dry_run:
                        stats["documents"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                _ensure_ledger(dst)
                                for row in batch:
                                    d = dict(row)
                                    doc_key = d.get("doc_id") or d.get("id")
                                    if not _claim(dst, f"v1_mem_doc:{doc_key}"):
                                        stats["skipped_duplicates"] += 1
                                        continue
                                    content = str(d.get("text") or "").strip()
                                    if not content:
                                        continue
                                    meta = _loads(d.get("metadata"), {})
                                    now = time.time()
                                    ts = _to_epoch(d.get("created_at"), now)
                                    cur = dst.execute(
                                        """
                                        INSERT INTO memories(
                                            umo, persona_id, atom_type, content, entities_json, evidence_ids_json,
                                            importance, confidence, decay_type, ttl_days, reinforcement_count,
                                            status, created_at, last_accessed_at, metadata_json
                                        ) VALUES (?, ?, 'episodic', ?, '[]', '[]', ?, 0.8, 'exponential', 90.0, 0, 'active', ?, ?, ?)
                                        """,
                                        (
                                            str(meta.get("session_id") or meta.get("umo") or "default"),
                                            str(meta.get("persona_id") or ""),
                                            content,
                                            float(meta.get("importance") or 0.6),
                                            ts,
                                            _to_epoch(d.get("updated_at"), ts),
                                            _dumps({"v1_doc_id": doc_key}),
                                        ),
                                    )
                                    dst.execute("INSERT INTO memories_fts(content, memory_id) VALUES (?, ?)", (content, str(cur.lastrowid)))
                                    stats["documents"] += 1

        if learn_db:
            with _open_ro(learn_db) as src:
                tbls = _tables(src)
                if "messages" in tbls:
                    rows = src.execute("SELECT * FROM messages").fetchall()
                    if dry_run:
                        stats["evidence"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                _ensure_ledger(dst)
                                for row in batch:
                                    d = dict(row)
                                    if not _claim(dst, f"v1_learn_msg:{d.get('id')}"):
                                        stats["skipped_duplicates"] += 1
                                        continue
                                    text = str(d.get("text") or "").strip()
                                    if not text:
                                        continue
                                    gid = str(d.get("group_id") or "")
                                    cur = dst.execute(
                                        """
                                        INSERT INTO evidence(umo, group_id, sender_id, sender_name, role, text, timestamp, extracted)
                                        VALUES (?, ?, ?, ?, 'user', ?, ?, 1)
                                        """,
                                        (gid or "default", gid, str(d.get("user_id") or "unknown"), str(d.get("name") or ""), text, _to_epoch(d.get("ts"))),
                                    )
                                    dst.execute("INSERT INTO evidence_fts(content, evidence_id) VALUES (?, ?)", (text, str(cur.lastrowid)))
                                    stats["evidence"] += 1
                if "entries" in tbls:
                    rows = src.execute("SELECT * FROM entries").fetchall()
                    if dry_run:
                        stats["traits"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                _ensure_ledger(dst)
                                for row in batch:
                                    d = dict(row)
                                    if not _claim(dst, f"v1_learn_entry:{d.get('id')}"):
                                        stats["skipped_duplicates"] += 1
                                        continue
                                    body = _loads(d.get("body"), {})
                                    t_status = "archived" if body.get("active") is False else "active"
                                    dst.execute(
                                        """
                                        INSERT OR IGNORE INTO learning_traits(
                                            umo, persona_id, member_id, category, trait_key, value_json, revision, status, updated_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                                        """,
                                        (
                                            str(body.get("scope") or body.get("umo") or "default"),
                                            str(body.get("persona") or ""),
                                            str(body.get("member") or body.get("member_id") or body.get("user_id") or ""),
                                            str(body.get("category") or body.get("kind") or "expression"),
                                            str(body.get("key") or d.get("id")),
                                            _dumps(body),
                                            t_status,
                                            time.time(),
                                        ),
                                    )
                                    stats["traits"] += 1

        if chron_db:
            with _open_ro(chron_db) as src:
                tbls = _tables(src)
                if "events" in tbls:
                    rows = src.execute("SELECT * FROM events").fetchall()
                    if dry_run:
                        stats["chronicle_events"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                _ensure_ledger(dst)
                                for row in batch:
                                    d = dict(row)
                                    if not _claim(dst, f"v1_chron_ev:{d.get('id')}"):
                                        stats["skipped_duplicates"] += 1
                                        continue
                                    pl = _loads(d.get("payload"), {})
                                    ts = _to_epoch(d.get("event_at") or d.get("updated"))
                                    raw_status = str(d.get("status") or "admitted").lower()
                                    ev_status = {"approved": "admitted", "merged": "archived", "pending": "pending"}.get(raw_status, raw_status)
                                    dst.execute(
                                        """
                                        INSERT INTO chronicle_events(
                                            umo, kind, title, detail, importance, participants_json, status, event_at, created_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("umo") or "default"),
                                            str(pl.get("kind") or "moment"),
                                            str(pl.get("title") or pl.get("summary") or f"Event {d.get('id')}"),
                                            str(pl.get("detail") or pl.get("text") or ""),
                                            int(pl.get("importance") or 1),
                                            _dumps(pl.get("participants") or []),
                                            ev_status,
                                            ts,
                                            ts,
                                        ),
                                    )
                                    stats["chronicle_events"] += 1
                if "culture_entries" in tbls:
                    rows = src.execute("SELECT * FROM culture_entries").fetchall()
                    if dry_run:
                        stats["chronicle_culture"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                _ensure_ledger(dst)
                                for row in batch:
                                    d = dict(row)
                                    if not _claim(dst, f"v1_chron_cul:{d.get('id')}"):
                                        stats["skipped_duplicates"] += 1
                                        continue
                                    pl = _loads(d.get("payload"), {})
                                    dst.execute(
                                        """
                                        INSERT OR IGNORE INTO chronicle_culture(
                                            umo, name, kind, meaning, usage, status, updated_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("umo") or "default"),
                                            str(d.get("name") or f"meme-{d.get('id')}"),
                                            str(pl.get("kind") or "meme"),
                                            str(pl.get("meaning") or ""),
                                            str(pl.get("usage") or ""),
                                            str(d.get("status") or "admitted"),
                                            _to_epoch(d.get("updated")),
                                        ),
                                    )
                                    stats["chronicle_culture"] += 1
                if "reports" in tbls:
                    rows = src.execute("SELECT * FROM reports").fetchall()
                    if dry_run:
                        for row in rows:
                            entry = _loads(dict(row).get("entry"), {})
                            if isinstance(entry, dict) and isinstance(entry.get("biographies"), list):
                                stats["chronicle_biographies"] += len(entry["biographies"])
                            else:
                                stats["chronicle_volumes"] += 1
                    else:
                        assert store is not None
                        idx = 0
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                _ensure_ledger(dst)
                                for row in batch:
                                    idx += 1
                                    d = dict(row)
                                    if not _claim(dst, f"v1_chron_rep:{d.get('id')}"):
                                        stats["skipped_duplicates"] += 1
                                        continue
                                    entry = _loads(d.get("entry"), {})
                                    ts = _to_epoch(d.get("created"))
                                    umo = str(d.get("umo") or "default")
                                    if isinstance(entry, dict) and isinstance(entry.get("biographies"), list):
                                        for bio in entry["biographies"]:
                                            if not isinstance(bio, dict):
                                                continue
                                            mid = str(bio.get("sender_id") or bio.get("member_id") or "").strip()
                                            text = str(bio.get("text") or bio.get("content") or "").strip()
                                            if not mid or not text:
                                                continue
                                            dst.execute(
                                                """
                                                INSERT OR REPLACE INTO chronicle_biographies(
                                                    umo, member_id, member_name, tier, points, event_count,
                                                    span_days, style, content, privacy_revision, updated_at
                                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                                                """,
                                                (
                                                    umo,
                                                    mid,
                                                    str(bio.get("sender_name") or bio.get("member_name") or mid),
                                                    str(bio.get("tier") or "小传"),
                                                    int(bio.get("points") or 10),
                                                    int(bio.get("event_count") or 1),
                                                    float(bio.get("span_days") or 0.0),
                                                    str(bio.get("style") or "official"),
                                                    text,
                                                    ts,
                                                ),
                                            )
                                            stats["chronicle_biographies"] += 1
                                    else:
                                        dst.execute(
                                            """
                                            INSERT INTO chronicle_volumes(
                                                umo, volume_no, title, period_start, period_end, style, content, created_at
                                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                            """,
                                            (
                                                umo,
                                                int(entry.get("volume_no") or idx) if isinstance(entry, dict) else idx,
                                                str(entry.get("title") or d.get("cache_key") or f"Volume {idx}") if isinstance(entry, dict) else f"Volume {idx}",
                                                _to_epoch(entry.get("period_start"), ts) if isinstance(entry, dict) else ts,
                                                _to_epoch(entry.get("period_end"), ts) if isinstance(entry, dict) else ts,
                                                str(entry.get("style") or "official") if isinstance(entry, dict) else "official",
                                                str(entry.get("content") or d.get("entry") or "") if isinstance(entry, dict) else str(d.get("entry") or ""),
                                                ts,
                                            ),
                                        )
                                        stats["chronicle_volumes"] += 1
                if "hides" in tbls:
                    rows = src.execute("SELECT * FROM hides").fetchall()
                    if dry_run:
                        stats["privacy_hides"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    target_type = "event" if d.get("event_id") else "member"
                                    target_id = str(d.get("event_id") or d.get("uid") or "")
                                    if not target_id:
                                        continue
                                    cur = dst.execute(
                                        "INSERT OR IGNORE INTO privacy_hides(umo, target_type, target_id, created_at) VALUES (?, ?, ?, ?)",
                                        (str(d.get("umo") or "default"), target_type, target_id, time.time()),
                                    )
                                    stats["privacy_hides" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        if chron_json:
            ch_data = _loads(chron_json.read_text(encoding="utf-8-sig"), {})
            if isinstance(ch_data, dict):
                if dry_run:
                    stats["chronicle_volumes"] += len(ch_data)
                else:
                    assert store is not None
                    with store.transaction() as dst:
                        _ensure_ledger(dst)
                        for idx, (ckey, item) in enumerate(sorted(ch_data.items()), start=1):
                            if not isinstance(item, dict) or not _claim(dst, f"v1_chron_json:{ckey}"):
                                stats["skipped_duplicates"] += 1
                                continue
                            content = str(item.get("chronicle_text") or item.get("content") or "").strip()
                            if not content:
                                continue
                            ts = _to_epoch(item.get("created_at"))
                            end_ts = _to_epoch(item.get("newest_msg_ts"), ts)
                            yr, wk = item.get("iso_year"), item.get("iso_week")
                            title = f"{yr}-W{int(wk):02d} 周志" if yr and wk else str(ckey)
                            dst.execute(
                                """
                                INSERT INTO chronicle_volumes(
                                    umo, volume_no, title, period_start, period_end, style, content, created_at
                                ) VALUES (?, ?, ?, ?, ?, 'official', ?, ?)
                                """,
                                (str(item.get("umo") or "default"), idx, title, min(ts, end_ts), max(ts, end_ts), content, ts),
                            )
                            stats["chronicle_volumes"] += 1

        chron_cfg = _find_first(v1_root, ("config/astrbot_plugin_group_chronicle_config.json", "group_chronicle/config.json"))
        mem_cfg = _find_first(v1_root, ("config/astrbot_plugin_dynamics_memory_config.json", "dynamics_memory/config.json"))
        merged_cfg: dict[str, Any] = {}
        if chron_cfg:
            c = _loads(chron_cfg.read_text(encoding="utf-8-sig"), {})
            if "chronicle_style" in c:
                merged_cfg["chronicle_style"] = c["chronicle_style"]
        if mem_cfg:
            m = _loads(mem_cfg.read_text(encoding="utf-8-sig"), {})
            recall = m.get("recall_engine") if isinstance(m.get("recall_engine"), dict) else {}
            if "top_k" in recall:
                merged_cfg["recall_top_k"] = int(recall["top_k"])
            ps = m.get("provider_settings") if isinstance(m.get("provider_settings"), dict) else {}
            if ps.get("embedding_provider_id"):
                merged_cfg["embedding_provider_id"] = str(ps["embedding_provider_id"])
        if merged_cfg:
            stats["config_migrated"] = True
            _write_json(_target_config_path(v2_root, "memory", astrbot_layout), merged_cfg, dry_run=dry_run)
    finally:
        if store is not None:
            store.close()
    return stats


def _resolve_v1_world_gen_dir(v1_root: Path) -> Path | None:
    for base in ("plugin_data/astrbot_plugin_dynamics_world", "dynamics_world"):
        active_file = v1_root / base / "active.json"
        if active_file.exists():
            meta = _loads(active_file.read_text(encoding="utf-8-sig"), {})
            gen = str(meta.get("generation") or "").strip()
            if gen and (v1_root / base / gen).is_dir():
                return v1_root / base / gen
    return None


def _resolve_v1_world_db(v1_root: Path) -> Path | None:
    gen_dir = _resolve_v1_world_gen_dir(v1_root)
    if gen_dir is not None and (gen_dir / "narrative.sqlite3").exists():
        return gen_dir / "narrative.sqlite3"
    return _find_first(v1_root, ("plugin_data/astrbot_plugin_dynamics_world/narrative.sqlite3", "dynamics_world/narrative.sqlite3", "narrative.sqlite3"))


def _resolve_v1_worldbook_json(v1_root: Path) -> Path | None:
    gen_dir = _resolve_v1_world_gen_dir(v1_root)
    if gen_dir is not None and (gen_dir / "worldbook_store.json").exists():
        return gen_dir / "worldbook_store.json"
    return _find_first(v1_root, ("plugin_data/astrbot_plugin_dynamics_world/worldbook_store.json", "dynamics_world/worldbook_store.json", "worldbook_store.json"))


def _extract_world_works_and_notes(scene_state: dict[str, Any], persona_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve v1 `world_scene_state.state` projects + carrier notes/documents into rich v2 records."""
    items_map = scene_state.get("items") if isinstance(scene_state.get("items"), dict) else {}
    note_lookup: dict[tuple[str, str], dict[str, Any]] = {}
    note_by_id: dict[str, dict[str, Any]] = {}
    all_notes: list[dict[str, Any]] = []

    for item_id, item in items_map.items():
        if not isinstance(item, dict):
            continue
        carrier_name = str(item.get("name") or item.get("kind") or item_id)
        for bucket in ("notes", "documents"):
            for entry in item.get(bucket) or ():
                if not isinstance(entry, dict):
                    continue
                nid = str(entry.get("id") or entry.get("record_id") or "")
                text = str(entry.get("text") or entry.get("content") or "").strip()
                if not nid and not text:
                    continue
                rec = {
                    "id": nid or hashlib.sha256(f"{item_id}:{text}".encode()).hexdigest()[:16],
                    "carrier_id": str(item_id),
                    "carrier": carrier_name,
                    "title": str(entry.get("title") or "未命名记录"),
                    "text": text,
                    "created_at": _to_epoch(entry.get("created_at")),
                    "linked_project_id": "",
                }
                note_lookup[(str(item_id), rec["id"])] = rec
                note_by_id[rec["id"]] = rec
                all_notes.append(rec)

    def _resolve_ref(ref: Any) -> dict[str, Any] | None:
        if not isinstance(ref, dict):
            return None
        iid = str(ref.get("item_id") or "")
        rid = str(ref.get("record_id") or ref.get("note_id") or "")
        return note_lookup.get((iid, rid)) or note_by_id.get(rid)

    projects_raw = scene_state.get("projects")
    proj_entries: list[tuple[str, dict[str, Any]]] = []
    if isinstance(projects_raw, dict):
        proj_entries = [(str(k), v) for k, v in projects_raw.items() if isinstance(v, dict)]
    elif isinstance(projects_raw, list):
        proj_entries = [(str(v.get("id") or f"proj_{i}"), v) for i, v in enumerate(projects_raw) if isinstance(v, dict)]

    resolved_projects: list[dict[str, Any]] = []
    for pid_key, p in proj_entries:
        proj_id = str(p.get("id") or pid_key)
        title = str(p.get("title") or proj_id)
        chapters: list[dict[str, Any]] = []
        used_note_ids: set[str] = set()
        carrier_name = ""

        # 1. Outline / concept
        outline_text = ""
        outline_ref = p.get("outline")
        if isinstance(outline_ref, str):
            outline_text = outline_ref.strip()
        elif (onote := _resolve_ref(outline_ref)) is not None:
            outline_text = onote["text"]
            onote["linked_project_id"] = proj_id
            used_note_ids.add(onote["id"])
            carrier_name = carrier_name or onote["carrier"]
            chapters.append({
                "index": 0, "section": 0, "title": "构思与大纲", "stage": "concept",
                "carrier_name": onote["carrier"], "note_id": onote["id"],
                "text": outline_text, "created_at": onote["created_at"],
            })

        # 2. Structured parts (draft + revision)
        parts_out: list[dict[str, Any]] = []
        for part in p.get("parts") or ():
            if not isinstance(part, dict):
                continue
            sec = int(part.get("number") or part.get("section") or (len(parts_out) + 1))
            dnote = _resolve_ref(part.get("draft"))
            rnote = _resolve_ref(part.get("revision"))
            draft_text = dnote["text"] if dnote else ""
            rev_text = rnote["text"] if rnote else ""
            part_carrier = (rnote["carrier"] if rnote else "") or (dnote["carrier"] if dnote else "") or carrier_name
            carrier_name = carrier_name or part_carrier
            if dnote:
                dnote["linked_project_id"] = proj_id
                used_note_ids.add(dnote["id"])
                chapters.append({
                    "index": len(chapters), "section": sec, "title": f"第 {sec} 段（初稿）", "stage": "draft",
                    "carrier_name": dnote["carrier"], "note_id": dnote["id"],
                    "text": draft_text, "created_at": dnote["created_at"],
                })
            if rnote:
                rnote["linked_project_id"] = proj_id
                used_note_ids.add(rnote["id"])
                chapters.append({
                    "index": len(chapters), "section": sec, "title": f"第 {sec} 段（修订稿）", "stage": "revision",
                    "carrier_name": rnote["carrier"], "note_id": rnote["id"],
                    "text": rev_text, "created_at": rnote["created_at"],
                })
            parts_out.append({
                "section": sec,
                "title": str(part.get("title") or f"第 {sec} 段"),
                "draft": draft_text,
                "revision": rev_text,
                "text": rev_text or draft_text,
                "draft_note_id": dnote["id"] if dnote else "",
                "revision_note_id": rnote["id"] if rnote else "",
                "carrier_name": part_carrier,
                "created_at": dnote["created_at"] if dnote else _to_epoch(p.get("created_at")),
                "revised_at": rnote["created_at"] if rnote else 0.0,
            })

        # 3. Any extra records linked to this project not already covered
        for rec_ref in p.get("records") or ():
            rnote = _resolve_ref(rec_ref)
            if rnote and rnote["id"] not in used_note_ids:
                rnote["linked_project_id"] = proj_id
                used_note_ids.add(rnote["id"])
                carrier_name = carrier_name or rnote["carrier"]
                chapters.append({
                    "index": len(chapters), "section": int(rec_ref.get("section") or 0),
                    "title": rnote["title"], "stage": "note",
                    "carrier_name": rnote["carrier"], "note_id": rnote["id"],
                    "text": rnote["text"], "created_at": rnote["created_at"],
                })

        if not carrier_name and p.get("last_item_id") in items_map:
            carrier_name = str(items_map[p["last_item_id"]].get("name") or "")
        total_chars = sum(len(ch["text"]) for ch in chapters)
        created_ts = _to_epoch(p.get("created_at"))
        updated_ts = _to_epoch(p.get("updated_at") or p.get("finished_at"), created_ts)
        resolved_projects.append({
            "project_id": proj_id,
            "persona_id": persona_id,
            "kind": "story",
            "title": title,
            "outline": outline_text,
            "status": str(p.get("status") or "active"),
            "stage": str(p.get("stage") or "draft"),
            "target_parts": int(p.get("target_parts") or max(1, len(parts_out))),
            "carrier_name": carrier_name or "随身素描本",
            "total_chars": total_chars,
            "parts": parts_out,
            "chapters": chapters,
            "revision": int(p.get("revision") or 1),
            "created_at": created_ts,
            "updated_at": updated_ts,
        })

    return resolved_projects, all_notes


def _collect_world_schedule_bundle(src: sqlite3.Connection, tbls: set[str]) -> dict[str, dict[str, Any]]:
    """Collect plan_date, daily_plan, agenda, subjective_state, body, growth, timeline_keyframes per persona."""
    bundles: dict[str, dict[str, Any]] = {}

    def _slot(pid: str) -> dict[str, Any]:
        return bundles.setdefault(pid, {})

    if "lives" in tbls:
        for row in src.execute("SELECT identity, state FROM lives").fetchall():
            pid = _normalize_persona_id(row["identity"])
            st = _loads(row["state"], {})
            if isinstance(st, dict):
                b = _slot(pid)
                if st.get("plan_date"):
                    b["plan_date"] = str(st["plan_date"])
                if isinstance(st.get("plan"), list):
                    b["daily_plan"] = st["plan"]
                if st.get("subjective_state"):
                    b["subjective_state"] = str(st["subjective_state"])

    if "world_life_documents" in tbls:
        for row in src.execute("SELECT identity, state FROM world_life_documents").fetchall():
            pid = _normalize_persona_id(row["identity"])
            doc = _loads(row["state"], {})
            if isinstance(doc, dict):
                b = _slot(pid)
                if isinstance(doc.get("agenda"), list):
                    b["agenda"] = doc["agenda"]
                if isinstance(doc.get("body"), dict):
                    b["body"] = doc["body"]
                if isinstance(doc.get("growth"), dict):
                    b["growth"] = doc["growth"]

    if "world_timeline_keyframes" in tbls:
        by_pid: dict[str, list[dict[str, Any]]] = {}
        for row in src.execute("SELECT id, identity, occurred, kind, payload FROM world_timeline_keyframes ORDER BY occurred DESC").fetchall():
            pid = _normalize_persona_id(row["identity"])
            pl = _loads(row["payload"], {})
            entry = {
                "id": str(row["id"]),
                "occurred": _to_epoch(row["occurred"]),
                "kind": str(row["kind"] or "ambient"),
                **(pl if isinstance(pl, dict) else {}),
            }
            by_pid.setdefault(pid, []).append(entry)
        for pid, kfs in by_pid.items():
            _slot(pid)["timeline_keyframes"] = kfs

    return bundles


def _categorize_world_activity(kind: str) -> str:
    k = str(kind or "").strip().lower()
    if k.startswith(("project.", "step.", "proposal.")):
        return "projects"
    if k.startswith(("scene.", "action.", "admin.room", "admin.item", "admin.visual", "admin.arrange", "keepsake.", "garden.", "ecology.")):
        return "room"
    if k.startswith(("resident.", "invitation.", "visit.", "speech.", "admin.resident")):
        return "residents"
    if k.startswith(("movement.", "life.depart", "life.locate", "map.")):
        return "movement"
    return "admin"


def _supplement_world_v4(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    """Migrate World v4 subsystems: residents, invitations, visitor_policy, ecology, activity feed, keepsakes, avatars."""
    from dynamics_world.store.world_store import WorldSQLiteStore

    stats = {
        "residents": 0, "invitations": 0, "visitor_policies": 0, "ecology": 0,
        "activity_feed": 0, "keepsakes": 0, "avatar_models": 0, "avatar_selections": 0,
    }
    world_db = _resolve_v1_world_db(v1_root)
    avatar_dir = _find_first(v1_root, ("plugin_data/astrbot_plugin_dynamics_world/avatar-models", "dynamics_world/avatar-models"))

    residents_rows: list[tuple[Any, ...]] = []
    invite_rows: list[tuple[Any, ...]] = []
    policy_rows: list[tuple[Any, ...]] = []
    ecology_rows: list[tuple[Any, ...]] = []
    activity_rows: list[tuple[Any, ...]] = []
    keepsake_rows: list[tuple[Any, ...]] = []
    avatar_model_rows: list[tuple[Any, ...]] = []
    avatar_sel_rows: list[tuple[Any, ...]] = []
    primary_pid = "default"

    if world_db:
        with _open_ro(world_db) as src:
            tbls = _tables(src)
            if "lives" in tbls:
                lrow = src.execute("SELECT identity FROM lives LIMIT 1").fetchone()
                if lrow:
                    primary_pid = _normalize_persona_id(lrow["identity"])

            if "world_life_documents" in tbls:
                for row in src.execute("SELECT identity, state FROM world_life_documents").fetchall():
                    pid = _normalize_persona_id(row["identity"], primary_pid)
                    doc = _loads(row["state"], {})
                    if not isinstance(doc, dict):
                        continue
                    res_map = doc.get("residents")
                    if isinstance(res_map, dict):
                        for rid, rdata in res_map.items():
                            if not isinstance(rdata, dict):
                                continue
                            prof = rdata.get("profile") if isinstance(rdata.get("profile"), dict) else {}
                            rstate = {k: v for k, v in rdata.items() if k not in {"id", "card_id", "name", "enabled", "profile"}}
                            residents_rows.append((
                                str(rdata.get("id") or rid), pid, str(rdata.get("card_id") or ""),
                                str(rdata.get("name") or rid), int(bool(rdata.get("enabled", True))),
                                _dumps(prof), _dumps(rstate), _to_epoch(rdata.get("updated_at")),
                            ))
                    inv_map = doc.get("invitations")
                    if isinstance(inv_map, dict):
                        for iid, idata in inv_map.items():
                            if not isinstance(idata, dict):
                                continue
                            meta = {k: v for k, v in idata.items() if k not in {"id", "host", "guest", "place_id", "when", "scheduled_at", "status", "reason", "started_at", "ends_at"}}
                            invite_rows.append((
                                str(idata.get("id") or iid), pid, str(idata.get("host") or ""),
                                str(idata.get("guest") or ""), str(idata.get("place_id") or ""),
                                _to_epoch(idata.get("when") or idata.get("scheduled_at"), 0.0),
                                str(idata.get("status") or "pending"), str(idata.get("reason") or ""),
                                _to_epoch(idata.get("started_at"), 0.0), _to_epoch(idata.get("ends_at"), 0.0),
                                _dumps(meta), _to_epoch(idata.get("updated_at")),
                            ))

            if "world_visitor_policy" in tbls:
                for row in src.execute("SELECT * FROM world_visitor_policy").fetchall():
                    d = dict(row)
                    policy_rows.append((_normalize_persona_id(d.get("identity"), primary_pid), str(d.get("mode") or "pixel_avatar"), _to_epoch(d.get("updated"))))

            if "world_ecology" in tbls:
                for row in src.execute("SELECT * FROM world_ecology").fetchall():
                    d = dict(row)
                    ecology_rows.append((
                        _normalize_persona_id(d.get("identity"), primary_pid),
                        int(d.get("revision") or 1),
                        _dumps(_loads(d.get("state"), {})),
                        _to_epoch(d.get("updated")),
                    ))

            if "world_keepsakes" in tbls:
                for row in src.execute("SELECT * FROM world_keepsakes").fetchall():
                    d = dict(row)
                    keepsake_rows.append((
                        _normalize_persona_id(d.get("identity"), primary_pid),
                        int(d.get("revision") or 1),
                        _dumps(_loads(d.get("slots"), {})),
                        _dumps(_loads(d.get("archive"), [])),
                        _to_epoch(d.get("updated")),
                    ))

            if "world_life_receipts" in tbls:
                for row in src.execute("SELECT id, identity, occurred, kind, payload FROM world_life_receipts ORDER BY occurred DESC LIMIT 500").fetchall():
                    pl = _loads(row["payload"], {})
                    kind = str(row["kind"] or "receipt")
                    summary = str((pl.get("summary") or pl.get("text") or pl.get("reason") or kind) if isinstance(pl, dict) else kind)[:240]
                    activity_rows.append((
                        f"rcpt:{row['id']}", _normalize_persona_id(row["identity"], primary_pid),
                        "receipt", _categorize_world_activity(kind), kind, summary,
                        _to_epoch(row["occurred"]), _dumps(pl if isinstance(pl, dict) else {}),
                    ))

            if "world_scene_events" in tbls:
                for row in src.execute("SELECT event_id, identity, kind, occurred, payload FROM world_scene_events ORDER BY occurred DESC LIMIT 300").fetchall():
                    pl = _loads(row["payload"], {})
                    kind = str(row["kind"] or "scene")
                    summary = str((pl.get("summary") or pl.get("reason_code") or pl.get("text") or kind) if isinstance(pl, dict) else kind)[:240]
                    activity_rows.append((
                        f"scene:{row['event_id']}", _normalize_persona_id(row["identity"], primary_pid),
                        "scene", _categorize_world_activity(kind), kind, summary,
                        _to_epoch(row["occurred"]), _dumps(pl if isinstance(pl, dict) else {}),
                    ))

            if "world_map_events" in tbls:
                for row in src.execute("SELECT id, identity, kind, payload, occurred FROM world_map_events ORDER BY occurred DESC LIMIT 100").fetchall():
                    pl = _loads(row["payload"], {})
                    kind = str(row["kind"] or "movement")
                    summary = str((pl.get("summary") or pl.get("place_id") or kind) if isinstance(pl, dict) else kind)[:240]
                    activity_rows.append((
                        f"map:{row['id']}", _normalize_persona_id(row["identity"], primary_pid),
                        "map", _categorize_world_activity(kind), kind, summary,
                        _to_epoch(row["occurred"]), _dumps(pl if isinstance(pl, dict) else {}),
                    ))

    if avatar_dir and avatar_dir.is_dir():
        cat_file = avatar_dir / "catalog.json"
        if cat_file.exists():
            cat = _loads(cat_file.read_text(encoding="utf-8-sig"), {})
            if isinstance(cat, dict):
                for mid, mdata in cat.items():
                    if not isinstance(mdata, dict):
                        continue
                    avatar_model_rows.append((
                        str(mdata.get("id") or mid), str(mdata.get("name") or mid),
                        str(mdata.get("format") or "bbmodel"), _dumps(mdata), time.time(),
                    ))
        sel_dir = avatar_dir / "selections"
        if sel_dir.is_dir():
            for sf in sorted(sel_dir.glob("*.json")):
                sdata = _loads(sf.read_text(encoding="utf-8-sig"), {})
                if isinstance(sdata, dict):
                    spid = _normalize_persona_id(sdata.get("persona_id") or sdata.get("identity"), primary_pid)
                    avatar_sel_rows.append((
                        spid, str(sdata.get("model_id") or ""), int(sdata.get("texture_index") or 0),
                        str(sdata.get("home_room_id") or ""), str(sdata.get("garden_room_id") or ""),
                        int(sdata.get("revision") or 1), _to_epoch(sdata.get("updated_at")),
                    ))

    stats.update({
        "residents": len(residents_rows), "invitations": len(invite_rows), "visitor_policies": len(policy_rows),
        "ecology": len(ecology_rows), "activity_feed": len(activity_rows), "keepsakes": len(keepsake_rows),
        "avatar_models": len(avatar_model_rows), "avatar_selections": len(avatar_sel_rows),
    })
    if dry_run:
        return stats

    store = WorldSQLiteStore(_target_db_path(v2_root, "world", astrbot_layout))
    try:
        with store.transaction() as dst:
            if residents_rows:
                dst.executemany(
                    "INSERT OR IGNORE INTO world_residents(resident_id, persona_id, card_id, name, enabled, profile_json, state_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    residents_rows,
                )
            if invite_rows:
                dst.executemany(
                    "INSERT OR IGNORE INTO world_invitations(invitation_id, persona_id, host, guest, place_id, scheduled_at, status, reason, started_at, ends_at, metadata_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    invite_rows,
                )
            if policy_rows:
                dst.executemany(
                    "INSERT OR IGNORE INTO world_visitor_policy(persona_id, mode, updated_at) VALUES (?, ?, ?)",
                    policy_rows,
                )
            if ecology_rows:
                dst.executemany(
                    "INSERT OR IGNORE INTO world_ecology(persona_id, revision, state_json, updated_at) VALUES (?, ?, ?, ?)",
                    ecology_rows,
                )
            if keepsake_rows:
                dst.executemany(
                    "INSERT OR IGNORE INTO world_keepsakes(persona_id, revision, slots_json, archive_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                    keepsake_rows,
                )
            if activity_rows:
                dst.executemany(
                    "INSERT OR IGNORE INTO world_activity_feed(entry_id, persona_id, source, category, kind, summary, occurred_at, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    activity_rows,
                )
            if avatar_model_rows:
                dst.executemany(
                    "INSERT OR IGNORE INTO world_avatar_models(model_id, name, format, meta_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                    avatar_model_rows,
                )
            if avatar_sel_rows:
                dst.executemany(
                    "INSERT OR IGNORE INTO world_avatar_selection(persona_id, model_id, texture_index, home_room_id, garden_room_id, revision, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    avatar_sel_rows,
                )
    finally:
        store.close()
    return stats


def _supplement_memory_relations(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    """Migrate v1 learning.sqlite3 social relations (11.5k rows) and member directory into dynamics_memory.db."""
    from dynamics_memory.store.memory_store import UnifiedMemoryStore

    stats = {"social_relations": 0, "social_members": 0, "skipped_duplicates": 0}
    learn_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_dynamics_learning/learning.sqlite3", "dynamics_learning/learning.sqlite3", "learning.sqlite3"))
    if not learn_db:
        return stats

    with _open_ro(learn_db) as src:
        tbls = _tables(src)
        rel_rows = src.execute("SELECT * FROM relations").fetchall() if "relations" in tbls else []
        usr_rows = src.execute("SELECT * FROM users").fetchall() if "users" in tbls else []

    if dry_run:
        stats["social_relations"] = len(rel_rows)
        stats["social_members"] = len(usr_rows)
        return stats

    store = UnifiedMemoryStore(_target_db_path(v2_root, "memory", astrbot_layout))
    store.init()
    try:
        for batch in _chunks(usr_rows):
            with store.transaction() as dst:
                for row in batch:
                    d = dict(row)
                    umo = str(d.get("group_id") or "").strip()
                    mid = str(d.get("user_id") or "").strip()
                    if not umo or not mid:
                        continue
                    cur = dst.execute(
                        """
                        INSERT OR IGNORE INTO social_members(umo, member_id, member_name, message_count, last_seen)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (umo, mid, str(d.get("name") or mid), int(d.get("message_count") or 0), _to_epoch(d.get("last_seen"), 0.0)),
                    )
                    stats["social_members" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        for batch in _chunks(rel_rows):
            with store.transaction() as dst:
                for row in batch:
                    d = dict(row)
                    umo = str(d.get("group_id") or "").strip()
                    raw_a = str(d.get("a") or "").strip()
                    raw_b = str(d.get("b") or "").strip()
                    if not umo or not raw_a or not raw_b or raw_a == raw_b:
                        continue
                    ma, mb = (raw_a, raw_b) if raw_a <= raw_b else (raw_b, raw_a)
                    cur = dst.execute(
                        """
                        INSERT OR IGNORE INTO social_relations(
                            umo, member_a, member_b, score, hits, friendly_score, hostile_score,
                            directed_hits, reply_hits, at_hits, active_days, reasons, last_ts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            umo, ma, mb,
                            float(d.get("score") or 0.0),
                            int(d.get("hits") or 0),
                            float(d.get("friendly_score") or 0.0),
                            float(d.get("hostile_score") or 0.0),
                            int(d.get("directed_hits") or 0),
                            int(d.get("reply_hits") or 0),
                            int(d.get("at_hits") or 0),
                            int(d.get("active_days") or 0),
                            str(d.get("reasons") or ""),
                            _to_epoch(d.get("last_ts"), 0.0),
                        ),
                    )
                    stats["social_relations" if cur.rowcount > 0 else "skipped_duplicates"] += 1
    finally:
        store.close()
    return stats


def _supplement_visual_governance(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    """Ensure Visual GovernanceStore tables exist and seed curated templates / v1 quota rules."""
    from visual_media.store.governance_store import GovernanceStore
    from visual_media.store.visual_store import VisualStore

    stats = {"templates_seeded": 0, "quota_rules_migrated": 0}
    v_cfg = _find_first(v1_root, ("config/astrbot_plugin_visual_media_config.json", "visual_media/config.json"))
    daily_limit = 0
    if v_cfg:
        vc = _loads(v_cfg.read_text(encoding="utf-8-sig"), {})
        media = vc.get("media") if isinstance(vc.get("media"), dict) else {}
        daily_limit = int(media.get("make_meme_daily_limit") or 0)
    if dry_run:
        stats["quota_rules_migrated"] = 1 if daily_limit > 0 else 0
        return stats

    store = VisualStore(_target_db_path(v2_root, "visual", astrbot_layout))
    store.init()
    try:
        gov = GovernanceStore(store)
        gov.ensure_tables()
        stats["templates_seeded"] = len(gov.list_templates())
        if daily_limit > 0:
            existing = store.fetchone("SELECT rule_id FROM quota_rules WHERE rule_id = 'v1_global_daily'")
            if existing is None:
                store.execute(
                    """
                    INSERT OR IGNORE INTO quota_rules(
                        rule_id, scope_type, scope_id, daily_limit, period_seconds, max_requests, enabled, note, updated_at
                    ) VALUES ('v1_global_daily', 'global', '', ?, 0, 0, 1, 'Migrated from v1 make_meme_daily_limit', ?)
                    """,
                    (daily_limit, time.time()),
                )
                stats["quota_rules_migrated"] = 1
    finally:
        store.close()
    return stats


def _migrate_world_supplement(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    """Idempotently supplement an existing v2 dynamics_world.db with v1 stories, carrier notes, schedule, body, and keyframes."""
    from dynamics_world.models import PersonaClockState
    from dynamics_world.store.world_store import WorldSQLiteStore

    stats = {
        "written_stories": 0, "commitments_tagged": 0, "carrier_notes": 0,
        "clocks_enriched": 0, "daily_plan_items": 0, "agenda_items": 0, "timeline_keyframes": 0,
    }
    world_db = _resolve_v1_world_db(v1_root)
    if not world_db:
        return stats

    with _open_ro(world_db) as src:
        tbls = _tables(src)
        schedule_bundles = _collect_world_schedule_bundle(src, tbls)
        stories_by_pid: dict[str, list[dict[str, Any]]] = {}
        notes_by_pid: dict[str, list[dict[str, Any]]] = {}
        if "world_scene_state" in tbls:
            for row in src.execute("SELECT identity, state FROM world_scene_state").fetchall():
                pid = _normalize_persona_id(row["identity"])
                st = _loads(row["state"], {})
                if isinstance(st, dict):
                    projs, notes = _extract_world_works_and_notes(st, pid)
                    stories_by_pid.setdefault(pid, []).extend(projs)
                    notes_by_pid.setdefault(pid, []).extend(notes)

        for b in schedule_bundles.values():
            stats["daily_plan_items"] += len(b.get("daily_plan") or [])
            stats["agenda_items"] += len(b.get("agenda") or [])
            stats["timeline_keyframes"] += len(b.get("timeline_keyframes") or [])
        stats["written_stories"] = sum(len(v) for v in stories_by_pid.values())
        stats["carrier_notes"] = sum(len(v) for v in notes_by_pid.values())
        stats["clocks_enriched"] = len(schedule_bundles)

        if dry_run:
            return stats

        store = WorldSQLiteStore(_target_db_path(v2_root, "world", astrbot_layout))
        try:
            with store.transaction() as dst:
                # 1. Upsert real written stories into creative_projects
                for projs in stories_by_pid.values():
                    for proj in projs:
                        dst.execute(
                            """
                            INSERT INTO creative_projects(project_id, persona_id, title, status, stage, project_json, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(project_id) DO UPDATE SET
                                title = excluded.title,
                                status = excluded.status,
                                stage = excluded.stage,
                                project_json = excluded.project_json,
                                updated_at = excluded.updated_at
                            """,
                            (
                                proj["project_id"], proj["persona_id"], proj["title"],
                                proj["status"], proj["stage"], _dumps(proj), proj["updated_at"],
                            ),
                        )

                # 2. Ensure migrated commitments are clearly tagged as stage='commitment' & kind='commitment'
                for crow in dst.execute("SELECT project_id, project_json FROM creative_projects WHERE project_id LIKE 'cmt_%'").fetchall():
                    pjson = _loads(crow["project_json"], {})
                    if isinstance(pjson, dict) and pjson.get("kind") != "commitment":
                        pjson["kind"] = "commitment"
                        pjson["stage"] = "commitment"
                        dst.execute(
                            "UPDATE creative_projects SET stage = 'commitment', project_json = ? WHERE project_id = ?",
                            (_dumps(pjson), crow["project_id"]),
                        )
                        stats["commitments_tagged"] += 1

                # 3. Merge carrier_notes into existing room_scenes without clobbering keepsakes/style
                for pid, notes in notes_by_pid.items():
                    if not notes:
                        continue
                    srow = dst.execute("SELECT revision, scene_json FROM room_scenes WHERE persona_id = ?", (pid,)).fetchone()
                    if srow:
                        sdoc = _loads(srow["scene_json"], {})
                        if isinstance(sdoc, dict):
                            sdoc["carrier_notes"] = notes
                            dst.execute(
                                "UPDATE room_scenes SET scene_json = ?, updated_at = ? WHERE persona_id = ?",
                                (_dumps(sdoc), time.time(), pid),
                            )
                    else:
                        sdoc = {"persona_id": pid, "revision": 1, "cabin_style": "cottage", "current_room": "study", "rooms": {}, "carrying": [], "keepsakes": [], "carrier_notes": notes, "updated_at": time.time()}
                        dst.execute(
                            "INSERT OR IGNORE INTO room_scenes(persona_id, revision, scene_json, updated_at) VALUES (?, 1, ?, ?)",
                            (pid, _dumps(sdoc), time.time()),
                        )

                # 4. Merge schedule, body, growth, subjective_state, timeline_keyframes into existing persona_clock
                for pid, bundle in schedule_bundles.items():
                    if not bundle:
                        continue
                    crow = dst.execute("SELECT state_json FROM persona_clock WHERE persona_id = ?", (pid,)).fetchone()
                    existing = _loads(crow["state_json"], {}) if crow else PersonaClockState(persona_id=pid).to_dict()
                    if not isinstance(existing, dict):
                        existing = PersonaClockState(persona_id=pid).to_dict()
                    merged = {**existing, **bundle}
                    dst.execute(
                        """
                        INSERT INTO persona_clock(persona_id, state_json, updated_at) VALUES (?, ?, ?)
                        ON CONFLICT(persona_id) DO UPDATE SET state_json = excluded.state_json
                        """,
                        (pid, _dumps(merged), float(merged.get("updated_at") or time.time())),
                    )
        finally:
            store.close()
    return stats


def _migrate_world(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    from dynamics_world.models import CharacterCard, PersonaClockState, WorldBook
    from dynamics_world.store.world_store import WorldSQLiteStore

    stats = {
        "persona_clocks": 0, "life_events": 0, "diary_events": 0, "outreach_intents": 0, "creative_projects": 0,
        "worldbooks": 0, "character_cards": 0, "world_maps": 0, "weather_cache": 0, "room_scenes": 0,
        "horizon_sources": 0, "horizon_books": 0, "horizon_candidates": 0,
        "reading_notes": 0, "staged_interests": 0, "discussion_topics": 0,
        "skipped_duplicates": 0, "config_migrated": False,
    }
    world_db = _resolve_v1_world_db(v1_root)
    wb_json = _resolve_v1_worldbook_json(v1_root)
    hz_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_dynamics_horizons/horizons.sqlite3", "dynamics_horizons/horizons.sqlite3", "horizons.sqlite3"))

    store: WorldSQLiteStore | None = None
    if not dry_run:
        store = WorldSQLiteStore(_target_db_path(v2_root, "world", astrbot_layout))

    primary_persona = "default"
    try:
        # 1. Worldbooks & Character Cards from worldbook_store.json
        if wb_json:
            wb_data = _loads(wb_json.read_text(encoding="utf-8-sig"), {})
            if isinstance(wb_data, dict):
                books = wb_data.get("books") if isinstance(wb_data.get("books"), dict) else {}
                cards = wb_data.get("cards") if isinstance(wb_data.get("cards"), dict) else {}
                if dry_run:
                    stats["worldbooks"] += len(books)
                    stats["character_cards"] += len(cards)
                else:
                    assert store is not None
                    for bid, bdict in books.items():
                        if not isinstance(bdict, dict):
                            continue
                        bcopy = dict(bdict)
                        bcopy.setdefault("id", str(bid))
                        book = WorldBook.from_dict(bcopy)
                        with store.transaction() as dst:
                            cur = dst.execute(
                                "INSERT OR IGNORE INTO worldbooks(book_id, name, enabled, book_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                                (book.id, book.name, int(book.enabled), _dumps(book.to_dict()), _to_epoch(bdict.get("updated_at"))),
                            )
                            stats["worldbooks" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                    for cid, cdict in cards.items():
                        if not isinstance(cdict, dict):
                            continue
                        ccopy = dict(cdict)
                        ccopy.setdefault("id", str(cid))
                        card = CharacterCard.from_dict(ccopy)
                        with store.transaction() as dst:
                            cur = dst.execute(
                                "INSERT OR IGNORE INTO character_cards(card_id, persona_id, name, card_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                                (card.id, card.persona_id, card.name, _dumps(card.to_dict()), _to_epoch(cdict.get("updated_at"))),
                            )
                            stats["character_cards" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        # 2. Narrative SQLite (lives, events, diary, intents, maps, weather, scenes/keepsakes)
        if world_db:
            with _open_ro(world_db) as src:
                tbls = _tables(src)
                if "lives" in tbls:
                    rows = src.execute("SELECT * FROM lives").fetchall()
                    if dry_run:
                        stats["persona_clocks"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    pid = _normalize_persona_id(d.get("identity"))
                                    if primary_persona == "default" and pid != "default":
                                        primary_persona = pid
                                    raw_st = _loads(d.get("state"), {})
                                    avail = str(raw_st.get("availability") or "")
                                    state_val = str(raw_st.get("state") or ("sleep" if "sleep" in avail else ("busy" if avail == "busy" else "awake")))
                                    clock = PersonaClockState.from_dict({
                                        "persona_id": pid,
                                        "state": state_val,
                                        "activity_code": raw_st.get("activity_code") or "resting",
                                        "activity_label": raw_st.get("activity") or raw_st.get("activity_label") or "休息",
                                        "mood": raw_st.get("mood") or "平静",
                                        "location": raw_st.get("location") or "小屋",
                                        "outfit": raw_st.get("outfit") or "日常便服",
                                        "summary": raw_st.get("summary") or "",
                                        "revision": int(d.get("revision") or 1),
                                        "updated_at": _to_epoch(d.get("updated")),
                                    })
                                    cur = dst.execute(
                                        "INSERT OR IGNORE INTO persona_clock(persona_id, state_json, updated_at) VALUES (?, ?, ?)",
                                        (pid, _dumps(clock.to_dict()), clock.updated_at),
                                    )
                                    stats["persona_clocks" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "events" in tbls:
                    rows = src.execute("SELECT * FROM events").fetchall()
                    if dry_run:
                        stats["life_events"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    pl = _loads(d.get("payload"), {})
                                    pid = _normalize_persona_id(d.get("identity"))
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO life_events(
                                            event_id, persona_id, kind, title, detail, occurred_at, metadata_json
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("event_id")),
                                            pid,
                                            str(pl.get("kind") or "life"),
                                            str(pl.get("title") or pl.get("activity") or "生活事件"),
                                            str(pl.get("detail") or pl.get("summary") or pl.get("text") or ""),
                                            _to_epoch(d.get("occurred") or d.get("created")),
                                            _dumps(pl),
                                        ),
                                    )
                                    stats["life_events" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "diary" in tbls:
                    rows = src.execute("SELECT * FROM diary").fetchall()
                    if dry_run:
                        stats["diary_events"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    pid = _normalize_persona_id(d.get("identity"))
                                    text = str(d.get("text") or "").strip()
                                    if not text:
                                        continue
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO life_events(
                                            event_id, persona_id, kind, title, detail, fact_kind, occurred_at, metadata_json
                                        ) VALUES (?, ?, 'diary', ?, ?, ?, ?, '{}')
                                        """,
                                        (
                                            f"diary_{d.get('entry_id')}",
                                            pid,
                                            text[:32] + ("…" if len(text) > 32 else ""),
                                            text,
                                            str(d.get("fact_kind") or "fiction"),
                                            _to_epoch(d.get("occurred")),
                                        ),
                                    )
                                    stats["diary_events" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "intents" in tbls:
                    rows = src.execute("SELECT * FROM intents").fetchall()
                    if dry_run:
                        stats["outreach_intents"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    pl = _loads(d.get("payload"), {})
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO outreach_intents(
                                            intent_id, persona_id, target_umo, topic, draft_text, status, created_at, expires_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("intent_id")),
                                            _normalize_persona_id(d.get("identity")),
                                            str(d.get("umo") or ""),
                                            str(pl.get("topic") or "outreach"),
                                            str(pl.get("draft_text") or pl.get("text") or ""),
                                            str(d.get("status") or "pending"),
                                            _to_epoch(d.get("updated")),
                                            _to_epoch(d.get("expires"), 0.0),
                                        ),
                                    )
                                    stats["outreach_intents" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "commitments" in tbls:
                    rows = src.execute("SELECT * FROM commitments").fetchall()
                    if dry_run:
                        stats["creative_projects"] += len(rows)
                    else:
                        assert store is not None
                        with store.transaction() as dst:
                            for row in rows:
                                d = dict(row)
                                pl = _loads(d.get("payload"), {})
                                pid = _normalize_persona_id(d.get("identity"))
                                cid = str(d.get("commitment_id"))
                                title = str(pl.get("title") or pl.get("description") or cid)[:80]
                                c_status = "completed" if str(d.get("status") or "").lower() in {"done", "completed"} else "active"
                                now_ts = _to_epoch(pl.get("updated_at") or pl.get("created_at"))
                                proj = {
                                    "project_id": cid, "persona_id": pid, "kind": "commitment", "title": title,
                                    "outline": str(pl.get("description") or ""), "status": c_status,
                                    "stage": "commitment",
                                    "target_parts": 1, "parts": [], "chapters": [], "revision": 1,
                                    "created_at": _to_epoch(pl.get("created_at"), now_ts), "updated_at": now_ts,
                                }
                                cur = dst.execute(
                                    "INSERT OR IGNORE INTO creative_projects(project_id, persona_id, title, status, stage, project_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                    (cid, pid, title, c_status, "commitment", _dumps(proj), now_ts),
                                )
                                stats["creative_projects" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "world_maps" in tbls:
                    rows = src.execute("SELECT * FROM world_maps").fetchall()
                    pos_by_pid: dict[str, dict[str, Any]] = {}
                    if "world_positions" in tbls:
                        for pr in src.execute("SELECT identity, state FROM world_positions").fetchall():
                            pos_by_pid[_normalize_persona_id(pr["identity"])] = _loads(pr["state"], {})
                    if dry_run:
                        stats["world_maps"] += len(rows)
                    else:
                        assert store is not None
                        with store.transaction() as dst:
                            for row in rows:
                                d = dict(row)
                                pid = _normalize_persona_id(d.get("identity"))
                                doc = _loads(d.get("document"), {})
                                if isinstance(doc, dict) and pid in pos_by_pid:
                                    doc["position"] = pos_by_pid[pid]
                                cur = dst.execute(
                                    "INSERT OR IGNORE INTO world_maps(persona_id, mode, revision, map_json, updated_at) VALUES (?, 'virtual', ?, ?, ?)",
                                    (pid, int(d.get("revision") or 1), _dumps(doc), _to_epoch(d.get("created"))),
                                )
                                stats["world_maps" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "world_weather_cache" in tbls or "world_environment" in tbls:
                    w_rows = src.execute("SELECT * FROM world_weather_cache").fetchall() if "world_weather_cache" in tbls else []
                    env_settings: dict[str, Any] = {}
                    env_pid = primary_persona
                    if "world_environment" in tbls:
                        erow = src.execute("SELECT identity, settings FROM world_environment LIMIT 1").fetchone()
                        if erow:
                            env_pid = _normalize_persona_id(erow["identity"], primary_persona)
                            env_settings = _loads(erow["settings"], {})
                    if dry_run:
                        stats["weather_cache"] += max(len(w_rows), 1 if env_settings else 0)
                    else:
                        assert store is not None
                        with store.transaction() as dst:
                            if w_rows:
                                for row in w_rows:
                                    d = dict(row)
                                    payload = _loads(d.get("payload"), {})
                                    settings = {**env_settings, "mode": env_settings.get("mode", "open_meteo"), "cache_key": d.get("cache_key", "")}
                                    cur = dst.execute(
                                        "INSERT OR IGNORE INTO weather_cache(persona_id, settings_json, snapshot_json, updated_at) VALUES (?, ?, ?, ?)",
                                        (env_pid, _dumps(settings), _dumps(payload), _to_epoch(d.get("updated"))),
                                    )
                                    stats["weather_cache" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                            elif env_settings:
                                cur = dst.execute(
                                    "INSERT OR IGNORE INTO weather_cache(persona_id, settings_json, snapshot_json, updated_at) VALUES (?, ?, '{}', ?)",
                                    (env_pid, _dumps(env_settings), time.time()),
                                )
                                stats["weather_cache" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "world_scene_state" in tbls or "world_keepsakes" in tbls:
                    scene_rows = src.execute("SELECT * FROM world_scene_state").fetchall() if "world_scene_state" in tbls else []
                    cabin_style = "cottage"
                    if "world_cabin_homes" in tbls:
                        home_row = src.execute("SELECT payload FROM world_cabin_homes LIMIT 1").fetchone()
                        if home_row:
                            cabin_style = str(_loads(home_row[0], {}).get("style") or "cottage")
                    keepsakes_by_pid: dict[str, list[dict[str, Any]]] = {}
                    if "world_keepsakes" in tbls:
                        for kr in src.execute("SELECT identity, slots, archive FROM world_keepsakes").fetchall():
                            kpid = _normalize_persona_id(kr["identity"])
                            items: list[dict[str, Any]] = []
                            slots_d = _loads(kr["slots"], {})
                            if isinstance(slots_d, dict):
                                for slot_name, obj in slots_d.items():
                                    if isinstance(obj, dict):
                                        items.append({"slot": slot_name, "title": obj.get("title", ""), "note": obj.get("summary", ""), **obj})
                            arch = _loads(kr["archive"], [])
                            if isinstance(arch, list):
                                for obj in arch[:40]:
                                    if isinstance(obj, dict):
                                        items.append({"title": obj.get("title", ""), "note": obj.get("summary", ""), **obj})
                            keepsakes_by_pid[kpid] = items
                    if dry_run:
                        stats["room_scenes"] += max(len(scene_rows), len(keepsakes_by_pid))
                    else:
                        assert store is not None
                        pids = {_normalize_persona_id(r["identity"]) for r in scene_rows} | set(keepsakes_by_pid)
                        with store.transaction() as dst:
                            for spid in sorted(pids):
                                raw_scene = next((_loads(r["state"], {}) for r in scene_rows if _normalize_persona_id(r["identity"]) == spid), {})
                                rev = next((int(r["revision"] or 1) for r in scene_rows if _normalize_persona_id(r["identity"]) == spid), 1)
                                scene_doc = {
                                    "persona_id": spid,
                                    "revision": rev,
                                    "cabin_style": cabin_style,
                                    "current_room": "study",
                                    "rooms": {
                                        "study": {"id": "study", "name": "书房", "items": ["notebook", "desk_lamp", "teacup"]},
                                        "bedroom": {"id": "bedroom", "name": "卧室", "items": ["bed", "blanket"]},
                                        "garden": {"id": "garden", "name": "庭院", "items": ["watering_can", "mailbox"]},
                                    },
                                    "carrying": [],
                                    "keepsakes": keepsakes_by_pid.get(spid, []),
                                    "active_action": None,
                                    "v1_places": raw_scene.get("places", {}) if isinstance(raw_scene, dict) else {},
                                    "updated_at": time.time(),
                                }
                                cur = dst.execute(
                                    "INSERT OR IGNORE INTO room_scenes(persona_id, revision, scene_json, updated_at) VALUES (?, ?, ?, ?)",
                                    (spid, rev, _dumps(scene_doc), time.time()),
                                )
                                stats["room_scenes" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        # 3. Horizons SQLite (sources, books, candidate_items, reading_logs, staged_interests, discussion_questions)
        if hz_db:
            with _open_ro(hz_db) as src:
                tbls = _tables(src)
                if "sources" in tbls:
                    rows = src.execute("SELECT * FROM sources").fetchall()
                    if dry_run:
                        stats["horizon_sources"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    sk = str(d.get("source_kind") or "rss")
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO horizon_sources(
                                            source_id, persona_id, provider_id, source_kind, name, config_json,
                                            cursor_json, enabled, cooldown_until, last_polled_at, last_error, created_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("source_id")),
                                            _normalize_persona_id(d.get("identity")),
                                            f"builtin:{sk}",
                                            sk,
                                            str(d.get("name") or sk),
                                            str(d.get("config_json") or "{}"),
                                            str(d.get("cursor_json") or "{}"),
                                            int(d.get("enabled") if d.get("enabled") is not None else 1),
                                            _to_epoch(d.get("cooldown_until"), 0.0),
                                            _to_epoch(d.get("last_poll_at"), 0.0),
                                            str(d.get("last_error") or ""),
                                            _to_epoch(d.get("created_at")),
                                        ),
                                    )
                                    stats["horizon_sources" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "books" in tbls:
                    rows = src.execute("SELECT * FROM books").fetchall()
                    if dry_run:
                        stats["horizon_books"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO horizon_books(
                                            book_id, persona_id, title, author, source_kind, status,
                                            chapter_index, total_chapters, continuity_json, updated_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("book_id")),
                                            _normalize_persona_id(d.get("identity")),
                                            str(d.get("title") or "Untitled"),
                                            str(d.get("creator") or ""),
                                            str(d.get("source_kind") or "ebook"),
                                            str(d.get("status") or "reading"),
                                            int(d.get("chapter_cursor") or 0),
                                            int(d.get("total_chapters") or 0),
                                            str(d.get("meta_json") or "{}"),
                                            _to_epoch(d.get("updated_at")),
                                        ),
                                    )
                                    stats["horizon_books" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "candidate_items" in tbls:
                    rows = src.execute("SELECT * FROM candidate_items").fetchall()
                    if dry_run:
                        stats["horizon_candidates"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    sk = str(d.get("source_kind") or "rss")
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO horizon_candidates(
                                            candidate_id, persona_id, source_id, provider_id, source_kind,
                                            external_id, title, creator, summary, url, full_text, content_ready, published_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("candidate_id")),
                                            _normalize_persona_id(d.get("identity")),
                                            str(d.get("source_id") or "v1"),
                                            f"builtin:{sk}",
                                            sk,
                                            str(d.get("external_id") or d.get("candidate_id")),
                                            str(d.get("title") or ""),
                                            str(d.get("creator") or ""),
                                            str(d.get("summary") or ""),
                                            str(d.get("raw_url") or ""),
                                            str(d.get("full_text") or ""),
                                            int(d.get("content_ready") or 0),
                                            _to_epoch(d.get("published_at")),
                                        ),
                                    )
                                    stats["horizon_candidates" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "reading_logs" in tbls:
                    rows = src.execute("SELECT * FROM reading_logs").fetchall()
                    if dry_run:
                        stats["reading_notes"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    cite = _loads(d.get("citation_json"), {})
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO reading_notes(
                                            note_id, persona_id, source_kind, title, creator, digest, reflection, fact_kind, created_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("log_id")),
                                            _normalize_persona_id(d.get("identity")),
                                            str(d.get("source_kind") or "rss"),
                                            str(cite.get("title") or d.get("raw_url") or "Reading Note"),
                                            str(cite.get("creator") or ""),
                                            str(d.get("digest") or ""),
                                            str(d.get("reflection") or ""),
                                            str(d.get("fact_kind") or "external_media"),
                                            _to_epoch(d.get("created_at")),
                                        ),
                                    )
                                    stats["reading_notes" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "staged_interests" in tbls:
                    rows = src.execute("SELECT * FROM staged_interests").fetchall()
                    if dry_run:
                        stats["staged_interests"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO staged_interests(
                                            interest_id, persona_id, topic, summary, heat_score, last_reinforced_at
                                        ) VALUES (?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("interest_id")),
                                            _normalize_persona_id(d.get("identity")),
                                            str(d.get("topic") or ""),
                                            str(d.get("summary") or ""),
                                            float(d.get("heat_score") or 1.0),
                                            _to_epoch(d.get("last_reinforced_at") or d.get("updated_at")),
                                        ),
                                    )
                                    stats["staged_interests" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "discussion_questions" in tbls:
                    rows = src.execute("SELECT * FROM discussion_questions").fetchall()
                    if dry_run:
                        stats["discussion_topics"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO discussion_topics(
                                            topic_id, persona_id, note_id, topic, question, status, created_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("question_id")),
                                            _normalize_persona_id(d.get("identity")),
                                            str(d.get("log_id") or ""),
                                            str(d.get("topic") or ""),
                                            str(d.get("question") or ""),
                                            str(d.get("status") or "open"),
                                            _to_epoch(d.get("created_at")),
                                        ),
                                    )
                                    stats["discussion_topics" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        w_cfg = _find_first(v1_root, ("config/astrbot_plugin_dynamics_world_config.json", "dynamics_world/config.json"))
        h_cfg = _find_first(v1_root, ("config/astrbot_plugin_dynamics_horizons_config.json", "dynamics_horizons/config.json"))
        merged: dict[str, Any] = {}
        if w_cfg:
            wc = _loads(w_cfg.read_text(encoding="utf-8-sig"), {})
            if "enabled" in wc:
                merged["enabled"] = bool(wc["enabled"])
            if "max_entries" in wc:
                merged["worldbook_max_entries"] = int(wc["max_entries"])
            if "max_inject_chars" in wc:
                merged["worldbook_max_chars"] = int(wc["max_inject_chars"])
        if h_cfg:
            hc = _loads(h_cfg.read_text(encoding="utf-8-sig"), {})
            if "review_mode" in hc:
                merged["horizons_review_mode"] = str(hc["review_mode"])
            if "daily_digest_quota" in hc:
                merged["horizons_daily_read_limit"] = int(hc["daily_digest_quota"])
            if "interest_half_life_days" in hc:
                merged["interest_half_life_days"] = float(hc["interest_half_life_days"])
        if merged:
            stats["config_migrated"] = True
            _write_json(_target_config_path(v2_root, "world", astrbot_layout), merged, dry_run=dry_run)
    finally:
        if store is not None:
            store.close()
    # Always supplement with resolved written stories, carrier notes, schedule, body, growth, and keyframes
    sup = _migrate_world_supplement(v1_root, v2_root, dry_run, astrbot_layout)
    stats.update(sup)
    return stats


def _migrate_visual(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    from visual_media.store.visual_store import VisualStore

    stats = {"stickers": 0, "characters": 0, "preferences": 0, "jobs": 0, "skipped_duplicates": 0, "config_migrated": False}
    emoji_db = _find_first(
        v1_root,
        (
            "plugin_data/astrbot_plugin_visual_media/memes/cache/emoji.db",
            "plugin_data/astrbot_plugin_visual_media/memes/emoji.db",
            "plugin_data/astrbot_plugin_visual_media/emoji.db",
            "visual_media/memes/cache/emoji.db",
            "visual_media/memes/emoji.db",
            "visual_media/emoji.db",
            "emoji.db",
        ),
    )
    lib_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_visual_media/visual_library.sqlite3", "visual_media/visual_library.sqlite3", "visual_library.sqlite3"))
    beh_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_visual_media/media_behavior.sqlite3", "visual_media/media_behavior.sqlite3", "media_behavior.sqlite3"))
    jobs_db = _find_first(
        v1_root,
        (
            "plugin_data/astrbot_plugin_visual_media/v2/jobs.sqlite3",
            "plugin_data/astrbot_plugin_visual_media/jobs.sqlite3",
            "visual_media/v2/jobs.sqlite3",
            "visual_media/jobs.sqlite3",
            "jobs.sqlite3",
        ),
    )

    store: VisualStore | None = None
    if not dry_run:
        store = VisualStore(_target_db_path(v2_root, "visual", astrbot_layout))
        store.init()

    try:
        if emoji_db:
            with _open_ro(emoji_db) as src:
                tbls = _tables(src)
                tags_by_path: dict[str, list[str]] = {}
                scenes_by_path: dict[str, list[str]] = {}
                if "emoji_tag" in tbls:
                    for r in src.execute("SELECT path, tag FROM emoji_tag").fetchall():
                        tags_by_path.setdefault(r["path"], []).append(r["tag"])
                if "emoji_scene" in tbls:
                    for r in src.execute("SELECT path, scene FROM emoji_scene").fetchall():
                        scenes_by_path.setdefault(r["path"], []).append(r["scene"])
                if "emoji" in tbls:
                    rows = src.execute("SELECT * FROM emoji").fetchall()
                    if dry_run:
                        stats["stickers"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    sha = str(d.get("hash") or hashlib.sha256(str(d.get("path")).encode("utf-8")).hexdigest())
                                    now = time.time()
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO stickers(
                                            sticker_id, sha256, phash, file_path, category, description, overlay_text,
                                            tags_json, scenes_json, emotions_json, character, scope_mode, origin_scope,
                                            width, height, img_format, byte_size, is_favorite, use_count, last_used_at,
                                            created_at, updated_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            sha[:16], sha, str(d.get("phash") or ""), str(d.get("path") or ""),
                                            str(d.get("category") or "general"), str(d.get("desc") or ""),
                                            str(d.get("overlay_text") or ""),
                                            _dumps(tags_by_path.get(d.get("path"), [])),
                                            _dumps(scenes_by_path.get(d.get("path"), [])),
                                            str(d.get("emotions_json") or "[]"),
                                            str(d.get("character") or ""),
                                            str(d.get("scope_mode") or "public"),
                                            str(d.get("origin_target") or ""),
                                            int(d.get("width") or 0), int(d.get("height") or 0),
                                            str(d.get("format") or ""), int(d.get("bytes") or 0),
                                            int(d.get("is_favorite") or 0), int(d.get("use_count") or 0),
                                            _to_epoch(d.get("last_used_at"), 0.0),
                                            _to_epoch(d.get("created_at"), now), now,
                                        ),
                                    )
                                    stats["stickers" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        if lib_db:
            with _open_ro(lib_db) as src:
                if "profiles" in _tables(src):
                    rows = src.execute("SELECT * FROM profiles").fetchall()
                    if dry_run:
                        stats["characters"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    data = _loads(d.get("data"), {})
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO character_profiles(
                                            key, name, appearance, style, references_json, isolate_references, updated_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("key")),
                                            str(data.get("name") or d.get("key")),
                                            str(data.get("appearance") or ""),
                                            str(data.get("style") or ""),
                                            _dumps(data.get("references") or []),
                                            int(bool(data.get("isolate_references", False))),
                                            time.time(),
                                        ),
                                    )
                                    stats["characters" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        if beh_db:
            with _open_ro(beh_db) as src:
                tbls = _tables(src)
                if "preferences" in tbls:
                    rows = src.execute("SELECT * FROM preferences").fetchall()
                    if dry_run:
                        stats["preferences"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    data = _loads(d.get("data"), {})
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO media_preferences(
                                            scope_key, persona_id, frequency, allow_stickers, allow_generation,
                                            auto_collect, cooldown_seconds, preferred_character, updated_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("scope") or "default"),
                                            str(d.get("member") or ""),
                                            str(data.get("frequency") or "auto"),
                                            int(bool(data.get("allow_stickers", True))),
                                            int(bool(data.get("allow_generation", True))),
                                            int(bool(data.get("auto_collect", False))),
                                            float(data.get("cooldown_seconds") or 120.0),
                                            str(data.get("preferred_character") or ""),
                                            _to_epoch(d.get("updated")),
                                        ),
                                    )
                                    stats["preferences" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        if jobs_db:
            with _open_ro(jobs_db) as src:
                if "jobs" in _tables(src):
                    rows = src.execute("SELECT * FROM jobs").fetchall()
                    if dry_run:
                        stats["jobs"] += len(rows)
                    else:
                        assert store is not None
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    req = _loads(d.get("request_json"), {})
                                    res = _loads(d.get("result_json"), {})
                                    cur = dst.execute(
                                        """
                                        INSERT OR IGNORE INTO generation_jobs(
                                            job_id, mode, status, prompt, output_paths_json, error, created_at, updated_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            str(d.get("job_id")),
                                            str(req.get("mode") or "generate"),
                                            str(d.get("state") or "done"),
                                            str(req.get("prompt") or ""),
                                            _dumps(res.get("output_paths") or []),
                                            str(d.get("error_message") or ""),
                                            _to_epoch(d.get("created_at")),
                                            _to_epoch(d.get("updated_at")),
                                        ),
                                    )
                                    stats["jobs" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        char_info_path = _find_first(v1_root, ("plugin_data/astrbot_plugin_visual_media/memes/character_info.json", "visual_media/memes/character_info.json"))
        if char_info_path:
            cinfo = _loads(char_info_path.read_text(encoding="utf-8-sig"), {})
            if isinstance(cinfo, dict) and not dry_run:
                assert store is not None
                with store.transaction() as dst:
                    for ckey, cval in cinfo.items():
                        if not isinstance(cval, dict):
                            continue
                        desc = str(cval.get("desc") or cval.get("appearance") or "").strip()
                        cname = str(cval.get("name") or ckey).strip()
                        existing = dst.execute("SELECT appearance FROM character_profiles WHERE key = ?", (str(ckey),)).fetchone()
                        if existing is None:
                            dst.execute(
                                "INSERT OR IGNORE INTO character_profiles(key, name, appearance, style, references_json, isolate_references, updated_at) VALUES (?, ?, ?, '', '[]', 0, ?)",
                                (str(ckey), cname, desc, time.time()),
                            )
                            stats["characters"] += 1
                        elif desc and not str(existing["appearance"] or "").strip():
                            dst.execute("UPDATE character_profiles SET appearance = ?, updated_at = ? WHERE key = ?", (desc, time.time(), str(ckey)))

        gen_hist_path = _find_first(v1_root, ("plugin_data/astrbot_plugin_visual_media/generation_history.json", "visual_media/generation_history.json"))
        if gen_hist_path:
            gh = _loads(gen_hist_path.read_text(encoding="utf-8-sig"), {})
            entries = gh if isinstance(gh, list) else (gh.get("items") or gh.get("records") or gh.get("history") or [] if isinstance(gh, dict) else [])
            if isinstance(entries, list):
                if dry_run:
                    stats["jobs"] += len(entries)
                else:
                    assert store is not None
                    with store.transaction() as dst:
                        for idx, item in enumerate(entries):
                            if not isinstance(item, dict):
                                continue
                            jid = str(item.get("job_id") or item.get("id") or f"v1_hist_{idx}")
                            ts = _to_epoch(item.get("created_at") or item.get("timestamp"))
                            outs = item.get("output_paths") or ([item["output_path"]] if item.get("output_path") else [])
                            cur = dst.execute(
                                "INSERT OR IGNORE INTO generation_jobs(job_id, mode, status, prompt, output_paths_json, error, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                (jid, str(item.get("mode") or "generate"), str(item.get("status") or "done"), str(item.get("prompt") or ""), _dumps(outs), str(item.get("error") or ""), ts, ts),
                            )
                            stats["jobs" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        v_cfg = _find_first(v1_root, ("config/astrbot_plugin_visual_media_config.json", "visual_media/config.json"))
        if v_cfg:
            vc = _loads(v_cfg.read_text(encoding="utf-8-sig"), {})
            memes = vc.get("memes") if isinstance(vc.get("memes"), dict) else {}
            gen = vc.get("generation") if isinstance(vc.get("generation"), dict) else {}
            gen_ps = gen.get("provider_settings") if isinstance(gen.get("provider_settings"), dict) else {}
            media = vc.get("media") if isinstance(vc.get("media"), dict) else {}
            flat: dict[str, Any] = {
                "auto_collect_stickers": bool(memes.get("steal_meme", memes.get("auto_collect", False))),
                "default_sticker_frequency": str(media.get("default_frequency", "auto")),
                "enable_embedding_search": bool(memes.get("enable_embedding_search", True)),
                "embedding_provider_id": str(memes.get("embedding_provider_id", "")),
                "image_provider": _normalize_visual_image_provider(gen_ps.get("provider") or gen.get("provider") or "google"),
                "image_api_base": str(gen_ps.get("api_base") or gen.get("api_base") or ""),
                "image_api_key": str(gen_ps.get("api_key") or gen.get("api_key") or ""),
                "image_model": str(gen_ps.get("model") or gen.get("model") or ""),
                "character_check_enabled": bool(media.get("character_check_enabled", gen.get("character_check_enabled", True))),
            }
            stats["config_migrated"] = True
            _write_json(_target_config_path(v2_root, "visual", astrbot_layout), flat, dry_run=dry_run)
    finally:
        if store is not None:
            store.close()
    return stats


@contextmanager
def _open_v1_steam_db(v1_root: Path) -> Iterator[Path | None]:
    """Locate v1 steam_monitor.db directly under v1_root or inside astrbot_plugin_dynamics_games.tar.gz."""
    direct = _find_first(
        v1_root,
        (
            "plugin_data/astrbot_plugin_dynamics_games/steam_monitor.db",
            "astrbot_plugin_dynamics_games/steam_monitor.db",
            "dynamics_games/steam_monitor.db",
            "steam_monitor/steam_monitor.db",
            "steam_monitor.db",
        ),
    )
    if direct is not None:
        yield direct
        return

    archive = _find_first(
        v1_root,
        (
            "plugin_data/astrbot_plugin_dynamics_games.tar.gz",
            "astrbot_plugin_dynamics_games.tar.gz",
            "astrbot_plugin_dynamics_games.tgz",
        ),
    )
    if archive is None:
        yield None
        return

    with tempfile.TemporaryDirectory(prefix="dynamics_v1_steam_") as tmp:
        with tarfile.open(archive, "r:*") as tf:
            members = [m for m in tf.getmembers() if m.isfile() and Path(m.name).name == "steam_monitor.db"]
            if not members:
                yield None
                return
            extracted_fh = tf.extractfile(members[0])
            if extracted_fh is None:
                yield None
                return
            out_path = Path(tmp) / "steam_monitor.db"
            out_path.write_bytes(extracted_fh.read())
            yield out_path


def _migrate_steam(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    """Idempotently migrate v1 dynamics_games/steam_monitor.db & steam_monitor config into astrbot_plugin_steam_monitor."""
    from steam_monitor.store import SteamStore

    from chat_dynamics.sdk import ConfigSchemaManager

    table_specs: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("kv_meta", ("key", "value", "updated_at")),
        (
            "group_settings",
            (
                "group_id",
                "notify_session",
                "monitor_enabled",
                "achievement_enabled",
                "rank_push_enabled",
                "rank_push_global",
                "updated_at",
            ),
        ),
        ("group_players", ("group_id", "steam_id", "added_at")),
        ("push_routes", ("steam_id", "target_group_id", "created_at")),
        (
            "player_bindings",
            ("steam_id", "qq_id", "nickname", "last_persona_name", "last_avatar_url", "updated_at"),
        ),
        (
            "active_sessions",
            (
                "steam_id",
                "game_id",
                "game_name",
                "started_at",
                "state",
                "exited_at",
                "exit_deadline",
                "last_seen_at",
                "consecutive_failures",
                "player_name",
                "avatar_url",
            ),
        ),
        ("play_sessions", ("steam_id", "game_id", "game_name", "started_at", "ended_at", "duration_sec", "source")),
        ("legacy_daily_playtime", ("day_key", "steam_id", "game_id", "game_name", "seconds")),
        ("game_cache", ("game_id", "name_zh", "name_en", "header_url", "updated_at")),
        (
            "achievement_events",
            (
                "steam_id",
                "player_name",
                "game_id",
                "game_name",
                "apiname",
                "display_name",
                "description",
                "icon_url",
                "global_percent",
                "unlocked_at",
            ),
        ),
    )

    stats: dict[str, Any] = {
        "db_found": False,
        "kv_meta": 0,
        "group_settings": 0,
        "group_players": 0,
        "push_routes": 0,
        "player_bindings": 0,
        "active_sessions": 0,
        "play_sessions": 0,
        "legacy_daily_playtime": 0,
        "game_cache": 0,
        "achievement_events": 0,
        "skipped_duplicates": 0,
        "config_migrated": False,
        "config_filled_non_default": 0,
        "secrets_preserved": [],
    }

    db_path = _target_db_path(v2_root, "steam", astrbot_layout)
    store: SteamStore | None = None
    if not dry_run:
        store = SteamStore(db_path)
        store.init()

    try:
        with _open_v1_steam_db(v1_root) as src_db:
            if src_db is not None and src_db.exists():
                stats["db_found"] = True
                src = _open_ro(src_db)
                try:
                    existing_tables = _tables(src)
                    for table, target_cols in table_specs:
                        if table not in existing_tables:
                            continue
                        src_cols = {r["name"] for r in src.execute(f'PRAGMA table_info("{table}")').fetchall()}
                        cols = [c for c in target_cols if c in src_cols]
                        if not cols:
                            continue
                        col_sql = ", ".join(cols)
                        rows = src.execute(f'SELECT {col_sql} FROM "{table}"').fetchall()
                        if dry_run:
                            stats[table] = len(rows)
                            continue
                        assert store is not None
                        placeholders = ", ".join("?" for _ in cols)
                        insert_sql = f'INSERT OR IGNORE INTO "{table}"({col_sql}) VALUES ({placeholders})'
                        for batch in _chunks(rows):
                            with store.transaction() as dst:
                                for row in batch:
                                    cur = dst.execute(insert_sql, tuple(row[c] for c in cols))
                                    if cur.rowcount > 0:
                                        stats[table] += 1
                                    else:
                                        stats["skipped_duplicates"] += 1
                finally:
                    src.close()

        cfg_src = _find_first(
            v1_root,
            (
                "config/astrbot_plugin_dynamics_games_config.json",
                "astrbot_plugin_dynamics_games_config.json",
                "config/astrbot_plugin_steam_monitor_config.json",
                "steam_monitor/config.json",
            ),
        )
        schema_path = ROOT / "packages" / "steam_monitor" / "config_schema.json"
        if cfg_src is not None and schema_path.exists():
            raw = _loads(cfg_src.read_text(encoding="utf-8-sig"), {})
            if isinstance(raw, dict):
                v1_steam = raw.get("steam_monitor") if isinstance(raw.get("steam_monitor"), dict) else raw
                if isinstance(v1_steam, dict) and v1_steam:
                    mgr = ConfigSchemaManager.from_file(schema_path)
                    cfg_file = _target_config_path(v2_root, "steam", astrbot_layout)
                    runtime_cfg_file = db_path.parent / "steam_config.json"
                    existing: dict[str, Any] = {}
                    if cfg_file.exists():
                        existing.update(_loads(cfg_file.read_text(encoding="utf-8-sig"), {}))
                    if runtime_cfg_file.exists():
                        existing.update(_loads(runtime_cfg_file.read_text(encoding="utf-8-sig"), {}))
                    merged, filled = _merge_non_clobbering_config(mgr, existing, v1_steam)
                    stats["config_migrated"] = True
                    stats["config_filled_non_default"] = filled
                    stats["secrets_preserved"] = sorted(
                        k for k in mgr.secret_keys if str(merged.get(k) or "").strip()
                    )
                    if not dry_run:
                        _write_json(cfg_file, merged, dry_run=False)
                        _write_json(runtime_cfg_file, merged, dry_run=False)
    finally:
        if store is not None:
            store.close()
    return stats


def _backup_steam_existing(v2_root: Path, backup_dir: Path | None, astrbot_layout: bool) -> Path | None:
    db_path = _target_db_path(v2_root, "steam", astrbot_layout)
    cfg_path = _target_config_path(v2_root, "steam", astrbot_layout)
    candidates = [
        p
        for p in (db_path, db_path.parent / "steam_config.json", cfg_path)
        if p.exists() and p.is_file()
    ]
    if not candidates:
        return None
    dest = backup_dir or (v2_root / "backups" / f"pre_steam_migrate_{int(time.time())}")
    dest.mkdir(parents=True, exist_ok=True)
    for src in candidates:
        dst = dest / src.relative_to(v2_root)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    return dest


def migrate_all(
    v1_root: Path,
    v2_root: Path,
    *,
    dry_run: bool = False,
    backup_dir: Path | None = None,
    domains: tuple[str, ...] = ALL_DOMAINS,
    astrbot_layout: bool = False,
    world_supplement_only: bool = False,
    steam_supplement_only: bool = False,
    supplement_all: bool = False,
) -> dict[str, Any]:
    """Run offline v1 -> v2 migration across selected domains."""
    if not v1_root.exists():
        raise FileNotFoundError(f"v1 root directory does not exist: {v1_root}")

    if dry_run:
        backup_path = None
    elif steam_supplement_only:
        backup_path = _backup_steam_existing(v2_root, backup_dir, astrbot_layout)
    else:
        backup_path = _backup_existing(v2_root, backup_dir)
    if not dry_run:
        v2_root.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "v1_root": str(v1_root),
        "v2_root": str(v2_root),
        "dry_run": dry_run,
        "astrbot_layout": astrbot_layout,
        "world_supplement_only": world_supplement_only,
        "steam_supplement_only": steam_supplement_only,
        "supplement_all": supplement_all,
        "backup_dir": str(backup_path) if backup_path else None,
        "domains": {},
    }
    if supplement_all:
        report["domains"]["configs"] = _supplement_all_configs(v1_root, v2_root, dry_run, astrbot_layout)
        report["domains"]["world_works_schedule"] = _migrate_world_supplement(v1_root, v2_root, dry_run, astrbot_layout)
        report["domains"]["world_v4"] = _supplement_world_v4(v1_root, v2_root, dry_run, astrbot_layout)
        report["domains"]["memory_relations"] = _supplement_memory_relations(v1_root, v2_root, dry_run, astrbot_layout)
        report["domains"]["visual_governance"] = _supplement_visual_governance(v1_root, v2_root, dry_run, astrbot_layout)
        report["domains"]["steam"] = _migrate_steam(v1_root, v2_root, dry_run, astrbot_layout)
        return report

    if steam_supplement_only:
        report["domains"]["steam"] = _migrate_steam(v1_root, v2_root, dry_run, astrbot_layout)
        return report

    if world_supplement_only:
        report["domains"]["world_supplement"] = _migrate_world_supplement(v1_root, v2_root, dry_run, astrbot_layout)
        return report

    handlers = {
        "core": _migrate_core,
        "memory": _migrate_memory,
        "world": _migrate_world,
        "visual": _migrate_visual,
        "steam": _migrate_steam,
    }
    for domain in domains:
        report["domains"][domain] = handlers[domain](v1_root, v2_root, dry_run, astrbot_layout)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Standalone offline AstrBot Dynamics v1 -> v2 migrator.")
    parser.add_argument("--v1-root", type=Path, required=True, help="Root directory containing v1 data & configs")
    parser.add_argument("--v2-root", type=Path, required=True, help="Target v2 data directory")
    parser.add_argument("--dry-run", action="store_true", help="Inspect and report counts without modifying v2-root")
    parser.add_argument("--astrbot-layout", action="store_true", help="Write to plugin_data/astrbot_plugin_<name>/ and config/astrbot_plugin_<name>_config.json")
    parser.add_argument("--world-supplement-only", action="store_true", help="Safely upsert v1 written stories, carrier notes, daily schedule, body, growth, and keyframes into existing dynamics_world.db without touching live events")
    parser.add_argument("--steam-supplement-only", action="store_true", help="Safely migrate v1 steam_monitor.db (including from astrbot_plugin_dynamics_games.tar.gz) & steam_monitor config (preserving API keys) into astrbot_plugin_steam_monitor without touching other plugins")
    parser.add_argument("--supplement-all", action="store_true", help="Safely supplement live v2 DBs & configs with ALL remaining v1 config keys, World v4 residents/invitations/ecology/activity/keepsakes/avatars, Memory social relations, Visual governance, and Steam Monitor data without clobbering live v2 data")
    parser.add_argument("--backup-dir", type=Path, default=None, help="Optional custom backup directory for existing v2 files")
    parser.add_argument("--plugins", default=",".join(ALL_DOMAINS), help="Comma-separated domains: core,memory,world,visual,steam")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON report")
    args = parser.parse_args(argv)

    domains = tuple(d.strip() for d in args.plugins.split(",") if d.strip())
    for d in domains:
        if d not in ALL_DOMAINS:
            parser.error(f"Unknown domain '{d}'. Choose from {ALL_DOMAINS}.")

    report = migrate_all(
        args.v1_root,
        args.v2_root,
        dry_run=args.dry_run,
        backup_dir=args.backup_dir,
        domains=domains,
        astrbot_layout=args.astrbot_layout,
        world_supplement_only=args.world_supplement_only,
        steam_supplement_only=args.steam_supplement_only,
        supplement_all=args.supplement_all,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN" if args.dry_run else "MIGRATED"
        print(f"[{mode}] {report['v1_root']} -> {report['v2_root']} (astrbot_layout={args.astrbot_layout})")
        if report["backup_dir"]:
            print(f"  Backup saved at: {report['backup_dir']}")
        for dom, stats in report["domains"].items():
            print(f"  - {dom}: {stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
