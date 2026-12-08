"""Domain services for Steam Monitor v2."""

from .card_renderer import render_status_card_bytes, render_status_card_file
from .commands import STEAM_COMMANDS_MANIFEST, STEAM_LLM_TOOLS_MANIFEST, SteamCommandService
from .html_renderer import SteamCardRenderer, is_http_url, normalize_image_ref
from .library_service import SteamLibraryService
from .poller import SteamPollerService
from .state_machine import (
    aggregate_playtime_window,
    apply_poll_observation,
    end_game_tip,
    format_duration,
    natural_day_bounds,
    parse_rank_period,
    should_skip_game,
)
from .steam_client import SteamApiClient

__all__ = [
    "STEAM_COMMANDS_MANIFEST",
    "STEAM_LLM_TOOLS_MANIFEST",
    "SteamApiClient",
    "SteamCardRenderer",
    "SteamCommandService",
    "SteamLibraryService",
    "SteamPollerService",
    "aggregate_playtime_window",
    "apply_poll_observation",
    "end_game_tip",
    "format_duration",
    "is_http_url",
    "natural_day_bounds",
    "normalize_image_ref",
    "parse_rank_period",
    "render_status_card_bytes",
    "render_status_card_file",
    "should_skip_game",
]
