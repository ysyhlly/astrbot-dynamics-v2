"""Unified SQLite DDL schema for Memory, Learning, and Group Chronicle."""

from __future__ import annotations

import sqlite3

SCHEMA_STATEMENTS: tuple[str, ...] = (
    # 1. Single Unified Evidence Store (UMO-isolated)
    """
    CREATE TABLE IF NOT EXISTS evidence (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        umo TEXT NOT NULL,
        group_id TEXT NOT NULL DEFAULT '',
        persona_id TEXT NOT NULL DEFAULT '',
        sender_id TEXT NOT NULL,
        sender_name TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL DEFAULT 'user',
        text TEXT NOT NULL,
        message_id TEXT NOT NULL DEFAULT '',
        timestamp REAL NOT NULL,
        extracted INTEGER NOT NULL DEFAULT 0,
        hidden INTEGER NOT NULL DEFAULT 0,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_evidence_umo_ts ON evidence(umo, timestamp DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_umo_pending ON evidence(umo, extracted, hidden, id)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_umo_sender ON evidence(umo, sender_id, hidden)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts
    USING fts5(content, evidence_id UNINDEXED, tokenize='unicode61')
    """,
    # 2. Structured Memories (with FTS5 + compact float32 embedding BLOB + evidence_ids)
    """
    CREATE TABLE IF NOT EXISTS memories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        umo TEXT NOT NULL,
        persona_id TEXT NOT NULL DEFAULT '',
        atom_type TEXT NOT NULL DEFAULT 'factual',
        content TEXT NOT NULL,
        entities_json TEXT NOT NULL DEFAULT '[]',
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        importance REAL NOT NULL DEFAULT 0.5,
        confidence REAL NOT NULL DEFAULT 0.7,
        decay_type TEXT NOT NULL DEFAULT 'exponential',
        ttl_days REAL NOT NULL DEFAULT 60.0,
        reinforcement_count INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'active',
        superseded_by INTEGER,
        embedding BLOB,
        created_at REAL NOT NULL,
        last_accessed_at REAL NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memories_umo_status ON memories(umo, status, last_accessed_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_memories_umo_persona ON memories(umo, persona_id, status)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts
    USING fts5(content, memory_id UNINDEXED, tokenize='unicode61')
    """,
    # 3. Single Unified Review & Rollback Queue
    """
    CREATE TABLE IF NOT EXISTS review_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        umo TEXT NOT NULL,
        persona_id TEXT NOT NULL DEFAULT '',
        domain TEXT NOT NULL,
        kind TEXT NOT NULL,
        target_id TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        before_json TEXT NOT NULL DEFAULT '{}',
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        reason TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        actor TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_review_queue_umo_status ON review_queue(umo, status, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_review_queue_domain ON review_queue(domain, status)",
    # 4. Social & Expression Learning Traits + Versioned Revisions
    """
    CREATE TABLE IF NOT EXISTS learning_traits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        umo TEXT NOT NULL,
        persona_id TEXT NOT NULL DEFAULT '',
        member_id TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL,
        trait_key TEXT NOT NULL,
        value_json TEXT NOT NULL,
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        revision INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'active',
        updated_at REAL NOT NULL,
        UNIQUE(umo, persona_id, member_id, category, trait_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_traits_umo_status ON learning_traits(umo, persona_id, status)",
    """
    CREATE TABLE IF NOT EXISTS learning_trait_revisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trait_id INTEGER NOT NULL,
        revision INTEGER NOT NULL,
        value_json TEXT NOT NULL,
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        reason TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        FOREIGN KEY(trait_id) REFERENCES learning_traits(id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_trait_rev_trait ON learning_trait_revisions(trait_id, revision DESC)",
    # 5. Group Chronicle (Events, Culture, Volumes, Biographies, Instant Privacy Hides)
    """
    CREATE TABLE IF NOT EXISTS chronicle_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        umo TEXT NOT NULL,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        detail TEXT NOT NULL,
        importance INTEGER NOT NULL DEFAULT 1,
        positive INTEGER NOT NULL DEFAULT 1,
        risk INTEGER NOT NULL DEFAULT 0,
        corroborated INTEGER NOT NULL DEFAULT 0,
        participants_json TEXT NOT NULL DEFAULT '[]',
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'admitted',
        event_at REAL NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chronicle_events_umo ON chronicle_events(umo, status, event_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS chronicle_culture (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        umo TEXT NOT NULL,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        meaning TEXT NOT NULL,
        usage TEXT NOT NULL DEFAULT '',
        aliases_json TEXT NOT NULL DEFAULT '[]',
        origin_json TEXT,
        timeline_json TEXT NOT NULL DEFAULT '[]',
        subjects_json TEXT NOT NULL DEFAULT '[]',
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        independent_count INTEGER NOT NULL DEFAULT 0,
        risk INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending',
        updated_at REAL NOT NULL,
        UNIQUE(umo, name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chronicle_culture_umo ON chronicle_culture(umo, status)",
    """
    CREATE TABLE IF NOT EXISTS chronicle_volumes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        umo TEXT NOT NULL,
        volume_no INTEGER NOT NULL,
        title TEXT NOT NULL,
        period_start REAL NOT NULL,
        period_end REAL NOT NULL,
        style TEXT NOT NULL DEFAULT 'official',
        content TEXT NOT NULL,
        event_ids_json TEXT NOT NULL DEFAULT '[]',
        privacy_revision INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chronicle_volumes_umo ON chronicle_volumes(umo, volume_no DESC)",
    """
    CREATE TABLE IF NOT EXISTS chronicle_biographies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        umo TEXT NOT NULL,
        member_id TEXT NOT NULL,
        member_name TEXT NOT NULL DEFAULT '',
        tier TEXT NOT NULL DEFAULT '小记',
        points INTEGER NOT NULL DEFAULT 0,
        event_count INTEGER NOT NULL DEFAULT 0,
        span_days REAL NOT NULL DEFAULT 0.0,
        style TEXT NOT NULL DEFAULT 'official',
        content TEXT NOT NULL,
        privacy_revision INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        UNIQUE(umo, member_id, style)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS privacy_hides (
        umo TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        PRIMARY KEY(umo, target_type, target_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS privacy_meta (
        umo TEXT PRIMARY KEY,
        revision INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_settings (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    # 6. Group Member Social Relations & Intimacy Metrics (migrated from v1 learning.sqlite3)
    """
    CREATE TABLE IF NOT EXISTS social_relations (
        umo TEXT NOT NULL,
        member_a TEXT NOT NULL,
        member_b TEXT NOT NULL,
        score REAL NOT NULL DEFAULT 0.0,
        hits INTEGER NOT NULL DEFAULT 0,
        friendly_score REAL NOT NULL DEFAULT 0.0,
        hostile_score REAL NOT NULL DEFAULT 0.0,
        directed_hits INTEGER NOT NULL DEFAULT 0,
        reply_hits INTEGER NOT NULL DEFAULT 0,
        at_hits INTEGER NOT NULL DEFAULT 0,
        active_days INTEGER NOT NULL DEFAULT 0,
        reasons TEXT NOT NULL DEFAULT '',
        last_ts REAL NOT NULL DEFAULT 0.0,
        PRIMARY KEY(umo, member_a, member_b)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_social_relations_umo_score ON social_relations(umo, score DESC)",
    """
    CREATE TABLE IF NOT EXISTS social_members (
        umo TEXT NOT NULL,
        member_id TEXT NOT NULL,
        member_name TEXT NOT NULL DEFAULT '',
        message_count INTEGER NOT NULL DEFAULT 0,
        last_seen REAL NOT NULL DEFAULT 0.0,
        PRIMARY KEY(umo, member_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_social_members_umo_msgs ON social_members(umo, message_count DESC)",
)


def apply_unified_schema(conn: sqlite3.Connection) -> None:
    """Apply all idempotent DDL statements for the unified Memory/Learning/Chronicle DB."""
    for stmt in SCHEMA_STATEMENTS:
        conn.execute(stmt)
