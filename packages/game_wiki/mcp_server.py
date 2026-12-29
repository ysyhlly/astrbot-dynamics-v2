"""Optional standalone stdio MCP server entrypoint exposing game_wiki tools for external MCP clients.

Usage:
    python -m game_wiki.mcp_server --data-dir /path/to/game_wiki_data
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from pathlib import Path
from typing import Any

if "chat_dynamics.sdk" not in sys.modules:
    try:
        importlib.import_module("data.plugins.astrbot_plugin_chat_dynamics.sdk")
    except ImportError:
        pass

from .runtime import GameWikiRuntime


def create_mcp_server(data_dir: str | Path) -> Any:
    """Create a FastMCP stdio server backed by GameWikiRuntime (without SDK hub registration)."""
    from contextlib import asynccontextmanager

    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP as MCPServer

    runtime = GameWikiRuntime(Path(data_dir))
    runtime.start(register_sdk=False)

    @asynccontextmanager
    async def lifespan(_server: Any):
        try:
            yield {}
        finally:
            await runtime.astop()

    mcp = MCPServer("dynamics-game-wiki", lifespan=lifespan)

    @mcp.tool()
    def wiki_list_sources() -> dict[str, Any]:
        """列出支持的游戏 Wiki、别名、数据源链路与缓存统计。"""
        return runtime.service.list_sources()

    @mcp.tool()
    async def wiki_search(
        game: str,
        query: str,
        limit: int = 8,
        lang: str = "auto",
        include_esports: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """搜索指定游戏 Wiki，可用游戏名、别名或 Steam AppID，支持范围见 wiki_list_sources。"""
        return await runtime.service.search(
            game, query, limit=limit, lang=lang, include_esports=include_esports, force_refresh=force_refresh
        )

    @mcp.tool()
    async def wiki_get_page(
        game: str,
        title: str,
        source_id: str = "",
        section: str = "",
        max_chars: int = 0,
        include_esports: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """读取清洗后的游戏 Wiki 条目正文（含 Infobox、数值表格与目录 TOC），支持按 section 精读。"""
        return await runtime.service.get_page(
            game,
            title,
            source_id=source_id,
            section=section,
            max_chars=max_chars,
            include_esports=include_esports,
            force_refresh=force_refresh,
        )

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Dynamics v2 Game Wiki standalone stdio MCP server")
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("GAME_WIKI_DATA_DIR", str(Path.cwd() / "data" / "plugin_data" / "astrbot_plugin_game_wiki")),
        help="Directory for game_wiki SQLite cache and config",
    )
    args = parser.parse_args()
    server = create_mcp_server(args.data_dir)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
