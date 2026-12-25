"""SQLite DDL schema for Dynamics World & Horizons v2."""

from __future__ import annotations

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS persona_clock (
    persona_id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS life_events (
    event_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    cause_event_id TEXT NOT NULL DEFAULT '',
    fact_kind TEXT NOT NULL DEFAULT 'fiction',
    occurred_at REAL NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_life_events_persona ON life_events(persona_id, occurred_at DESC);

CREATE TABLE IF NOT EXISTS outreach_intents (
    intent_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    target_umo TEXT NOT NULL,
    topic TEXT NOT NULL,
    draft_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    source_event_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_outreach_persona ON outreach_intents(persona_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS creative_projects (
    project_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    project_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_persona ON creative_projects(persona_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS character_cards (
    card_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    card_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS worldbooks (
    book_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    book_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS world_maps (
    persona_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL DEFAULT 'virtual',
    revision INTEGER NOT NULL DEFAULT 1,
    map_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS weather_cache (
    persona_id TEXT PRIMARY KEY,
    settings_json TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS room_scenes (
    persona_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 1,
    scene_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS horizon_sources (
    source_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    name TEXT NOT NULL,
    config_json TEXT NOT NULL,
    cursor_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    cooldown_until REAL NOT NULL DEFAULT 0,
    last_polled_at REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hsources_persona ON horizon_sources(persona_id);

CREATE TABLE IF NOT EXISTS horizon_candidates (
    candidate_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    creator TEXT NOT NULL,
    summary TEXT NOT NULL,
    url TEXT NOT NULL,
    full_text TEXT NOT NULL DEFAULT '',
    content_ready INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'new',
    published_at REAL NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(persona_id, source_id, external_id)
);
CREATE INDEX IF NOT EXISTS idx_hcand_persona_status ON horizon_candidates(persona_id, status, published_at DESC);

CREATE TABLE IF NOT EXISTS horizon_books (
    book_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL DEFAULT 'ebook',
    status TEXT NOT NULL DEFAULT 'reading',
    chapter_index INTEGER NOT NULL DEFAULT 0,
    total_chapters INTEGER NOT NULL DEFAULT 0,
    continuity_json TEXT NOT NULL DEFAULT '{}',
    chapters_json TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hbooks_persona ON horizon_books(persona_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_notes (
    note_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL,
    title TEXT NOT NULL,
    creator TEXT NOT NULL DEFAULT '',
    digest TEXT NOT NULL,
    reflection TEXT NOT NULL,
    watch_mode TEXT NOT NULL DEFAULT 'metadata_only',
    review_state TEXT NOT NULL DEFAULT 'approved',
    review_reason TEXT NOT NULL DEFAULT '',
    fact_kind TEXT NOT NULL DEFAULT 'external_media',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rnotes_persona ON reading_notes(persona_id, review_state, created_at DESC);

CREATE TABLE IF NOT EXISTS staged_interests (
    interest_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    summary TEXT NOT NULL,
    heat_score REAL NOT NULL DEFAULT 1.0,
    last_reinforced_at REAL NOT NULL,
    UNIQUE(persona_id, topic)
);

CREATE TABLE IF NOT EXISTS discussion_topics (
    topic_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    group_id TEXT NOT NULL DEFAULT '',
    note_id TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL,
    question TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_disc_persona_group ON discussion_topics(persona_id, group_id, status, created_at DESC);
"""

SCHEMA_V2_SQL = """
CREATE TABLE IF NOT EXISTS postcards (
    postcard_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    shot TEXT NOT NULL DEFAULT 'auto',
    caption TEXT NOT NULL DEFAULT '',
    renderer TEXT NOT NULL DEFAULT 'svg_fallback',
    mime TEXT NOT NULL DEFAULT 'image/png',
    data_url TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_postcards_persona ON postcards(persona_id, created_at DESC);
"""

SCHEMA_V3_SQL = """
CREATE TABLE IF NOT EXISTS world_config (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""

SCHEMA_V4_SQL = """
CREATE TABLE IF NOT EXISTS world_residents (
    resident_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    card_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    profile_json TEXT NOT NULL DEFAULT '{}',
    state_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_residents_persona ON world_residents(persona_id, enabled DESC, name ASC);

CREATE TABLE IF NOT EXISTS world_invitations (
    invitation_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    host TEXT NOT NULL DEFAULT '',
    guest TEXT NOT NULL DEFAULT '',
    place_id TEXT NOT NULL DEFAULT '',
    scheduled_at REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    reason TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL DEFAULT 0,
    ends_at REAL NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_invitations_persona ON world_invitations(persona_id, scheduled_at DESC);

CREATE TABLE IF NOT EXISTS world_visitor_policy (
    persona_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL DEFAULT 'auto',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS world_ecology (
    persona_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 1,
    state_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS world_activity_feed (
    entry_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'receipt',
    category TEXT NOT NULL DEFAULT 'admin',
    kind TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    occurred_at REAL NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_activity_persona_cat ON world_activity_feed(persona_id, category, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_activity_persona_time ON world_activity_feed(persona_id, occurred_at DESC);

CREATE TABLE IF NOT EXISTS world_keepsakes (
    persona_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 1,
    slots_json TEXT NOT NULL DEFAULT '{}',
    archive_json TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS world_avatar_models (
    model_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    format TEXT NOT NULL DEFAULT 'builtin',
    meta_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS world_avatar_selection (
    persona_id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL DEFAULT 'builtin',
    texture_index INTEGER NOT NULL DEFAULT 0,
    home_room_id TEXT NOT NULL DEFAULT '',
    garden_room_id TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
"""


SCHEMA_V6_SQL = """
CREATE TABLE IF NOT EXISTS autonomy_state (
    persona_id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);
"""

SCHEMA_V7_SQL = """
CREATE TABLE IF NOT EXISTS life_threads (
    thread_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'curiosity',
    status TEXT NOT NULL DEFAULT 'active',
    progress_json TEXT NOT NULL DEFAULT '{"entries": []}',
    note TEXT NOT NULL DEFAULT '',
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    origin TEXT NOT NULL DEFAULT '',
    heat REAL NOT NULL DEFAULT 1.0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_advanced_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_life_threads_persona ON life_threads(persona_id, status, updated_at DESC);
"""

SCHEMA_V8_SQL = """
CREATE TABLE IF NOT EXISTS autonomy_goals (
    thread_id TEXT PRIMARY KEY REFERENCES life_threads(thread_id) ON DELETE CASCADE,
    persona_id TEXT NOT NULL,
    umo TEXT NOT NULL DEFAULT '',
    motive TEXT NOT NULL,
    perspective TEXT NOT NULL DEFAULT '',
    next_step TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    revisit_at REAL NOT NULL DEFAULT 0,
    merged_into TEXT NOT NULL DEFAULT '',
    work_title TEXT NOT NULL DEFAULT '',
    work_text TEXT NOT NULL DEFAULT '',
    visibility TEXT NOT NULL DEFAULT 'private',
    work_revision INTEGER NOT NULL DEFAULT 0,
    shared_revision INTEGER NOT NULL DEFAULT 0,
    share_blocked INTEGER NOT NULL DEFAULT 0,
    project_id TEXT NOT NULL DEFAULT '',
    refs_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_goal_scope ON autonomy_goals(persona_id,umo,revisit_at);
CREATE TABLE IF NOT EXISTS autonomy_events (
    event_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES autonomy_goals(thread_id) ON DELETE CASCADE,
    persona_id TEXT NOT NULL,
    umo TEXT NOT NULL,
    operation TEXT NOT NULL,
    result TEXT NOT NULL,
    signature TEXT NOT NULL,
    work_revision INTEGER NOT NULL DEFAULT 0,
    method_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_goal_events ON autonomy_events(thread_id,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_event_scope ON autonomy_events(persona_id,umo,created_at DESC);
CREATE TABLE IF NOT EXISTS autonomy_practices (
    practice_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    umo TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    guidance TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    refs_json TEXT NOT NULL,
    supports_json TEXT NOT NULL,
    uses INTEGER NOT NULL DEFAULT 0,
    setbacks INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_practice_scope ON autonomy_practices(persona_id,umo,kind,status,updated_at DESC);
"""

SCHEMA_V9_SQL = """
CREATE TABLE IF NOT EXISTS autonomy_attention (
    thread_id TEXT PRIMARY KEY REFERENCES autonomy_goals(thread_id) ON DELETE CASCADE,
    pull INTEGER NOT NULL DEFAULT 1,
    question TEXT NOT NULL DEFAULT '',
    cues_json TEXT NOT NULL DEFAULT '[]',
    pause_reason TEXT NOT NULL DEFAULT '',
    plan_json TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS autonomy_responses (
    persona_id TEXT NOT NULL, umo TEXT NOT NULL,
    thread_id TEXT NOT NULL REFERENCES autonomy_goals(thread_id) ON DELETE CASCADE,
    work_revision INTEGER NOT NULL, intent_id TEXT NOT NULL, ref TEXT NOT NULL, created_at REAL NOT NULL,
    PRIMARY KEY (persona_id,umo,intent_id,ref)
);
CREATE INDEX IF NOT EXISTS idx_responses_lane ON autonomy_responses(persona_id,umo,created_at DESC);
CREATE TABLE IF NOT EXISTS autonomy_facets (
    facet_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL, umo TEXT NOT NULL, kind TEXT NOT NULL,
    thread_id TEXT REFERENCES autonomy_goals(thread_id) ON DELETE CASCADE,
    topic TEXT NOT NULL, content TEXT NOT NULL, disposition TEXT NOT NULL,
    cues_json TEXT NOT NULL, refs_json TEXT NOT NULL, supports_json TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_facets_scope ON autonomy_facets(persona_id,umo,status,updated_at DESC);
CREATE TABLE IF NOT EXISTS autonomy_objects (
    object_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL, umo TEXT NOT NULL,
    thread_id TEXT NOT NULL REFERENCES autonomy_goals(thread_id) ON DELETE CASCADE,
    name TEXT NOT NULL, description TEXT NOT NULL, position TEXT NOT NULL, refs_json TEXT NOT NULL,
    revision INTEGER NOT NULL, archived INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_object_scope ON autonomy_objects(persona_id,umo,archived,updated_at DESC);
"""

# Kept separate from the pruned clock timeline. A receipt is also the rolling
# budget entry. Newer copies of a project must never overwrite the old draft here.
SCHEMA_V10_SQL = """
CREATE TABLE IF NOT EXISTS autonomy_life (
    cycle_id TEXT PRIMARY KEY, persona_id TEXT NOT NULL, operation TEXT NOT NULL,
    fingerprint TEXT NOT NULL, event_id TEXT UNIQUE NOT NULL, summary TEXT NOT NULL,
    public_fact TEXT NOT NULL DEFAULT '', detail_json TEXT NOT NULL DEFAULT '{}',
    intent_id TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_life_persona_time ON autonomy_life(persona_id,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_life_operation_time ON autonomy_life(persona_id,operation,created_at DESC);
"""

# A completed chapter or article consumes one read, even without a retained note.
SCHEMA_V12_SQL = """
CREATE TABLE IF NOT EXISTS horizon_read_receipts (
    read_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    completed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hread_persona_time ON horizon_read_receipts(persona_id,completed_at);
INSERT OR IGNORE INTO horizon_read_receipts(read_id,persona_id,completed_at)
    SELECT note_id,persona_id,created_at FROM reading_notes;
-- The offline importer writes directly to reading_notes. Editing or reviewing
-- a note via INSERT OR REPLACE must not change the original completion time.
CREATE TRIGGER IF NOT EXISTS horizon_note_receipt AFTER INSERT ON reading_notes
WHEN NOT EXISTS (SELECT 1 FROM horizon_read_receipts WHERE read_id=NEW.note_id)
BEGIN
    INSERT INTO horizon_read_receipts(read_id,persona_id,completed_at)
        VALUES (NEW.note_id,NEW.persona_id,NEW.created_at);
END;

CREATE TABLE IF NOT EXISTS horizon_book_continuity (
    book_id TEXT NOT NULL REFERENCES horizon_books(book_id) ON DELETE CASCADE,
    note_id TEXT NOT NULL,
    chapter_index INTEGER NOT NULL,
    continuity_json TEXT NOT NULL,
    PRIMARY KEY(book_id,note_id)
);
CREATE INDEX IF NOT EXISTS idx_book_continuity_note ON horizon_book_continuity(note_id);
CREATE INDEX IF NOT EXISTS idx_book_continuity_chapter ON horizon_book_continuity(book_id,chapter_index DESC);

-- Preserve the order of contributions while a topic depends on reading.
-- NULL note_id is manual. NULL summary is a boost, never independent evidence.
CREATE TABLE IF NOT EXISTS horizon_interest_sources (
    seq INTEGER PRIMARY KEY,
    interest_id TEXT NOT NULL REFERENCES staged_interests(interest_id) ON DELETE CASCADE,
    note_id TEXT,
    summary TEXT,
    heat REAL NOT NULL,
    reinforced_at REAL NOT NULL,
    UNIQUE(interest_id,note_id)
);
CREATE INDEX IF NOT EXISTS idx_hinterest_note ON horizon_interest_sources(note_id);
"""
