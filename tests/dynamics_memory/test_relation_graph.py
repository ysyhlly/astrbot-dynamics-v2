"""Tests for social relations graph API, label propagation clusters, lazy-Pillow PNG renderer, and /关系图."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import math
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import reset_hub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.services.avatar_cache import encode_avatar_data_urls, fetch_qq_avatars, is_valid_qq
from dynamics_memory.services.relation_graph import (
    _clean_bitmap_text,
    _compute_node_radii,
    _layout_graph,
    _prune_visual_edges,
    build_social_graph,
    render_social_graph_png,
)


class _AtSeg:
    def __init__(self, qq: str) -> None:
        self.qq = qq


_AtSeg.__name__ = "At"


class _FakeGraphEvent:
    def __init__(self, umo: str, sender_id: str, sender_name: str, at_qq: str = "") -> None:
        self.unified_msg_origin = umo
        self._sid = sender_id
        self._sname = sender_name
        segs = [_AtSeg(at_qq)] if at_qq else []
        self.message_obj = SimpleNamespace(self_id="bot_0", message=segs)

    def get_sender_id(self) -> str:
        return self._sid

    def get_sender_name(self) -> str:
        return self._sname

    def plain_result(self, text: str) -> dict[str, Any]:
        return {"kind": "plain", "text": text}

    def chain_result(self, chain: list[Any]) -> dict[str, Any]:
        return {"kind": "chain", "chain": chain}


async def _collect(gen: Any) -> list[Any]:
    return [item async for item in gen]


def _seed_two_cliques(plugin: DynamicsMemoryPlugin, umo: str) -> None:
    members = [
        ("u1", "阿岚", 800),
        ("u2", "诺亚", 620),
        ("u3", "小满", 410),
        ("u4", "青鸟", 520),
        ("u5", "星河", 390),
        ("u6", "白露", 200),
    ]
    for uid, name, mc in members:
        plugin.relation_store.upsert_member(umo, uid, name, message_count=mc)

    # Clique A: u1, u2, u3 (strong friendly ties + one hostile rivalry u2-u3)
    plugin.relation_store.upsert_relation(
        umo, "u1", "u2", score=280.0, hits=450, friendly_score=5.0, hostile_score=0.2, active_days=28, reasons="回复、@"
    )
    plugin.relation_store.upsert_relation(
        umo, "u1", "u3", score=190.0, hits=260, friendly_score=3.5, hostile_score=0.1, active_days=19, reasons="回复、邻接"
    )
    plugin.relation_store.upsert_relation(
        umo, "u2", "u3", score=150.0, hits=210, friendly_score=0.3, hostile_score=4.5, active_days=15, reasons="回复、互怼"
    )
    # Clique B: u4, u5, u6 (strong ties among themselves, weak bridge u3-u4)
    plugin.relation_store.upsert_relation(
        umo, "u4", "u5", score=240.0, hits=340, friendly_score=4.0, hostile_score=0.1, active_days=22, reasons="回复、同话题"
    )
    plugin.relation_store.upsert_relation(
        umo, "u4", "u6", score=160.0, hits=180, friendly_score=0.2, hostile_score=0.2, active_days=12, reasons="邻接"
    )
    plugin.relation_store.upsert_relation(
        umo, "u5", "u6", score=175.0, hits=200, friendly_score=2.5, hostile_score=0.1, active_days=14, reasons="回复"
    )
    plugin.relation_store.upsert_relation(
        umo, "u3", "u4", score=12.0, hits=18, friendly_score=0.1, hostile_score=0.1, active_days=2, reasons="邻接"
    )


def test_social_graph_group_ego_clusters_filters_and_api(tmp_path: Path) -> None:
    reset_hub()
    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    plugin = DynamicsMemoryPlugin(data_dir=tmp_path / "memory")
    try:
        umo = "qq:GroupMessage:9501"
        _seed_two_cliques(plugin, umo)

        # 1. Group mode separates the 2 cliques cleanly via label propagation
        st, g = asyncio.run(
            core.web_host.dispatch_http(
                "GET", "/api/dynamics/memory/relations/graph", query={"umo": umo, "mode": "group", "top_n": "36"}
            )
        )
        assert st == 200
        assert g["mode"] == "group"
        assert g["stats"]["node_count"] == 6
        assert g["stats"]["edge_count"] == 7
        assert g["stats"]["cluster_count"] == 2
        node_map = {n["id"]: n for n in g["nodes"]}
        assert node_map["u1"]["cluster_id"] == node_map["u2"]["cluster_id"] == node_map["u3"]["cluster_id"]
        assert node_map["u4"]["cluster_id"] == node_map["u5"]["cluster_id"] == node_map["u6"]["cluster_id"]
        assert node_map["u1"]["cluster_id"] != node_map["u4"]["cluster_id"]
        assert node_map["u2"]["top_rivals"] and node_map["u2"]["top_rivals"][0]["id"] == "u3"
        assert node_map["u1"]["top_friends"] and node_map["u1"]["top_friends"][0]["id"] == "u2"

        # 2. Tone & min_score filters
        st_h, g_hostile = asyncio.run(
            core.web_host.dispatch_http(
                "GET",
                "/api/dynamics/memory/relations/graph",
                query={"umo": umo, "mode": "group", "tone": "hostile", "min_score": "100"},
            )
        )
        assert st_h == 200 and g_hostile["stats"]["edge_count"] == 1
        assert g_hostile["edges"][0]["tone"] == "互怼"

        # 3. Ego mode by nickname substring (1-hop vs 2-hop)
        st_e1, ego1 = asyncio.run(
            core.web_host.dispatch_http(
                "GET",
                "/api/dynamics/memory/relations/graph",
                query={"umo": umo, "mode": "ego", "center_id": "阿岚", "hops": "1"},
            )
        )
        assert st_e1 == 200 and ego1["center_id"] == "u1"
        assert {n["id"] for n in ego1["nodes"]} == {"u1", "u2", "u3"}
        assert any(n["id"] == "u1" and n["is_center"] for n in ego1["nodes"])

        st_e2, ego2 = asyncio.run(
            core.web_host.dispatch_http(
                "GET",
                "/api/dynamics/memory/relations/graph",
                query={"umo": umo, "mode": "ego", "center_id": "u1", "hops": "2"},
            )
        )
        assert st_e2 == 200 and "u4" in {n["id"] for n in ego2["nodes"]}

        # 4. Privacy hiding removes hidden member from graph
        plugin.chronicle_service.hide_privacy_target(umo, "member", "u6", actor="u6")
        g_priv = build_social_graph(plugin.store, umo=umo, mode="group")
        assert "u6" not in {n["id"] for n in g_priv["nodes"]}
    finally:
        plugin.dispose()
        asyncio.run(core.terminate())
        reset_hub()


def test_png_renderer_and_relation_graph_command(tmp_path: Path) -> None:
    reset_hub()
    plugin = DynamicsMemoryPlugin(data_dir=tmp_path / "memory")
    try:
        umo = "qq:GroupMessage:9502"
        _seed_two_cliques(plugin, umo)

        # Valid PNG bytes for both group (light) and ego (dark)
        g_group = build_social_graph(plugin.store, umo=umo, mode="group", top_n=28)
        png_light = render_social_graph_png(g_group, title="测试群关系图", dark=False)
        assert png_light.startswith(b"\x89PNG\r\n\x1a\n") and len(png_light) > 5000

        g_ego = build_social_graph(plugin.store, umo=umo, mode="ego", center_id="u1", hops=1)
        png_dark = render_social_graph_png(g_ego, title="阿岚星图", dark=True)
        assert png_dark.startswith(b"\x89PNG\r\n\x1a\n") and len(png_dark) > 3000

        # Command: /关系图 (group mode)
        ev_group = _FakeGraphEvent(umo, "u1", "阿岚")
        res_group = asyncio.run(_collect(plugin.cmd_relation_graph(ev_group)))
        assert len(res_group) == 1
        assert "本群核心圈层关系图" in str(res_group[0])

        # Command: /关系图 @u1 (ego mode via At component)
        ev_at = _FakeGraphEvent(umo, "u2", "诺亚", at_qq="u1")
        res_at = asyncio.run(_collect(plugin.cmd_relation_graph(ev_at)))
        assert len(res_at) == 1
        assert "阿岚 · 个人关系星图" in str(res_at[0])

        # Cache file written cleanly under data_dir/graph_cache
        cached_pngs = list((tmp_path / "memory" / "graph_cache").glob("rel_*.png"))
        assert len(cached_pngs) >= 2

        # Empty group returns friendly Chinese fallback
        ev_empty = _FakeGraphEvent("qq:GroupMessage:9999", "u1", "无记录")
        res_empty = asyncio.run(_collect(plugin.cmd_relation_graph(ev_empty)))
        assert "暂无足够" in str(res_empty[0])
    finally:
        plugin.dispose()
        reset_hub()


def _make_sample_jpeg(color: tuple[int, int, int]) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_qq_avatar_cache_and_rest_endpoint(tmp_path: Path) -> None:
    assert is_valid_qq("12345678")
    assert not is_valid_qq("123")
    assert not is_valid_qq("bot_0")
    assert not is_valid_qq("abc123456")

    jpeg_a = _make_sample_jpeg((45, 106, 79))
    jpeg_b = _make_sample_jpeg((201, 106, 58))
    calls: list[str] = []

    def _fake_fetch(qq: str) -> bytes | None:
        calls.append(qq)
        if qq == "10001":
            return jpeg_a
        if qq == "20002":
            return jpeg_b
        if qq == "30003":
            return b"<html>not an image</html>"
        return None

    cache_dir = tmp_path / "avatar_cache"
    res1 = asyncio.run(
        fetch_qq_avatars(cache_dir, ["10001", "20002", "30003", "40004", "bot_0", "123", "10001"], fetcher=_fake_fetch)
    )
    assert set(res1) == {"10001", "20002"}
    assert len(calls) == 4  # only valid numeric QQ IDs attempted, deduplicated

    # Second call serves valid QQ avatars purely from disk cache (no re-fetch for 10001/20002)
    calls.clear()
    res2 = asyncio.run(fetch_qq_avatars(cache_dir, ["10001", "20002"], fetcher=_fake_fetch))
    assert set(res2) == {"10001", "20002"}
    assert calls == []

    data_urls = encode_avatar_data_urls(res2)
    assert data_urls["10001"].startswith("data:image/jpeg;base64,")
    assert data_urls["20002"].startswith("data:image/jpeg;base64,")

    # Test POST /api/dynamics/memory/relations/avatars via CoreWebHost (pre-seeded cache -> zero live HTTP)
    reset_hub()
    core = ChatDynamicsPlugin(None, data_dir=tmp_path / "core")
    plugin = DynamicsMemoryPlugin(data_dir=tmp_path / "memory")
    try:
        plugin_cache = tmp_path / "memory" / "avatar_cache"
        plugin_cache.mkdir(parents=True, exist_ok=True)
        (plugin_cache / "555551").with_suffix(".jpg").write_bytes(jpeg_a)
        st, payload = asyncio.run(
            core.web_host.dispatch_http(
                "POST",
                "/api/dynamics/memory/relations/avatars",
                body={"member_ids": ["555551", "bot_0", "short"]},
            )
        )
        assert st == 200
        assert "555551" in payload["avatars"]
        assert payload["avatars"]["555551"].startswith("data:image/jpeg;base64,")
        assert "bot_0" not in payload["avatars"]
        assert "short" not in payload["avatars"]
    finally:
        plugin.dispose()
        asyncio.run(core.terminate())
        reset_hub()


def test_spacious_layout_zero_overlap_and_circular_avatar_png() -> None:
    from PIL import Image

    # Build a dense 26-node clique (worst-case hairball) and assert ZERO overlapping nodes!
    nodes = [
        {
            "id": str(100000 + i),
            "name": "🍀✨" if i == 0 else f"成员{i:02d}",
            "weighted_score": float(500 - i * 15),
            "cluster_id": i % 3,
            "is_center": False,
        }
        for i in range(26)
    ]
    edges = [
        {
            "source": str(100000 + i),
            "target": str(100000 + j),
            "score": float(300 - abs(i - j) * 5 - i),
            "tone": "友好" if (i + j) % 3 else "互怼",
        }
        for i in range(26)
        for j in range(i + 1, 26)
    ]
    pruned = _prune_visual_edges(edges, max_per_node=4)
    assert len(pruned) < len(edges) // 3

    pos = _layout_graph(nodes, pruned, mode="group", width=1600.0, height=1100.0)
    radii = _compute_node_radii(nodes)
    ids = [n["id"] for n in nodes]
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            u, v = ids[i], ids[j]
            dist = math.hypot(pos[u][0] - pos[v][0], pos[u][1] - pos[v][1])
            assert dist >= radii[u] + radii[v] + 50.0, f"Overlap between {u} and {v}: dist={dist:.1f}"

    assert _clean_bitmap_text("🍀✨", fallback="0000") == "0000"
    assert _clean_bitmap_text("阿岚🍀", fallback="u1") == "阿岚"

    graph = {
        "mode": "group",
        "center_id": "",
        "nodes": nodes,
        "edges": edges,
        "clusters": [{"id": c, "label": f"小圈子·{c}", "count": 8} for c in range(3)],
        "stats": {"node_count": 26, "edge_count": len(edges), "cluster_count": 3, "max_score": 300.0},
    }
    avatars = {"100000": _make_sample_jpeg((45, 106, 79)), "100001": _make_sample_jpeg((201, 106, 58))}
    png_bytes = render_social_graph_png(graph, title="高密度群关系测试🍀", avatars=avatars)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(png_bytes)) as im:
        assert im.size == (1600, 1100)


def test_relation_graph_does_not_eagerly_import_pillow() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    code = """
import sys
heavy = {"PIL", "numpy", "jieba", "aiohttp"}
if sys.argv[1] == "host":
    import astrbot.api.event
    import astrbot.api.star
    baseline = heavy.intersection(sys.modules)
else:
    sys.modules["astrbot"] = None
    baseline = set()
assert "dynamics_memory" not in sys.modules
import dynamics_memory
import dynamics_memory.services.relation_graph
import dynamics_memory.services.avatar_cache
added = heavy.intersection(sys.modules) - baseline
assert not added, added
"""
    env = {**os.environ, "PYTHONPATH": str(repo_root / "packages")}
    modes = ["headless"]
    if importlib.util.find_spec("astrbot") is not None:
        modes.append("host")
    for mode in modes:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code, mode],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        assert proc.returncode == 0, (mode, proc.stderr)
