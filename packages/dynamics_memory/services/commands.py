"""Chat command & LLM tool handlers for Memory, Learning, Social Relations, and Group Chronicle."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any

from ..models import MemoryRecord, compute_ttl
from ..store import ChronicleStore, UnifiedMemoryStore
from .avatar_cache import fetch_qq_avatars
from .chronicle import ChronicleService
from .learning import LearningService
from .recall import HybridRecallService
from .relation_graph import build_social_graph, render_social_graph_png
from .text_utils import index_text


class MemoryCommandSuite:
    """Pure async handlers backing AstrBot @filter.command and @filter.llm_tool entrypoints."""

    def __init__(
        self,
        store: UnifiedMemoryStore,
        chronicle_store: ChronicleStore,
        recall: HybridRecallService,
        learning: LearningService,
        chronicle: ChronicleService,
        config: dict[str, Any],
    ) -> None:
        self.store = store
        self.cstore = chronicle_store
        self.recall = recall
        self.learning = learning
        self.chronicle = chronicle
        self.config = config

    # ---- Chat Commands ----------------------------------------------------

    async def cmd_memory_status(self, umo: str) -> str:
        def _query() -> str:
            ev = int((self.store.fetchone("SELECT COUNT(*) AS c FROM evidence WHERE umo = ? AND hidden = 0", (umo,)) or {}).get("c", 0))
            mem = int((self.store.fetchone("SELECT COUNT(*) AS c FROM memories WHERE umo = ? AND status = 'active'", (umo,)) or {}).get("c", 0))
            rev = int((self.store.fetchone("SELECT COUNT(*) AS c FROM review_queue WHERE umo = ? AND status = 'pending'", (umo,)) or {}).get("c", 0))
            tr = int((self.store.fetchone("SELECT COUNT(*) AS c FROM learning_traits WHERE umo = ? AND status = 'active'", (umo,)) or {}).get("c", 0))
            rel = int((self.store.fetchone("SELECT COUNT(*) AS c FROM social_relations WHERE umo = ?", (umo,)) or {}).get("c", 0))
            evs = int((self.store.fetchone("SELECT COUNT(*) AS c FROM chronicle_events WHERE umo = ? AND status = 'admitted'", (umo,)) or {}).get("c", 0))
            cul = int((self.store.fetchone("SELECT COUNT(*) AS c FROM chronicle_culture WHERE umo = ? AND status = 'approved'", (umo,)) or {}).get("c", 0))
            return (
                f"【群间记忆状态】\n"
                f"• 有效记忆：{mem} 条｜原文证据：{ev} 条｜待审队列：{rev} 条\n"
                f"• 学习特征：{tr} 条｜社交关系：{rel} 对\n"
                f"• 群史事件：{evs} 件｜群梗文化：{cul} 条"
            )

        return await self.store.arun(_query)

    async def cmd_search_memory(self, umo: str, query: str, *, persona_id: str = "", top_k: int = 5) -> str:
        clean_q = str(query or "").strip()
        if not clean_q:
            return "请输入检索关键词，例如：/搜索记忆 抹茶"
        hits = await self.recall.recall(umo, clean_q, persona_id=persona_id, top_k=max(1, min(int(top_k), 10)), touch=False)
        if not hits:
            return f"未找到与「{clean_q}」相关的记忆。"
        lines = [f"【记忆检索：{clean_q}】（命中 {len(hits)} 条）"]
        for idx, h in enumerate(hits, 1):
            ev_info = f" [ev:{','.join(str(i) for i in h.evidence_ids[:3])}]" if h.evidence_ids else ""
            lines.append(f"{idx}. #{h.memory_id} ({h.atom_type} | {h.score:.2f}) {h.content[:120]}{ev_info}")
        return "\n".join(lines)

    async def cmd_forget_memory(self, umo: str, memory_id_raw: str) -> str:
        try:
            mid = int(str(memory_id_raw or "").strip().lstrip("#"))
        except ValueError:
            return "请提供有效记忆 ID，例如：/遗忘 42"

        def _forget() -> str:
            rec = self.store.get_memory(mid)
            if rec is None or rec.umo != umo:
                return f"本会话未找到记忆 #{mid}。"
            self.store.update_memory_status(mid, "forgotten")
            return f"已遗忘记忆 #{mid}：{rec.content[:80]}"

        return await self.store.arun(_forget)

    async def cmd_learning_status(self, umo: str, member_query: str = "") -> str:
        def _query() -> str:
            rel_page = self.store.relations.paginate_relations(
                umo, query=str(member_query or "").strip(), limit=6, offset=0
            )
            tr_page = self.store.traits.paginate_traits(umo, status="active", limit=5, offset=0)
            rev_cnt = int(
                (self.store.fetchone("SELECT COUNT(*) AS c FROM review_queue WHERE umo = ? AND status = 'pending'", (umo,)) or {}).get("c", 0)
            )
            lines = [f"【社交学习与群关系】生效特征 {tr_page['total']} 条｜待审 {rev_cnt} 条｜关系对 {rel_page['total']} 对"]
            if rel_page["items"]:
                lines.append("• 互动亲密榜：")
                for r in rel_page["items"][:5]:
                    lines.append(
                        f"  - {r['member_a_name']} ↔ {r['member_b_name']}（{r['intimacy_level']}·{r['tone']}｜分值 {r['score']:.1f}｜互动 {r['hits']} 次）"
                    )
            else:
                lines.append("• 暂无群成员关系记录。")
            return "\n".join(lines)

        return await self.store.arun(_query)

    async def cmd_chronicle(self, umo: str, *, style: str = "", compile_new: bool = False) -> str:
        eff_style = style.strip() or str(self.config.get("chronicle_style", "official"))
        if not compile_new:
            vols = await self.store.arun(lambda: self.cstore.list_volumes(umo, limit=1))
            if vols:
                v = vols[0]
                return f"【群史记 · 第 {v.volume_no} 卷】{v.title}\n{v.content[:1500]}"
        vol = await self.chronicle.compile_volume(umo, style=eff_style)
        return f"【群史记 · 第 {vol.volume_no} 卷】{vol.title}\n{vol.content[:1500]}"

    async def cmd_biography(
        self, umo: str, member_id: str, member_name: str = "", *, style: str = ""
    ) -> str:
        eff_style = style.strip() or str(self.config.get("chronicle_style", "official"))
        bio = await self.chronicle.compile_biography(umo, member_id, member_name=member_name, style=eff_style)
        return bio.content[:1500]

    async def cmd_culture(self, umo: str, query: str = "") -> str:
        def _query() -> str:
            items = self.cstore.list_culture(umo, status="approved", limit=50)
            clean_q = str(query or "").strip().casefold()
            if clean_q:
                items = [
                    c for c in items
                    if clean_q in c.name.casefold() or clean_q in c.meaning.casefold()
                    or any(clean_q in a.casefold() for a in c.aliases)
                ]
            if not items:
                return f"未找到与「{query}」相关的群梗文化。" if clean_q else "本群暂无已收录的群梗文化词条。"
            lines = [f"【群梗文化词典】（共 {len(items)} 条）"]
            for c in items[:8]:
                lines.append(f"• 「{c.name}」[{c.kind}]：{c.meaning[:100]}")
            return "\n".join(lines)

        return await self.store.arun(_query)

    async def cmd_on_this_day(self, umo: str) -> str:
        def _query() -> str:
            today = datetime.now().strftime("%m-%d")
            events = self.cstore.list_events(umo, status="admitted", limit=200)
            matched = [e for e in events if datetime.fromtimestamp(e.event_at).strftime("%m-%d") == today]
            if not matched:
                return f"【那年今日 {today}】暂未找到同日群史事件。"
            lines = [f"【那年今日 · {today}】"]
            for e in matched[:6]:
                y = datetime.fromtimestamp(e.event_at).strftime("%Y")
                lines.append(f"• {y} 年｜{e.title}：{e.detail[:100]}")
            return "\n".join(lines)

        return await self.store.arun(_query)

    async def cmd_relation_graph(
        self,
        umo: str,
        *,
        target: str = "",
        mentioned_id: str = "",
        top_n_raw: str = "",
    ) -> dict[str, Any]:
        """Build social relation graph and render PNG into a rolling cache file for `/关系图`."""
        clean_target = str(mentioned_id or "").strip()
        raw_t = str(target or "").strip()
        top_n = 28
        if raw_t:
            if not clean_target and raw_t.isdigit() and 10 <= int(raw_t) <= 100 and not top_n_raw:
                top_n = int(raw_t)
            elif not clean_target:
                clean_target = raw_t
        if str(top_n_raw or "").strip().isdigit():
            top_n = max(10, min(100, int(str(top_n_raw).strip())))

        mode = "ego" if clean_target else "group"
        graph = await self.store.arun(
            lambda: build_social_graph(
                self.store,
                umo=umo,
                mode=mode,
                center_id=clean_target,
                hops=1,
                top_n=top_n,
            )
        )
        if not graph["nodes"] or not graph["edges"]:
            msg = (
                f"未找到与「{clean_target}」相关的互动关系记录。"
                if clean_target
                else "本群暂无足够的成员互动关系记录，聊得更热络些再来看看吧。"
            )
            return {"ok": False, "text": msg, "graph": graph}

        avatar_dir = Path(self.store.db_path).parent / "avatar_cache"
        avatars = await fetch_qq_avatars(avatar_dir, [str(n["id"]) for n in graph["nodes"]])

        def _render_and_cache() -> dict[str, Any]:
            center_name = next((n["name"] for n in graph["nodes"] if n.get("is_center")), clean_target)
            title = f"{center_name} · 个人关系星图" if mode == "ego" else "本群核心圈层关系图"
            caption = (
                f"【{title}】节点 {graph['stats']['node_count']} · 关系边 {graph['stats']['edge_count']} · "
                f"自动小圈子 {graph['stats']['cluster_count']}"
            )
            try:
                png_bytes = render_social_graph_png(graph, title=title, avatars=avatars)
            except ImportError:
                return {"ok": False, "text": f"{caption}\n（当前运行环境未安装 Pillow，暂以文字汇总展示）", "graph": graph}

            cache_dir = Path(self.store.db_path).parent / "graph_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha1(f"{umo}:{mode}:{graph['center_id']}:{top_n}".encode()).hexdigest()[:12]
            out_path = cache_dir / f"rel_{digest}.png"
            out_path.write_bytes(png_bytes)
            cached = sorted(cache_dir.glob("rel_*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
            for stale in cached[16:]:
                stale.unlink(missing_ok=True)
            return {"ok": True, "png_bytes": png_bytes, "image_path": str(out_path), "text": caption, "graph": graph}

        return await self.store.arun(_render_and_cache)

    async def cmd_privacy(self, umo: str, sender_id: str, *, hide: bool) -> str:
        if hide:
            res = await self.store.arun(
                lambda: self.chronicle.hide_privacy_target(umo, "member", sender_id, actor=sender_id, note="self_command")
            )
            return f"已立即隐藏你在本群的发言证据、关联记忆与人物传记（隐私版本 r{res['privacy_revision']}）。"
        res = await self.store.arun(lambda: self.chronicle.unhide_privacy_target(umo, "member", sender_id))
        return f"已恢复你在本群的记忆与群史档案展示（隐私版本 r{res['privacy_revision']}）。"

    # ---- LLM Tools --------------------------------------------------------

    async def tool_recall_memory(
        self, umo: str, query: str, *, persona_id: str = "", top_k: int = 5
    ) -> dict[str, Any]:
        if self.config.get("agent_tools_enable_recall_tool", True) is False:
            return {"ok": False, "error": "主动回忆工具已在配置中关闭。", "hits": []}
        hits = await self.recall.recall(umo, query, persona_id=persona_id, top_k=max(1, min(int(top_k), 10)))
        return {"ok": True, "count": len(hits), "hits": [h.to_dict() for h in hits]}

    async def tool_store_memory(
        self, umo: str, content: str, *, persona_id: str = "", atom_type: str = "factual", importance: float = 0.7
    ) -> dict[str, Any]:
        if self.config.get("agent_tools_enable_memorize_tool", False) is False:
            return {"ok": False, "error": "主动记忆写入工具未启用（请在配置中开启）。"}
        clean = str(content or "").strip()[:1000]
        if not clean:
            return {"ok": False, "error": "记忆内容不能为空。"}
        imp = max(0.0, min(1.0, float(importance)))
        ttl_days, decay = compute_ttl(atom_type, imp)
        tok = str(self.config.get("tokenizer", "builtin"))
        rec = MemoryRecord(
            umo=umo,
            persona_id=persona_id,
            atom_type=str(atom_type or "factual").strip().lower(),
            content=clean,
            importance=imp,
            confidence=0.85,
            decay_type=decay.value,
            ttl_days=ttl_days,
        )
        saved = await self.store.arun(lambda: self.store.add_memory(rec, indexed_tokens=index_text(clean, tokenizer=tok)))
        return {"ok": True, "memory_id": saved.id, "content": saved.content}

    async def tool_query_group_social(self, umo: str, member_id: str = "") -> dict[str, Any]:
        def _query() -> dict[str, Any]:
            rel = self.store.relations.paginate_relations(umo, member_id=member_id.strip(), limit=10, offset=0)
            traits = self.store.traits.paginate_traits(umo, member_id=member_id.strip(), status="active", limit=10, offset=0)
            return {
                "ok": True,
                "relations_total": rel["total"],
                "relations": rel["items"],
                "top_members": rel["top_members"][:6],
                "traits": traits["items"],
            }

        return await self.store.arun(_query)

    async def tool_query_group_chronicle(self, umo: str, query: str = "", kind: str = "culture") -> dict[str, Any]:
        clean_kind = str(kind or "culture").strip().lower()
        clean_q = str(query or "").strip()
        if clean_kind == "biography" and clean_q:
            bio = await self.chronicle.compile_biography(umo, clean_q)
            return {"ok": True, "kind": "biography", "biography": bio.to_dict()}

        def _query() -> dict[str, Any]:
            if clean_kind == "events":
                evs = self.cstore.list_events(umo, status="admitted", limit=30)
                if clean_q:
                    evs = [e for e in evs if clean_q.casefold() in (e.title + e.detail).casefold()]
                return {"ok": True, "kind": "events", "items": [e.to_dict() for e in evs[:10]]}
            items = self.cstore.list_culture(umo, status="approved", limit=50)
            if clean_q:
                items = [c for c in items if clean_q.casefold() in (c.name + c.meaning).casefold()]
            return {"ok": True, "kind": "culture", "items": [c.to_dict() for c in items[:10]]}

        return await self.store.arun(_query)

    @staticmethod
    def command_catalog() -> list[dict[str, str]]:
        """Metadata list of registered commands & LLM tools for admin visibility."""
        return [
            {"kind": "command", "name": "/记忆", "aliases": "/记忆状态", "description": "查看当前群记忆、证据、学习与群史统计"},
            {"kind": "command", "name": "/搜索记忆", "aliases": "/查记忆", "description": "按关键词执行混合召回检索记忆"},
            {"kind": "command", "name": "/遗忘", "aliases": "/忘掉记忆", "description": "按编号遗忘指定记忆"},
            {"kind": "command", "name": "/学习状态", "aliases": "/群关系", "description": "查看群学习特征与成员互动亲密榜"},
            {"kind": "command", "name": "/关系图", "aliases": "/群关系图", "description": "渲染本群核心圈层或个人关系星图高清 PNG"},
            {"kind": "command", "name": "/群史", "aliases": "/群史记", "description": "查看或编纂本群史记卷宗"},
            {"kind": "command", "name": "/小传", "aliases": "/列传, /人物传", "description": "查看个人或指定成员的小记/小传/列传"},
            {"kind": "command", "name": "/群梗", "aliases": "/群文化", "description": "检索或浏览本群黑话与梗词典"},
            {"kind": "command", "name": "/那年今日", "aliases": "", "description": "查看群史记中的历史同日事件"},
            {"kind": "command", "name": "/隐私隐藏", "aliases": "/隐私恢复", "description": "即时隐藏或恢复个人记忆与群史档案"},
            {"kind": "llm_tool", "name": "memory_recall", "aliases": "", "description": "LLM 主动混合检索长期记忆与原文证据"},
            {"kind": "llm_tool", "name": "memory_store", "aliases": "", "description": "LLM 主动写入结构化长期记忆"},
            {"kind": "llm_tool", "name": "query_group_social", "aliases": "", "description": "LLM 查询群成员社交关系、亲密度与学习特征"},
            {"kind": "llm_tool", "name": "query_group_chronicle", "aliases": "", "description": "LLM 查询群文化词典、群史大事或人物传记"},
        ]
