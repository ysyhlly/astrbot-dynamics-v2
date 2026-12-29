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
import json
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager, nullcontext
from functools import partial
from pathlib import Path
from typing import Any

if not __package__ and str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.v1_common import (
    _claim,
    _dumps,
    _ensure_ledger,
    _loads,
    _normalize_persona_id,
    _open_ro,
    _safe_float,
    _safe_int,
    _tables,
    _to_epoch,
)
from tools.v1_config import (
    _merge_non_clobbering_config,
    _read_v2_runtime_config_ro,
    core_native_keys,
    read_config,
    save_core_extensions,
    save_file_overrides,
)
from tools.v1_memories import migrate_memories
from tools.v1_memory_config import _flag, memory_config_plan
from tools.v1_projects import _extract_world_works_and_notes, repair_positional_links, reuse_positional_stories
from tools.v1_worldbook import worldbook_rows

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


def _normalize_presence_knob(raw: Any, fallback_threshold: Any = None) -> str | None:
    if raw is not None:
        val = str(raw).strip().lower()
        if val == "quiet":
            return "ghost"
        if val in {"ghost", "sensible", "lively"}:
            return val
    if fallback_threshold is not None and not isinstance(fallback_threshold, bool):
        try:
            thr = float(fallback_threshold)
            return "ghost" if thr >= 75 else ("lively" if thr <= 45 else "sensible")
        except (TypeError, ValueError):
            pass
    return None


def _find_first(v1_root: Path, candidates: Iterable[str]) -> Path | None:
    for rel in candidates:
        p = v1_root / rel
        if p.exists():
            return p
    return None


def _chunks(rows: list[sqlite3.Row], size: int = BATCH_SIZE) -> Iterator[list[sqlite3.Row]]:
    for i in range(0, len(rows), size):
        yield rows[i : i + size]


def _iter_batches(cur: sqlite3.Cursor, size: int = BATCH_SIZE) -> Iterator[list[sqlite3.Row]]:
    while True:
        batch = cur.fetchmany(size)
        if not batch:
            break
        yield batch


def _existing_key_set(db_path: Path, table: str, cols: tuple[str, ...]) -> set[tuple[Any, ...]]:
    if not db_path.exists():
        return set()
    try:
        with _open_ro(db_path) as conn:
            if table not in _tables(conn):
                return set()
            col_sql = ", ".join(f'"{c}"' for c in cols)
            out: set[tuple[Any, ...]] = set()
            for batch in _iter_batches(conn.execute(f'SELECT {col_sql} FROM "{table}"')):
                for r in batch:
                    out.add(tuple(r[i] for i in range(len(cols))))
            return out
    except Exception:
        return set()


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
        "dashscope_images": "dashscope",
        "qwen": "dashscope",
        "wanx": "dashscope",
        "xai": "xai",
        "x.ai": "xai",
        "xai_images": "xai",
        "grok": "xai",
        "google": "google",
        "google_genai": "google",
        "google_gemini": "google",
        "gemini": "google",
        "gemini_image": "google",
        "imagen": "google",
        "openai": "openai",
        "openai_images": "openai",
        "openai-images": "openai",
        "openai_compatible": "openai",
        "mock": "mock",
    }
    return aliases.get(raw, raw)


def _normalize_visual_job_status(value: Any, default: str = "completed") -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return default
    mapping = {
        "completed": "completed",
        "succeeded": "completed",
        "done": "completed",
        "success": "completed",
        "finished": "completed",
        "ok": "completed",
        "queued": "queued",
        "pending": "queued",
        "accepted": "queued",
        "waiting": "queued",
        "created": "queued",
        "running": "running",
        "in_progress": "running",
        "processing": "running",
        "working": "running",
        "failed": "failed",
        "error": "failed",
        "cancelled": "failed",
        "canceled": "failed",
        "timeout": "failed",
    }
    return mapping.get(raw, "failed")


def _extract_first_api_key(obj: dict[str, Any]) -> str:
    direct = str(obj.get("api_key") or "").strip()
    if direct:
        return direct
    keys = obj.get("api_keys")
    if isinstance(keys, list):
        for k in keys:
            s = str(k or "").strip()
            if s:
                return s
    return ""


def _legacy_switch(value: Any, key: str, report: dict, *, invalid: bool = False) -> bool:
    parsed = _flag(value)
    if parsed is not None:
        return parsed
    counts = report.setdefault("invalid_switches", {})
    counts[key] = counts.get(key, 0) + 1
    return invalid


def _normalize_switches(values: dict, defaults: dict, report: dict) -> None:
    # Match the normal World and Visual importers for malformed, explicitly supplied flags.
    opt_in = {"enabled", "enable_idle_reading", "auto_collect_stickers", "enable_embedding_search", "character_check_enabled"}
    for key in values.keys() & defaults.keys():
        if isinstance(defaults[key], bool):
            values[key] = _legacy_switch(values[key], key, report, invalid=False if key in opt_in else defaults[key])


def _extract_v1_visual_provider_config(gen: dict[str, Any]) -> dict[str, str]:
    """Extract image provider/base/key/model from real v1 `provider_overrides` or legacy flat `provider_settings`."""
    gen_ps = gen.get("provider_settings") if isinstance(gen.get("provider_settings"), dict) else {}
    raw_prov = str(gen_ps.get("provider") or gen.get("provider") or "").strip()
    api_base = str(gen_ps.get("api_base") or gen.get("api_base") or "").strip()
    api_key = _extract_first_api_key(gen_ps) or _extract_first_api_key(gen)
    model = str(gen_ps.get("model") or gen.get("model") or "").strip()

    overrides = gen_ps.get("provider_overrides")
    if not isinstance(overrides, list):
        overrides = gen.get("provider_overrides")
    if isinstance(overrides, list):
        dict_entries = [e for e in overrides if isinstance(e, dict) and _flag(e.get("enabled", True))]
        chosen: dict[str, Any] | None = None
        for predicate in (
            lambda e: bool(_extract_first_api_key(e)),
            lambda e: bool(e.get("provider") or e.get("provider_id") or e.get("type") or e.get("name")),
        ):
            chosen = next((e for e in dict_entries if predicate(e)), None)
            if chosen is not None:
                break
        if chosen is not None:
            ov_prov = str(chosen.get("provider") or chosen.get("provider_id") or chosen.get("type") or chosen.get("name") or "").strip()
            ov_base = str(chosen.get("api_base") or chosen.get("base_url") or chosen.get("endpoint") or "").strip()
            ov_key = _extract_first_api_key(chosen)
            ov_model = str(chosen.get("model") or chosen.get("default_model") or "").strip()
            if ov_prov:
                raw_prov = ov_prov
            if ov_base:
                api_base = ov_base
            if ov_key:
                api_key = ov_key
            if ov_model:
                model = ov_model

    out: dict[str, str] = {}
    if raw_prov:
        out["image_provider"] = _normalize_visual_image_provider(raw_prov)
    if api_base:
        out["image_api_base"] = api_base
    if api_key:
        out["image_api_key"] = api_key
    if model:
        out["image_model"] = model
    return out


def _extract_job_output_paths(item: dict[str, Any]) -> list[str]:
    raw = item.get("output_paths")
    if not isinstance(raw, list) or not raw:
        raw = item.get("images")
    if isinstance(raw, list) and raw:
        out: list[str] = []
        for elem in raw:
            if isinstance(elem, str) and elem.strip():
                out.append(elem.strip())
            elif isinstance(elem, dict):
                p = str(elem.get("path") or elem.get("file_path") or elem.get("output_path") or elem.get("url") or "").strip()
                if p:
                    out.append(p)
        return out
    single = str(item.get("output_path") or "").strip()
    return [single] if single else []


def _supplement_all_configs(
    v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool, *, steam_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Migrate all schema-driven v1->v2 config keys across plugins without clobbering live edits/secrets."""
    from chat_dynamics.sdk import ConfigSchemaManager

    specs: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
        ("core", "chat_dynamics", (("config/astrbot_plugin_chat_dynamics_config.json", ""), ("chat_dynamics/config.json", ""))),
        (
            "world",
            "dynamics_world",
            (
                ("config/astrbot_plugin_dynamics_world_config.json", ""),
                ("dynamics_world/config.json", ""),
                ("config/astrbot_plugin_dynamics_horizons_config.json", ""),
                ("dynamics_horizons/config.json", ""),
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

    cfg_file = _target_config_path(v2_root, "memory", astrbot_layout)
    db_path = _target_db_path(v2_root, "memory", astrbot_layout)
    merged_cfg, cfg_report, _ = memory_config_plan(v1_root, cfg_file, db_path, supplement=True)
    stats: dict[str, Any] = {"memory": cfg_report}
    if cfg_report["source_files"] and merged_cfg != read_config(cfg_file):
        _write_json(cfg_file, merged_cfg, dry_run=dry_run)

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
                is_horizons = domain == "world" and "horizons" in rel
                if is_horizons:
                    hz_flat = _flatten_v1_config(raw, "")
                    hz_flat.pop("enabled", None)
                    v1_flat.update(hz_flat)
                else:
                    v1_flat.update(_flatten_v1_config(raw, pfx))
                    if pfx:
                        for k, v in _flatten_v1_config(raw, "").items():
                            if k.startswith(f"{pfx}_"):
                                v1_flat[k] = v
                if domain == "core":
                    pk = _normalize_presence_knob(v1_flat.get("presence_knob"), raw.get("reply_probability_threshold"))
                    if pk:
                        v1_flat["presence_knob"] = pk
                    if not v1_flat.get("decision_provider") and raw.get("decision_llm_provider") and raw.get("participation_backend") == "llm":
                        v1_flat["decision_provider"] = raw["decision_llm_provider"]
                elif domain == "visual":
                    memes = raw.get("memes") if isinstance(raw.get("memes"), dict) else {}
                    gen = raw.get("generation") if isinstance(raw.get("generation"), dict) else {}
                    if "steal_meme" in memes or "auto_collect" in memes:
                        v1_flat["auto_collect_stickers"] = memes.get("steal_meme", memes.get("auto_collect"))
                    prov_cfg = _extract_v1_visual_provider_config(gen)
                    if prov_cfg:
                        v1_flat.update(prov_cfg)
                    elif v1_flat.get("image_provider"):
                        v1_flat["image_provider"] = _normalize_visual_image_provider(v1_flat["image_provider"])
                elif domain == "world":
                    inject_style = raw.get("inject_style")
                    if isinstance(inject_style, dict):
                        for ik, iv in inject_style.items():
                            v1_flat[f"inject_{ik}"] = iv
                    if is_horizons:
                        if "enabled" in raw:
                            v1_flat["enable_idle_reading"] = raw["enabled"]
                        if "sessions" in raw:
                            v1_flat["horizons_sessions"] = raw["sessions"]
                        if "model_timeout" in raw:
                            v1_flat["horizons_model_timeout"] = _safe_int(raw["model_timeout"], 60)
                        if "review_mode" in raw:
                            v1_flat["horizons_review_mode"] = str(raw["review_mode"])
                        if "daily_digest_quota" in raw:
                            v1_flat["horizons_daily_read_limit"] = _safe_int(raw["daily_digest_quota"], 4)
                    else:
                        if "max_entries" in raw:
                            v1_flat["worldbook_max_entries"] = _safe_int(raw["max_entries"], 12)
                        if "max_inject_chars" in raw:
                            v1_flat["worldbook_max_chars"] = _safe_int(raw["max_inject_chars"], 6000)

        if not found_any:
            stats[domain] = {"matched_keys": 0, "filled_non_default": 0, "total_schema_keys": mgr.total_keys}
            continue

        cfg_file = _target_config_path(v2_root, domain, astrbot_layout)
        db_path = _target_db_path(v2_root, domain, astrbot_layout)
        native = read_config(cfg_file)
        overrides = _read_v2_runtime_config_ro(domain, db_path)
        switch_report = {}
        _normalize_switches(v1_flat, mgr.defaults(), switch_report)
        merged, filled = _merge_non_clobbering_config(
            mgr, native, v1_flat, overrides=overrides, mirror_steam=domain == "steam",
        )
        matched = sum(1 for k in mgr.defaults() if k in v1_flat)
        stats[domain] = {"matched_keys": matched, "filled_non_default": filled, "total_schema_keys": mgr.total_keys}
        stats[domain].update(switch_report)
        if domain == "steam" and steam_stats is not None:
            steam_stats.update(config_migrated=True, config_filled_non_default=filled,
                               secrets_preserved=sorted(k for k in mgr.secret_keys if merged.get(k)))

        if not dry_run:
            if merged != native or not cfg_file.exists():
                _write_json(cfg_file, merged, dry_run=False)
            if domain == "core":
                save_core_extensions(db_path, mgr.diff_from_base(merged))
            elif domain in {"visual", "steam"}:
                save_file_overrides(db_path, domain, overrides, mgr)
    return stats


def _reserve_backup(path: Path, *, custom: bool) -> Path:
    """Claim an exclusive location, keeping earlier attempts including partial copies intact."""
    try:
        path.mkdir(parents=True, exist_ok=False)
        return path
    except FileExistsError:
        parent = path if custom else path.parent
        prefix = "pre_migrate_" if custom else path.name + "_"
        return Path(tempfile.mkdtemp(prefix=prefix, dir=parent))


def _backup_existing(v2_root: Path, backup_dir: Path | None) -> Path | None:
    if not v2_root.exists():
        return None
    dest = backup_dir or (v2_root / "backups" / f"pre_migrate_{int(time.time())}")
    dest_resolved = dest.resolve()
    base_targets = [
        p for p in v2_root.rglob("*")
        if p.is_file()
        and (p.suffix in {".db", ".sqlite3", ".json"} or p.name.endswith((".db-wal", ".db-shm", ".sqlite3-wal", ".sqlite3-shm")))
        and "backups" not in p.relative_to(v2_root).parts
        and not p.resolve().is_relative_to(dest_resolved)
    ]
    if not base_targets:
        return None
    dest = _reserve_backup(dest, custom=backup_dir is not None)
    for src in base_targets:
        dst = dest / src.relative_to(v2_root)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    return dest


def _write_json(path: Path, payload: dict[str, Any], dry_run: bool) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_non_clobbering_json(path: Path, incoming: dict[str, Any], dry_run: bool) -> dict[str, Any]:
    """Merge incoming v1 config into existing v2 JSON without overwriting existing user values or secrets."""
    merged = {**incoming, **read_config(path)}
    _write_json(path, merged, dry_run=dry_run)
    return merged


def _existing_ledger_keys(db_path: Path) -> set[str]:
    if not db_path.exists():
        return set()
    try:
        with _open_ro(db_path) as conn:
            if "_v1_migration_ledger" not in _tables(conn):
                return set()
            return {str(r[0]) for r in conn.execute("SELECT source_key FROM _v1_migration_ledger").fetchall()}
    except Exception:
        return set()


def _migrate_core(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    from chat_dynamics.models import CoreConfig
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
    if not isinstance(raw, dict):
        return stats
    direct_keys = core_native_keys()
    migrated: dict[str, Any] = {k: raw[k] for k in direct_keys if k in raw}
    _normalize_switches(migrated, CoreConfig().to_dict(), stats)
    if not migrated.get("decision_provider") and raw.get("decision_llm_provider") and migrated.get("participation_backend") == "llm":
        migrated["decision_provider"] = raw["decision_llm_provider"]
    pk = _normalize_presence_knob(migrated.get("presence_knob"), raw.get("reply_probability_threshold"))
    if pk:
        migrated["presence_knob"] = pk
    else:
        migrated.pop("presence_knob", None)
    stats["config_migrated"] = True
    stats["config_keys"] = len(migrated)
    stats["skipped_legacy_keys"] = max(0, len(raw) - len(migrated))

    _write_non_clobbering_json(_target_config_path(v2_root, "core", astrbot_layout), migrated, dry_run=dry_run)
    if not dry_run:
        with closing(CoreSessionStore(_target_db_path(v2_root, "core", astrbot_layout))) as store:
            store.init()
            if store.get_kv("config_override", None) is None:
                store.save_config_override({"_diff_version": 2})
    return stats


def _migrate_memory(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    from dynamics_memory.store.memory_store import UnifiedMemoryStore

    stats = {
        "memories": 0, "documents": 0, "evidence": 0, "traits": 0,
        "chronicle_events": 0, "chronicle_culture": 0, "chronicle_volumes": 0,
        "chronicle_biographies": 0, "privacy_hides": 0, "unresolved_event_hides": 0,
        "skipped_duplicates": 0, "config_migrated": False,
    }
    mem_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_dynamics_memory/livingmemory.db", "plugin_data/astrbot_plugin_dynamics_memory/memory.db", "dynamics_memory/livingmemory.db", "dynamics_memory/memory.db", "livingmemory.db"))
    learn_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_dynamics_learning/learning.sqlite3", "dynamics_learning/learning.sqlite3", "learning.sqlite3"))
    chron_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_group_chronicle/history.sqlite3", "group_chronicle/history.sqlite3", "history.sqlite3"))
    chron_json = _find_first(v1_root, ("plugin_data/astrbot_plugin_group_chronicle/chronicles/chronicles.json", "group_chronicle/chronicles/chronicles.json", "chronicles.json"))

    target_db = _target_db_path(v2_root, "memory", astrbot_layout)
    cfg_file = _target_config_path(v2_root, "memory", astrbot_layout)
    merged_cfg, cfg_report, tokenizer = memory_config_plan(v1_root, cfg_file, target_db, supplement=False)
    stats["config_migrated"] = bool(cfg_report["matched_keys"])
    stats["config"] = cfg_report
    dry_ledger = _existing_ledger_keys(target_db) if dry_run else set()
    store: UnifiedMemoryStore | None = None
    if not dry_run:
        store = UnifiedMemoryStore(target_db)
        store.init()

    try:
        if mem_db:
            stats["memory_database"] = mem_db.relative_to(v1_root).as_posix()
            with _open_ro(mem_db) as src:
                migrate_memories(src, store, dry_ledger, stats, tokenizer, BATCH_SIZE)

        if learn_db:
            with _open_ro(learn_db) as src:
                tbls = _tables(src)
                if "messages" in tbls:
                    cur_src = src.execute("SELECT * FROM messages")
                    if dry_run:
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                d = dict(row)
                                if f"v1_learn_msg:{d.get('id')}" in dry_ledger:
                                    stats["skipped_duplicates"] += 1
                                elif str(d.get("text") or "").strip():
                                    stats["evidence"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                    cur_src = src.execute("SELECT * FROM entries")
                    if dry_run:
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                d = dict(row)
                                if f"v1_learn_entry:{d.get('id')}" in dry_ledger:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    stats["traits"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                from tools.v1_chronicle import migrate_history

                if store is not None:
                    with store.transaction() as dst:
                        migrate_history(src, tbls, dst, stats, dry_run=False)
                else:
                    preview = _open_ro(target_db) if target_db.exists() else closing(sqlite3.connect(":memory:"))
                    with preview as dst:
                        migrate_history(src, tbls, dst, stats, dry_run=True)
                if "culture_entries" in tbls:
                    cur_src = src.execute("SELECT * FROM culture_entries")
                    if dry_run:
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                d = dict(row)
                                if f"v1_chron_cul:{d.get('id')}" in dry_ledger:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    stats["chronicle_culture"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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

        if chron_json:
            ch_data = _loads(chron_json.read_text(encoding="utf-8-sig"), {})
            if isinstance(ch_data, dict):
                if dry_run:
                    for ckey, item in sorted(ch_data.items()):
                        if not isinstance(item, dict) or f"v1_chron_json:{ckey}" in dry_ledger:
                            stats["skipped_duplicates"] += 1
                            continue
                        if str(item.get("chronicle_text") or item.get("content") or "").strip():
                            stats["chronicle_volumes"] += 1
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

        if cfg_report["matched_keys"] and merged_cfg != read_config(cfg_file):
            _write_json(cfg_file, merged_cfg, dry_run=dry_run)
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
                                str(rdata.get("name") or rid), int(_legacy_switch(rdata.get("enabled", True), "resident", stats)),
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

    target_db = _target_db_path(v2_root, "world", astrbot_layout)
    stats["skipped_duplicates"] = 0
    specs = (
        ("residents", "world_residents", ("resident_id",), residents_rows, 0),
        ("invitations", "world_invitations", ("invitation_id",), invite_rows, 0),
        ("visitor_policies", "world_visitor_policy", ("persona_id",), policy_rows, 0),
        ("ecology", "world_ecology", ("persona_id",), ecology_rows, 0),
        ("keepsakes", "world_keepsakes", ("persona_id",), keepsake_rows, 0),
        ("activity_feed", "world_activity_feed", ("entry_id",), activity_rows, 0),
        ("avatar_models", "world_avatar_models", ("model_id",), avatar_model_rows, 0),
        ("avatar_selections", "world_avatar_selection", ("persona_id",), avatar_sel_rows, 0),
    )
    for stat_key, tbl, pk_cols, rows_list, pk_idx in specs:
        if not rows_list:
            continue
        existing_pks = _existing_key_set(target_db, tbl, pk_cols)
        seen_batch: set[tuple[Any, ...]] = set()
        for r in rows_list:
            key = (r[pk_idx],)
            if key in existing_pks or key in seen_batch:
                stats["skipped_duplicates"] += 1
            else:
                seen_batch.add(key)
                stats[stat_key] += 1
    if dry_run:
        return stats

    store = WorldSQLiteStore(target_db)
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

    target_db = _target_db_path(v2_root, "memory", astrbot_layout)
    if dry_run:
        existing_members = _existing_key_set(target_db, "social_members", ("umo", "member_id"))
        existing_rels = _existing_key_set(target_db, "social_relations", ("umo", "member_a", "member_b"))
        with _open_ro(learn_db) as src:
            tbls = _tables(src)
            if "users" in tbls:
                for batch in _iter_batches(src.execute("SELECT * FROM users")):
                    for row in batch:
                        d = dict(row)
                        umo = str(d.get("group_id") or "").strip()
                        mid = str(d.get("user_id") or "").strip()
                        if not umo or not mid:
                            continue
                        key = (umo, mid)
                        if key in existing_members:
                            stats["skipped_duplicates"] += 1
                        else:
                            existing_members.add(key)
                            stats["social_members"] += 1
            if "relations" in tbls:
                for batch in _iter_batches(src.execute("SELECT * FROM relations")):
                    for row in batch:
                        d = dict(row)
                        umo = str(d.get("group_id") or "").strip()
                        raw_a = str(d.get("a") or "").strip()
                        raw_b = str(d.get("b") or "").strip()
                        if not umo or not raw_a or not raw_b or raw_a == raw_b:
                            continue
                        ma, mb = (raw_a, raw_b) if raw_a <= raw_b else (raw_b, raw_a)
                        rkey = (umo, ma, mb)
                        if rkey in existing_rels:
                            stats["skipped_duplicates"] += 1
                        else:
                            existing_rels.add(rkey)
                            stats["social_relations"] += 1
        return stats

    store = UnifiedMemoryStore(target_db)
    store.init()
    try:
        with _open_ro(learn_db) as src:
            tbls = _tables(src)
            if "users" in tbls:
                for batch in _iter_batches(src.execute("SELECT * FROM users")):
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

            if "relations" in tbls:
                for batch in _iter_batches(src.execute("SELECT * FROM relations")):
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
    from visual_media.store.governance_store import BUILTIN_TEMPLATES, GovernanceStore
    from visual_media.store.visual_store import VisualStore

    stats = {"templates_seeded": 0, "quota_rules_migrated": 0}
    v_cfg = _find_first(v1_root, ("config/astrbot_plugin_visual_media_config.json", "visual_media/config.json"))
    daily_limit = 0
    if v_cfg:
        vc = _loads(v_cfg.read_text(encoding="utf-8-sig"), {})
        media = vc.get("media") if isinstance(vc.get("media"), dict) else {}
        daily_limit = _safe_int(media.get("make_meme_daily_limit"), 0)
    target_db = _target_db_path(v2_root, "visual", astrbot_layout)
    templates = _existing_key_set(target_db, "prompt_templates", ("template_id",))
    stats["templates_seeded"] = sum((t["template_id"],) not in templates for t in BUILTIN_TEMPLATES)
    if dry_run:
        if daily_limit > 0:
            existing_rules = _existing_key_set(target_db, "quota_rules", ("rule_id",))
            stats["quota_rules_migrated"] = 0 if ("v1_global_daily",) in existing_rules else 1
        return stats

    store = VisualStore(target_db)
    store.init()
    try:
        gov = GovernanceStore(store)
        gov.ensure_tables()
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


def _is_empty_clock_val(val: Any) -> bool:
    return val is None or val == "" or val == [] or val == {}


def _merge_carrier_notes_v2_wins(existing_notes: Any, incoming_notes: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
    """Union carrier_notes by id preserving existing v2 entries; returns (merged, added_count, skipped_count)."""
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    if isinstance(existing_notes, list):
        for item in existing_notes:
            if isinstance(item, dict):
                nid = str(item.get("id") or "")
                if nid:
                    seen_ids.add(nid)
                merged.append(item)
    added = 0
    skipped = 0
    for note in incoming_notes:
        nid = str(note.get("id") or "")
        if nid and nid in seen_ids:
            skipped += 1
            continue
        if nid:
            seen_ids.add(nid)
        merged.append(note)
        added += 1
    return merged, added, skipped


def _merge_clock_bundle_v2_wins(existing: dict[str, Any], bundle: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Merge v1 schedule/body/growth/keyframes bundle into v2 persona_clock ONLY for missing/empty v2 fields."""
    merged = dict(existing)
    changed = False
    for key, val in bundle.items():
        if _is_empty_clock_val(merged.get(key)) and not _is_empty_clock_val(val):
            merged[key] = val
            changed = True
    return merged, changed


def _migrate_world_supplement(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    """Idempotently supplement an existing v2 dynamics_world.db with v1 stories, carrier notes, schedule, body, and keyframes."""
    from dynamics_world.models import PersonaClockState
    from dynamics_world.store.world_store import WorldSQLiteStore

    stats = {
        "written_stories": 0, "commitments_tagged": 0, "carrier_notes": 0, "repaired_project_links": 0,
        "clocks_enriched": 0, "daily_plan_items": 0, "agenda_items": 0, "timeline_keyframes": 0,
        "skipped_duplicates": 0,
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
                    projs, notes = _extract_world_works_and_notes(st, pid, source_identity=str(row["identity"]))
                    stories_by_pid.setdefault(pid, []).extend(projs)
                    notes_by_pid.setdefault(pid, []).extend(notes)

        target_db = _target_db_path(v2_root, "world", astrbot_layout)
        legacy_owners = reuse_positional_stories(target_db, stories_by_pid, notes_by_pid)
        if dry_run:
            existing_projs = _existing_key_set(target_db, "creative_projects", ("project_id",))
            seen_projs: set[str] = set()
            for projs in stories_by_pid.values():
                for proj in projs:
                    pid_val = str(proj["project_id"])
                    if (pid_val,) in existing_projs or pid_val in seen_projs:
                        stats["skipped_duplicates"] += 1
                    else:
                        seen_projs.add(pid_val)
                        stats["written_stories"] += 1

            existing_scenes: dict[str, dict[str, Any]] = {}
            existing_clocks: dict[str, dict[str, Any]] = {}
            if target_db.exists():
                try:
                    with _open_ro(target_db) as v2_conn:
                        v2_tbls = _tables(v2_conn)
                        if "creative_projects" in v2_tbls:
                            for crow in v2_conn.execute("SELECT project_id, project_json FROM creative_projects WHERE project_id LIKE 'cmt_%'").fetchall():
                                pjson = _loads(crow["project_json"], {})
                                if isinstance(pjson, dict) and pjson.get("kind") != "commitment":
                                    stats["commitments_tagged"] += 1
                        if "room_scenes" in v2_tbls:
                            for srow in v2_conn.execute("SELECT persona_id, scene_json FROM room_scenes").fetchall():
                                existing_scenes[str(srow["persona_id"])] = _loads(srow["scene_json"], {})
                        if "persona_clock" in v2_tbls:
                            for crow in v2_conn.execute("SELECT persona_id, state_json FROM persona_clock").fetchall():
                                existing_clocks[str(crow["persona_id"])] = _loads(crow["state_json"], {})
                except Exception:
                    pass

            for pid, notes in notes_by_pid.items():
                if not notes:
                    continue
                sdoc = existing_scenes.get(pid, {})
                merged_notes, added_n, skipped_n = _merge_carrier_notes_v2_wins(sdoc.get("carrier_notes"), notes)
                stats["repaired_project_links"] += repair_positional_links(merged_notes, notes, pid, legacy_owners)
                stats["carrier_notes"] += added_n
                stats["skipped_duplicates"] += skipped_n

            for pid, bundle in schedule_bundles.items():
                if not bundle:
                    continue
                existing = existing_clocks.get(pid) or PersonaClockState(persona_id=pid).to_dict()
                _, changed = _merge_clock_bundle_v2_wins(existing, bundle)
                if changed or pid not in existing_clocks:
                    stats["clocks_enriched"] += 1
                    if _is_empty_clock_val(existing.get("daily_plan")):
                        stats["daily_plan_items"] += len(bundle.get("daily_plan") or [])
                    if _is_empty_clock_val(existing.get("agenda")):
                        stats["agenda_items"] += len(bundle.get("agenda") or [])
                    if _is_empty_clock_val(existing.get("timeline_keyframes")):
                        stats["timeline_keyframes"] += len(bundle.get("timeline_keyframes") or [])
                else:
                    stats["skipped_duplicates"] += 1
            return stats

        store = WorldSQLiteStore(target_db)
        try:
            with store.transaction() as dst:
                # 1. Insert missing v1 stories into creative_projects (never clobbering live v2 projects)
                for projs in stories_by_pid.values():
                    for proj in projs:
                        cur = dst.execute(
                            """
                            INSERT OR IGNORE INTO creative_projects(project_id, persona_id, title, status, stage, project_json, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                proj["project_id"], proj["persona_id"], proj["title"],
                                proj["status"], proj["stage"], _dumps(proj), proj["updated_at"],
                            ),
                        )
                        if cur.rowcount > 0:
                            stats["written_stories"] += 1
                        else:
                            stats["skipped_duplicates"] += 1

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

                # 3. Union carrier_notes by id into existing room_scenes preserving live v2 entries
                for pid, notes in notes_by_pid.items():
                    if not notes:
                        continue
                    srow = dst.execute("SELECT revision, scene_json FROM room_scenes WHERE persona_id = ?", (pid,)).fetchone()
                    if srow:
                        sdoc = _loads(srow["scene_json"], {})
                        if isinstance(sdoc, dict):
                            merged_notes, added_n, skipped_n = _merge_carrier_notes_v2_wins(sdoc.get("carrier_notes"), notes)
                            repaired = repair_positional_links(merged_notes, notes, pid, legacy_owners)
                            stats["repaired_project_links"] += repaired
                            stats["carrier_notes"] += added_n
                            stats["skipped_duplicates"] += skipped_n
                            if added_n > 0 or repaired or not isinstance(sdoc.get("carrier_notes"), list):
                                sdoc["carrier_notes"] = merged_notes
                                dst.execute(
                                    "UPDATE room_scenes SET scene_json = ?, updated_at = ? WHERE persona_id = ?",
                                    (_dumps(sdoc), time.time(), pid),
                                )
                    else:
                        merged_notes, added_n, skipped_n = _merge_carrier_notes_v2_wins(None, notes)
                        stats["carrier_notes"] += added_n
                        stats["skipped_duplicates"] += skipped_n
                        sdoc = {"persona_id": pid, "revision": 1, "cabin_style": "cottage", "current_room": "study", "rooms": {}, "carrying": [], "keepsakes": [], "carrier_notes": merged_notes, "updated_at": time.time()}
                        dst.execute(
                            "INSERT OR IGNORE INTO room_scenes(persona_id, revision, scene_json, updated_at) VALUES (?, 1, ?, ?)",
                            (pid, _dumps(sdoc), time.time()),
                        )

                # 4. Fill only missing/empty schedule, body, growth, subjective_state, keyframes into persona_clock (v2 wins)
                for pid, bundle in schedule_bundles.items():
                    if not bundle:
                        continue
                    crow = dst.execute("SELECT state_json FROM persona_clock WHERE persona_id = ?", (pid,)).fetchone()
                    existing = _loads(crow["state_json"], {}) if crow else PersonaClockState(persona_id=pid).to_dict()
                    if not isinstance(existing, dict):
                        existing = PersonaClockState(persona_id=pid).to_dict()
                    merged, changed = _merge_clock_bundle_v2_wins(existing, bundle)
                    if crow is None or changed:
                        stats["clocks_enriched"] += 1
                        if _is_empty_clock_val(existing.get("daily_plan")):
                            stats["daily_plan_items"] += len(bundle.get("daily_plan") or [])
                        if _is_empty_clock_val(existing.get("agenda")):
                            stats["agenda_items"] += len(bundle.get("agenda") or [])
                        if _is_empty_clock_val(existing.get("timeline_keyframes")):
                            stats["timeline_keyframes"] += len(bundle.get("timeline_keyframes") or [])
                        dst.execute(
                            """
                            INSERT INTO persona_clock(persona_id, state_json, updated_at) VALUES (?, ?, ?)
                            ON CONFLICT(persona_id) DO UPDATE SET state_json = excluded.state_json
                            """,
                            (pid, _dumps(merged), float(merged.get("updated_at") or time.time())),
                        )
                    else:
                        stats["skipped_duplicates"] += 1
        finally:
            store.close()
    return stats


def _prepare_worldbooks(v1_root: Path) -> tuple[list[tuple], list[tuple]]:
    path = _resolve_v1_worldbook_json(v1_root)
    return worldbook_rows(path) if path else ([], [])


def _migrate_world(
    v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool, *,
    prepared_books: tuple[list[tuple], list[tuple]] | None = None,
) -> dict[str, Any]:
    from dynamics_world.models import PersonaClockState
    from dynamics_world.store.world_store import WorldSQLiteStore

    stats = {
        "persona_clocks": 0, "life_events": 0, "diary_events": 0, "outreach_intents": 0, "creative_projects": 0,
        "worldbooks": 0, "character_cards": 0, "world_maps": 0, "weather_cache": 0, "room_scenes": 0,
        "unmatched_weather_snapshots": 0,
        "horizon_sources": 0, "horizon_books": 0, "horizon_candidates": 0,
        "reading_notes": 0, "staged_interests": 0, "discussion_topics": 0,
        "skipped_duplicates": 0, "config_migrated": False,
    }
    world_db = _resolve_v1_world_db(v1_root)
    hz_db = _find_first(v1_root, ("plugin_data/astrbot_plugin_dynamics_horizons/horizons.sqlite3", "dynamics_horizons/horizons.sqlite3", "horizons.sqlite3"))

    target_db = _target_db_path(v2_root, "world", astrbot_layout)
    books, cards = _prepare_worldbooks(v1_root) if prepared_books is None else prepared_books
    store: WorldSQLiteStore | None = None
    if not dry_run:
        store = WorldSQLiteStore(target_db)

    try:
        # Both modes validate the same rows and use the resolved model IDs.
        for table, columns, rows in (
            ("worldbooks", "book_id, name, enabled, book_json, updated_at", books),
            ("character_cards", "card_id, persona_id, name, card_json, updated_at", cards),
        ):
            if not rows:
                continue
            keys = _existing_key_set(target_db, table, (columns.split(",")[0],))
            with store.transaction() if store is not None else nullcontext() as dst:
                for values in rows:
                    if (values[0],) in keys:
                        stats["skipped_duplicates"] += 1
                        continue
                    if dst is not None:
                        dst.execute(f"INSERT INTO {table}({columns}) VALUES (?, ?, ?, ?, ?)", values)
                    keys.add((values[0],))
                    stats[table] += 1

        # 2. Narrative SQLite (lives, events, diary, intents, maps, weather, scenes/keepsakes)
        if world_db:
            with _open_ro(world_db) as src:
                tbls = _tables(src)
                if "lives" in tbls:
                    cur_src = src.execute("SELECT * FROM lives")
                    if dry_run:
                        existing_clocks = _existing_key_set(target_db, "persona_clock", ("persona_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                pid = _normalize_persona_id(dict(row).get("identity"))
                                if (pid,) in existing_clocks:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_clocks.add((pid,))
                                    stats["persona_clocks"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
                            with store.transaction() as dst:
                                for row in batch:
                                    d = dict(row)
                                    pid = _normalize_persona_id(d.get("identity"))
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
                    cur_src = src.execute("SELECT * FROM events")
                    if dry_run:
                        existing_evs = _existing_key_set(target_db, "life_events", ("event_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                eid = str(dict(row).get("event_id"))
                                if (eid,) in existing_evs:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_evs.add((eid,))
                                    stats["life_events"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                    cur_src = src.execute("SELECT * FROM diary")
                    if dry_run:
                        existing_evs = _existing_key_set(target_db, "life_events", ("event_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                d = dict(row)
                                if not str(d.get("text") or "").strip():
                                    continue
                                eid = f"diary_{d.get('entry_id')}"
                                if (eid,) in existing_evs:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_evs.add((eid,))
                                    stats["diary_events"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                    cur_src = src.execute("SELECT * FROM intents")
                    if dry_run:
                        existing_intents = _existing_key_set(target_db, "outreach_intents", ("intent_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                iid = str(dict(row).get("intent_id"))
                                if (iid,) in existing_intents:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_intents.add((iid,))
                                    stats["outreach_intents"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                    cur_src = src.execute("SELECT * FROM commitments")
                    if dry_run:
                        existing_projs = _existing_key_set(target_db, "creative_projects", ("project_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                cid = str(dict(row).get("commitment_id"))
                                if (cid,) in existing_projs:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_projs.add((cid,))
                                    stats["creative_projects"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
                            with store.transaction() as dst:
                                for row in batch:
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
                        existing_maps = _existing_key_set(target_db, "world_maps", ("persona_id",))
                        for row in rows:
                            pid = _normalize_persona_id(dict(row).get("identity"))
                            if (pid,) in existing_maps:
                                stats["skipped_duplicates"] += 1
                            else:
                                existing_maps.add((pid,))
                                stats["world_maps"] += 1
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
                    from tools.v1_weather import weather_rows

                    records = weather_rows(src, tbls, stats)
                    existing_weather = _existing_key_set(target_db, "weather_cache", ("persona_id",))
                    with store.transaction() if store is not None else nullcontext() as dst:
                        for record in records:
                            if (record[0],) in existing_weather:
                                stats["skipped_duplicates"] += 1
                                continue
                            if dst is not None:
                                dst.execute(
                                    "INSERT INTO weather_cache(persona_id,settings_json,snapshot_json,updated_at) VALUES (?,?,?,?)",
                                    record,
                                )
                            stats["weather_cache"] += 1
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
                    pids = {_normalize_persona_id(r["identity"]) for r in scene_rows} | set(keepsakes_by_pid)
                    if dry_run:
                        existing_scenes = _existing_key_set(target_db, "room_scenes", ("persona_id",))
                        for spid in sorted(pids):
                            if (spid,) in existing_scenes:
                                stats["skipped_duplicates"] += 1
                            else:
                                stats["room_scenes"] += 1
                    else:
                        assert store is not None
                        with store.transaction() as dst:
                            for spid in sorted(pids):
                                scene = next((dict(r) for r in scene_rows if _normalize_persona_id(r["identity"]) == spid), {})
                                raw_scene = _loads(scene.get("state"), {})
                                rev = _safe_int(scene.get("revision") or 1, 1)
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
                    cur_src = src.execute("SELECT * FROM sources")
                    if dry_run:
                        existing_src = _existing_key_set(target_db, "horizon_sources", ("source_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                sid = str(dict(row).get("source_id"))
                                if (sid,) in existing_src:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_src.add((sid,))
                                    stats["horizon_sources"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                                            int(_legacy_switch(d.get("enabled") if d.get("enabled") is not None else 1, "source", stats)),
                                            _to_epoch(d.get("cooldown_until"), 0.0),
                                            _to_epoch(d.get("last_poll_at"), 0.0),
                                            str(d.get("last_error") or ""),
                                            _to_epoch(d.get("created_at")),
                                        ),
                                    )
                                    stats["horizon_sources" if cur.rowcount > 0 else "skipped_duplicates"] += 1
                if "books" in tbls:
                    cur_src = src.execute("SELECT * FROM books")
                    if dry_run:
                        existing_books = _existing_key_set(target_db, "horizon_books", ("book_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                bid = str(dict(row).get("book_id"))
                                if (bid,) in existing_books:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_books.add((bid,))
                                    stats["horizon_books"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                    cur_src = src.execute("SELECT * FROM candidate_items")
                    if dry_run:
                        existing_cands = _existing_key_set(target_db, "horizon_candidates", ("candidate_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                cid = str(dict(row).get("candidate_id"))
                                if (cid,) in existing_cands:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_cands.add((cid,))
                                    stats["horizon_candidates"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                    cur_src = src.execute("SELECT * FROM reading_logs")
                    if dry_run:
                        existing_notes = _existing_key_set(target_db, "reading_notes", ("note_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                nid = str(dict(row).get("log_id"))
                                if (nid,) in existing_notes:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_notes.add((nid,))
                                    stats["reading_notes"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                    cur_src = src.execute("SELECT * FROM staged_interests")
                    if dry_run:
                        existing_ints = _existing_key_set(target_db, "staged_interests", ("interest_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                iid = str(dict(row).get("interest_id"))
                                if (iid,) in existing_ints:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_ints.add((iid,))
                                    stats["staged_interests"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                    cur_src = src.execute("SELECT * FROM discussion_questions")
                    if dry_run:
                        existing_topics = _existing_key_set(target_db, "discussion_topics", ("topic_id",))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                tid = str(dict(row).get("question_id"))
                                if (tid,) in existing_topics:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_topics.add((tid,))
                                    stats["discussion_topics"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                merged["enabled"] = _legacy_switch(wc["enabled"], "enabled", stats)
            if "max_entries" in wc:
                merged["worldbook_max_entries"] = _safe_int(wc["max_entries"], 12)
            if "max_inject_chars" in wc:
                merged["worldbook_max_chars"] = _safe_int(wc["max_inject_chars"], 6000)
            if isinstance(wc.get("inject_style"), dict):
                for ik, iv in wc["inject_style"].items():
                    merged[f"inject_{ik}"] = iv
        if h_cfg:
            hc = _loads(h_cfg.read_text(encoding="utf-8-sig"), {})
            if "enabled" in hc:
                merged["enable_idle_reading"] = _legacy_switch(hc["enabled"], "enable_idle_reading", stats)
            if "sessions" in hc:
                merged["horizons_sessions"] = hc["sessions"]
            if "model_timeout" in hc:
                merged["horizons_model_timeout"] = _safe_int(hc["model_timeout"], 60)
            if "review_mode" in hc:
                merged["horizons_review_mode"] = str(hc["review_mode"])
            if "daily_digest_quota" in hc:
                merged["horizons_daily_read_limit"] = _safe_int(hc["daily_digest_quota"], 4)
            if "interest_half_life_days" in hc:
                merged["interest_half_life_days"] = _safe_float(hc["interest_half_life_days"], 6.0)
            if isinstance(hc.get("inject_style"), dict):
                for ik, iv in hc["inject_style"].items():
                    merged[f"inject_{ik}"] = iv
        if merged:
            stats["config_migrated"] = True
            _write_non_clobbering_json(_target_config_path(v2_root, "world", astrbot_layout), merged, dry_run=dry_run)
    finally:
        if store is not None:
            store.close()
    # Always supplement with resolved written stories, carrier notes, schedule, body, growth, and keyframes
    sup = _migrate_world_supplement(v1_root, v2_root, dry_run, astrbot_layout)
    sup_skipped = int(sup.pop("skipped_duplicates", 0))
    stats.update(sup)
    stats["skipped_duplicates"] += sup_skipped
    return stats


def _migrate_visual(v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool) -> dict[str, Any]:
    from tools.v1_stickers import StickerImport
    from visual_media.store.visual_store import VisualStore

    stats = {
        "stickers": 0, "sticker_files_copied": 0, "sticker_files_missing": 0, "sticker_paths_repaired": 0,
        "characters": 0, "preferences": 0, "jobs": 0, "skipped_duplicates": 0, "config_migrated": False,
    }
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

    target_db = _target_db_path(v2_root, "visual", astrbot_layout)
    store: VisualStore | None = None
    if not dry_run:
        store = VisualStore(target_db)
        store.init()

    try:
        if emoji_db:
            stickers = StickerImport(v1_root, emoji_db, target_db, stats)
            with _open_ro(emoji_db) as src:
                tbls = _tables(src)
                tags_by_path: dict[str, list[str]] = {}
                scenes_by_path: dict[str, list[str]] = {}
                if "emoji_tag" in tbls:
                    for batch in _iter_batches(src.execute("SELECT path, tag FROM emoji_tag")):
                        for r in batch:
                            tags_by_path.setdefault(r["path"], []).append(r["tag"])
                if "emoji_scene" in tbls:
                    for batch in _iter_batches(src.execute("SELECT path, scene FROM emoji_scene")):
                        for r in batch:
                            scenes_by_path.setdefault(r["path"], []).append(r["scene"])
                if "emoji" in tbls:
                    for batch in _iter_batches(src.execute("SELECT * FROM emoji")):
                        with stickers.batch(store) as dst:
                            for row in batch:
                                path = row["path"]
                                stickers.import_row(dst, dict(row), tags_by_path.get(path, []), scenes_by_path.get(path, []))

        dry_chars = _existing_key_set(target_db, "character_profiles", ("key",)) if dry_run else set()
        if lib_db:
            with _open_ro(lib_db) as src:
                if "profiles" in _tables(src):
                    cur_src = src.execute("SELECT * FROM profiles")
                    if dry_run:
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                key = (str(dict(row).get("key")),)
                                if key in dry_chars:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    dry_chars.add(key)
                                    stats["characters"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                                            int(_legacy_switch(data.get("isolate_references", False), "isolate_references", stats, invalid=True)),
                                            time.time(),
                                        ),
                                    )
                                    stats["characters" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        if beh_db:
            with _open_ro(beh_db) as src:
                tbls = _tables(src)
                if "preferences" in tbls:
                    cur_src = src.execute("SELECT * FROM preferences")
                    if dry_run:
                        existing_prefs = _existing_key_set(target_db, "media_preferences", ("scope_key", "persona_id"))
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                d = dict(row)
                                pkey = (str(d.get("scope") or "default"), str(d.get("member") or ""))
                                if pkey in existing_prefs:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    existing_prefs.add(pkey)
                                    stats["preferences"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                                            int(_legacy_switch(data.get("allow_stickers", True), "allow_stickers", stats)),
                                            int(_legacy_switch(data.get("allow_generation", True), "allow_generation", stats)),
                                            int(_legacy_switch(data.get("auto_collect", False), "auto_collect", stats)),
                                            float(data.get("cooldown_seconds") or 120.0),
                                            str(data.get("preferred_character") or ""),
                                            _to_epoch(d.get("updated")),
                                        ),
                                    )
                                    stats["preferences" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        dry_jobs = _existing_key_set(target_db, "generation_jobs", ("job_id",)) if dry_run else set()
        if jobs_db:
            with _open_ro(jobs_db) as src:
                if "jobs" in _tables(src):
                    cur_src = src.execute("SELECT * FROM jobs")
                    if dry_run:
                        for batch in _iter_batches(cur_src):
                            for row in batch:
                                jkey = (str(dict(row).get("job_id")),)
                                if jkey in dry_jobs:
                                    stats["skipped_duplicates"] += 1
                                else:
                                    dry_jobs.add(jkey)
                                    stats["jobs"] += 1
                    else:
                        assert store is not None
                        for batch in _iter_batches(cur_src):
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
                                            _normalize_visual_job_status(d.get("state") or "completed"),
                                            str(req.get("prompt") or ""),
                                            _dumps(_extract_job_output_paths(res)),
                                            str(d.get("error_message") or ""),
                                            _to_epoch(d.get("created_at")),
                                            _to_epoch(d.get("updated_at")),
                                        ),
                                    )
                                    stats["jobs" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        char_info_path = _find_first(v1_root, ("plugin_data/astrbot_plugin_visual_media/memes/character_info.json", "visual_media/memes/character_info.json"))
        if char_info_path:
            cinfo = _loads(char_info_path.read_text(encoding="utf-8-sig"), {})
            if isinstance(cinfo, dict):
                if dry_run:
                    for ckey, cval in cinfo.items():
                        if not isinstance(cval, dict):
                            continue
                        key = (str(ckey),)
                        if key in dry_chars:
                            stats["skipped_duplicates"] += 1
                        else:
                            dry_chars.add(key)
                            stats["characters"] += 1
                else:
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
            gh = _loads(gen_hist_path.read_text(encoding="utf-8-sig"), None)
            if isinstance(gh, list):
                entries = gh
            elif isinstance(gh, dict):
                entries = gh.get("jobs") or gh.get("items") or gh.get("records") or gh.get("history") or []
            else:
                entries = []
            if isinstance(entries, list):
                if dry_run:
                    for idx, item in enumerate(entries):
                        if not isinstance(item, dict):
                            continue
                        jid = str(item.get("job_id") or item.get("id") or f"v1_hist_{idx}")
                        if (jid,) in dry_jobs:
                            stats["skipped_duplicates"] += 1
                        else:
                            dry_jobs.add((jid,))
                            stats["jobs"] += 1
                else:
                    assert store is not None
                    with store.transaction() as dst:
                        for idx, item in enumerate(entries):
                            if not isinstance(item, dict):
                                continue
                            jid = str(item.get("job_id") or item.get("id") or f"v1_hist_{idx}")
                            ts = _to_epoch(item.get("created_at") or item.get("timestamp"))
                            outs = _extract_job_output_paths(item)
                            status_val = _normalize_visual_job_status(item.get("status") or item.get("state") or "completed")
                            cur = dst.execute(
                                "INSERT OR IGNORE INTO generation_jobs(job_id, mode, status, prompt, output_paths_json, error, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                (jid, str(item.get("mode") or "generate"), status_val, str(item.get("prompt") or ""), _dumps(outs), str(item.get("error") or item.get("error_message") or ""), ts, ts),
                            )
                            stats["jobs" if cur.rowcount > 0 else "skipped_duplicates"] += 1

        v_cfg = _find_first(v1_root, ("config/astrbot_plugin_visual_media_config.json", "visual_media/config.json"))
        if v_cfg:
            vc = _loads(v_cfg.read_text(encoding="utf-8-sig"), {})
            memes = vc.get("memes") if isinstance(vc.get("memes"), dict) else {}
            gen = vc.get("generation") if isinstance(vc.get("generation"), dict) else {}
            media = vc.get("media") if isinstance(vc.get("media"), dict) else {}
            prov_cfg = _extract_v1_visual_provider_config(gen)
            flat: dict[str, Any] = {
                "auto_collect_stickers": _legacy_switch(memes.get("steal_meme", memes.get("auto_collect", False)), "auto_collect_stickers", stats),
                "default_sticker_frequency": str(media.get("default_frequency", "auto")),
                "enable_embedding_search": _legacy_switch(memes.get("enable_embedding_search", True), "enable_embedding_search", stats),
                "embedding_provider_id": str(memes.get("embedding_provider_id", "")),
                "image_provider": prov_cfg.get("image_provider", "google"),
                "image_api_base": prov_cfg.get("image_api_base", ""),
                "image_api_key": prov_cfg.get("image_api_key", ""),
                "image_model": prov_cfg.get("image_model", ""),
                "character_check_enabled": _legacy_switch(media.get("character_check_enabled", gen.get("character_check_enabled", True)), "character_check_enabled", stats),
            }
            stats["config_migrated"] = True
            _write_non_clobbering_json(_target_config_path(v2_root, "visual", astrbot_layout), flat, dry_run=dry_run)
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
            all_members = tf.getmembers()
            members = [m for m in all_members if m.isfile() and Path(m.name).name == "steam_monitor.db"]
            if not members:
                yield None
                return
            db_member = members[0]
            extracted_fh = tf.extractfile(db_member)
            if extracted_fh is None:
                yield None
                return
            out_path = Path(tmp) / "steam_monitor.db"
            out_path.write_bytes(extracted_fh.read())
            # Also extract sibling SQLite WAL/SHM files so uncommitted transactions are not lost.
            db_parent = Path(db_member.name).parent
            for suffix in ("-wal", "-shm"):
                sib_name = f"steam_monitor.db{suffix}"
                for m in all_members:
                    if m.isfile() and Path(m.name).name == sib_name and Path(m.name).parent == db_parent:
                        sib_fh = tf.extractfile(m)
                        if sib_fh is not None:
                            (Path(tmp) / sib_name).write_bytes(sib_fh.read())
                        break
            yield out_path


def _steam_aliases(staged: sqlite3.Connection, existing: set[str]) -> dict[str, str]:
    from steam_monitor.store.group_keys import group_aliases

    groups = dict.fromkeys(existing, "")
    for table, key in (("group_players", "group_id"), ("push_routes", "target_group_id")):
        for (gid,) in staged.execute(f'SELECT DISTINCT {key} FROM "{table}"'):
            groups[gid] = ""
    groups.update(staged.execute("SELECT group_id, notify_session FROM group_settings"))
    return group_aliases(groups.items())


def _stage_steam_groups(
    src: sqlite3.Connection, staged: sqlite3.Connection, existing: set[str],
    table_specs: tuple[tuple[str, tuple[str, ...]], ...],
) -> dict[str, int]:
    """Fold aliases before INSERT OR IGNORE, so only the destination has priority."""
    from steam_monitor.store.group_keys import merge_member_groups
    from steam_monitor.store.schema import STEAM_SCHEMA_SQL

    staged.row_factory = sqlite3.Row
    staged.executescript(STEAM_SCHEMA_SQL)
    counts = {}
    for table, fields in table_specs:
        if table not in {"group_settings", "group_players", "push_routes", "kv_meta"}:
            continue
        available = {row[1] for row in src.execute(f'PRAGMA table_info("{table}")')}
        columns = [name for name in fields if name in available]
        if not columns:
            continue
        names = ", ".join(columns)
        placeholders = ", ".join("?" for _ in columns)
        counts[table] = 0
        for batch in _iter_batches(src.execute(f'SELECT {names} FROM "{table}"')):
            staged.executemany(f'INSERT OR IGNORE INTO "{table}"({names}) VALUES ({placeholders})', batch)
            counts[table] += len(batch)
    merge_member_groups(staged, aliases=_steam_aliases(staged, existing))
    return {table: n - staged.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table, n in counts.items()}


def _steam_existing_groups(db_path: Path, table_specs, pk_columns) -> tuple[set[str], dict[str, set[tuple]]]:
    """Preview startup consolidation without opening the actual target for writes."""
    groups: set[str] = set()
    keys: dict[str, set[tuple]] = {}
    if db_path.exists():
        with _open_ro(db_path) as target, closing(sqlite3.connect(":memory:")) as staged:
            tables = _stage_steam_groups(target, staged, set(), table_specs)
            for table in tables:
                columns = pk_columns[table]
                projection = ", ".join(columns)
                keys[table] = {tuple(row) for row in staged.execute(f'SELECT {projection} FROM "{table}"')}
                if table != "kv_meta":
                    index = columns.index("target_group_id" if table == "push_routes" else "group_id")
                    groups.update(row[index] for row in keys[table])
    return groups, keys


def _migrate_steam(
    v1_root: Path, v2_root: Path, dry_run: bool, astrbot_layout: bool, *, config_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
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

    table_pk_cols: dict[str, tuple[str, ...]] = {
        "kv_meta": ("key",),
        "group_settings": ("group_id",),
        "group_players": ("group_id", "steam_id"),
        "push_routes": ("steam_id", "target_group_id"),
        "player_bindings": ("steam_id",),
        "active_sessions": ("steam_id",),
        "play_sessions": ("steam_id", "game_id", "started_at", "ended_at"),
        "legacy_daily_playtime": ("day_key", "steam_id", "game_id"),
        "game_cache": ("game_id",),
        "achievement_events": ("steam_id", "game_id", "apiname"),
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
                with _open_ro(src_db) as src, closing(sqlite3.connect(":memory:")) as staged:
                    existing_tables = _tables(src)
                    groups, existing = _steam_existing_groups(db_path, table_specs, table_pk_cols)
                    folded = _stage_steam_groups(src, staged, groups, table_specs)
                    stats["skipped_duplicates"] += sum(folded.values())
                    for table, target_cols in table_specs:
                        if table not in existing_tables:
                            continue
                        rows_db = staged if table in folded else src
                        src_cols = {r["name"] for r in rows_db.execute(f'PRAGMA table_info("{table}")').fetchall()}
                        cols = [c for c in target_cols if c in src_cols]
                        if not cols:
                            continue
                        col_sql = ", ".join(cols)
                        cur_src = rows_db.execute(f'SELECT {col_sql} FROM "{table}"')
                        if dry_run:
                            pk_cols = table_pk_cols.get(table)
                            if pk_cols and all(c in cols for c in pk_cols):
                                existing_pks = existing.get(table)
                                if existing_pks is None:
                                    existing_pks = _existing_key_set(db_path, table, pk_cols)
                                for batch in _iter_batches(cur_src):
                                    for row in batch:
                                        key = tuple(row[col] for col in pk_cols)
                                        if key in existing_pks:
                                            stats["skipped_duplicates"] += 1
                                        else:
                                            existing_pks.add(key)
                                            stats[table] += 1
                            else:
                                for batch in _iter_batches(cur_src):
                                    stats[table] += len(batch)
                            continue
                        assert store is not None
                        placeholders = ", ".join("?" for _ in cols)
                        insert_sql = f'INSERT OR IGNORE INTO "{table}"({col_sql}) VALUES ({placeholders})'
                        for batch in _iter_batches(cur_src):
                            with store.transaction() as dst:
                                for row in batch:
                                    cur = dst.execute(insert_sql, row)
                                    if cur.rowcount > 0:
                                        stats[table] += 1
                                    else:
                                        stats["skipped_duplicates"] += 1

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
        if config_stats is not None:
            # --supplement-all already planned this merge against the original target.
            stats.update(config_stats)
        elif cfg_src is not None and schema_path.exists():
            raw = _loads(cfg_src.read_text(encoding="utf-8-sig"), {})
            if isinstance(raw, dict):
                v1_steam = raw.get("steam_monitor") if isinstance(raw.get("steam_monitor"), dict) else raw
                if isinstance(v1_steam, dict) and v1_steam:
                    mgr = ConfigSchemaManager.from_file(schema_path)
                    cfg_file = _target_config_path(v2_root, "steam", astrbot_layout)
                    overrides = _read_v2_runtime_config_ro("steam", db_path)
                    _normalize_switches(v1_steam, mgr.defaults(), stats)
                    merged, filled = _merge_non_clobbering_config(
                        mgr, read_config(cfg_file), v1_steam, overrides=overrides, mirror_steam=True,
                    )
                    stats["config_migrated"] = True
                    stats["config_filled_non_default"] = filled
                    stats["secrets_preserved"] = sorted(
                        k for k in mgr.secret_keys if str(merged.get(k) or "").strip()
                    )
                    if not dry_run:
                        _write_json(cfg_file, merged, dry_run=False)
                        save_file_overrides(db_path, "steam", overrides, mgr)
    finally:
        if store is not None:
            store.close()
    return stats


def _backup_steam_existing(v2_root: Path, backup_dir: Path | None, astrbot_layout: bool) -> Path | None:
    db_path = _target_db_path(v2_root, "steam", astrbot_layout)
    cfg_path = _target_config_path(v2_root, "steam", astrbot_layout)
    dest = backup_dir or (v2_root / "backups" / f"pre_steam_migrate_{int(time.time())}")
    dest_resolved = dest.resolve()
    candidates = [
        p
        for p in (
            db_path,
            db_path.with_name(db_path.name + "-wal"),
            db_path.with_name(db_path.name + "-shm"),
            db_path.parent / "steam_config.json",
            cfg_path,
        )
        if p.exists() and p.is_file() and not p.resolve().is_relative_to(dest_resolved)
    ]
    if not candidates:
        return None
    dest = _reserve_backup(dest, custom=backup_dir is not None)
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

    v1_res = v1_root.resolve()
    v2_res = v2_root.resolve()
    if v1_res == v2_res or v1_res.is_relative_to(v2_res) or v2_res.is_relative_to(v1_res):
        raise ValueError(
            f"v1_root and v2_root must not be identical or nested inside each other: v1={v1_res}, v2={v2_res}"
        )

    supplement_modes = sum(bool(flag) for flag in (world_supplement_only, steam_supplement_only, supplement_all))
    if supplement_modes > 1:
        raise ValueError(
            "Cannot combine multiple supplement modes (--world-supplement-only, --steam-supplement-only, --supplement-all)."
        )

    clean_domains = tuple(domains)
    if supplement_modes:
        if clean_domains != ALL_DOMAINS:
            raise ValueError("--plugins / domains cannot be combined with supplement modes.")
    else:
        if not clean_domains:
            raise ValueError("At least one domain must be specified.")
        unknown = [d for d in clean_domains if d not in ALL_DOMAINS]
        if unknown:
            raise ValueError(f"Unknown domain(s) {unknown}. Choose from {ALL_DOMAINS}.")

    # A malformed worldbook must fail before any earlier domain or backup is written.
    prepared_books = _prepare_worldbooks(v1_root) if not supplement_modes and "world" in clean_domains else None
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
        steam_stats: dict[str, Any] = {}
        report["domains"]["configs"] = _supplement_all_configs(
            v1_root, v2_root, dry_run, astrbot_layout, steam_stats=steam_stats,
        )
        report["domains"]["world_works_schedule"] = _migrate_world_supplement(v1_root, v2_root, dry_run, astrbot_layout)
        report["domains"]["world_v4"] = _supplement_world_v4(v1_root, v2_root, dry_run, astrbot_layout)
        report["domains"]["memory_relations"] = _supplement_memory_relations(v1_root, v2_root, dry_run, astrbot_layout)
        report["domains"]["visual_governance"] = _supplement_visual_governance(v1_root, v2_root, dry_run, astrbot_layout)
        report["domains"]["steam"] = _migrate_steam(v1_root, v2_root, dry_run, astrbot_layout, config_stats=steam_stats)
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
        "world": partial(_migrate_world, prepared_books=prepared_books),
        "visual": _migrate_visual,
        "steam": _migrate_steam,
    }
    for domain in clean_domains:
        report["domains"][domain] = handlers[domain](v1_root, v2_root, dry_run, astrbot_layout)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Standalone offline AstrBot Dynamics v1 -> v2 migrator.")
    parser.add_argument("--v1-root", type=Path, required=True, help="Root directory containing v1 data & configs")
    parser.add_argument("--v2-root", type=Path, required=True, help="Target v2 data directory")
    parser.add_argument("--dry-run", action="store_true", help="Inspect and report counts without modifying v2-root")
    parser.add_argument("--astrbot-layout", action="store_true", help="Write to plugin_data/astrbot_plugin_<name>/ and config/astrbot_plugin_<name>_config.json")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--world-supplement-only", action="store_true", help="Safely supplement v1 written stories, carrier notes, daily schedule, body, growth, and keyframes into existing dynamics_world.db without overwriting live v2 data")
    mode_group.add_argument("--steam-supplement-only", action="store_true", help="Safely migrate v1 steam_monitor.db (including from astrbot_plugin_dynamics_games.tar.gz) & steam_monitor config (preserving API keys) into astrbot_plugin_steam_monitor without touching other plugins")
    mode_group.add_argument("--supplement-all", action="store_true", help="Safely supplement live v2 DBs & configs with ALL remaining v1 config keys, World v4 residents/invitations/ecology/activity/keepsakes/avatars, Memory social relations, Visual governance, and Steam Monitor data without clobbering live v2 data")
    parser.add_argument("--backup-dir", type=Path, default=None, help="Optional custom backup directory for existing v2 files")
    parser.add_argument("--plugins", default=None, help="Comma-separated domains: core,memory,world,visual,steam (cannot be combined with supplement modes)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON report")
    args = parser.parse_args(argv)

    has_supplement_mode = bool(args.world_supplement_only or args.steam_supplement_only or args.supplement_all)
    if args.plugins is not None:
        if has_supplement_mode:
            parser.error("--plugins cannot be combined with --supplement-all, --world-supplement-only, or --steam-supplement-only.")
        domains = tuple(d.strip() for d in args.plugins.split(",") if d.strip())
        if not domains:
            parser.error("--plugins must specify at least one domain.")
        for d in domains:
            if d not in ALL_DOMAINS:
                parser.error(f"Unknown domain '{d}'. Choose from {ALL_DOMAINS}.")
    else:
        domains = ALL_DOMAINS

    try:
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
    except Exception as exc:
        if args.as_json:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        else:
            print(f"[ERROR] 迁移失败（{type(exc).__name__}）：{exc}", file=sys.stderr)
        return 1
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
