"""Services layer exports for dynamics_memory."""

from __future__ import annotations

from .avatar_cache import encode_avatar_data_urls, fetch_qq_avatars, is_valid_qq
from .chronicle import ChronicleService, count_independent_authors
from .commands import MemoryCommandSuite
from .extraction import UnifiedExtractionService
from .learning import LearningService, PersonaRedlineError, compute_member_balanced_stats, validate_persona_redlines
from .recall import HybridRecallService, estimate_tokens, fuse_scores, normalize_bm25_scores
from .relation_graph import build_social_graph, render_social_graph_png
from .text_utils import (
    build_fts_query,
    cosine_similarities,
    has_substantive_signal,
    index_text,
    jargon_matches,
    parse_json_object,
    scoring_excerpt,
    tokenize,
    with_cjk_bigrams,
)

__all__ = [
    "ChronicleService",
    "HybridRecallService",
    "LearningService",
    "MemoryCommandSuite",
    "PersonaRedlineError",
    "UnifiedExtractionService",
    "build_fts_query",
    "build_social_graph",
    "compute_member_balanced_stats",
    "cosine_similarities",
    "count_independent_authors",
    "encode_avatar_data_urls",
    "estimate_tokens",
    "fetch_qq_avatars",
    "fuse_scores",
    "has_substantive_signal",
    "index_text",
    "is_valid_qq",
    "jargon_matches",
    "normalize_bm25_scores",
    "parse_json_object",
    "render_social_graph_png",
    "scoring_excerpt",
    "tokenize",
    "validate_persona_redlines",
    "with_cjk_bigrams",
]
