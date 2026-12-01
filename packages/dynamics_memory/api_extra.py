"""Learning & Group Chronicle REST routes for dynamics_memory (split from api.py to stay <= 600L)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import ExtensionHandle

from .defaults import API_PREFIX, CHRONICLE_EVENT_KINDS, CULTURE_KINDS
from .models import BiographyResult, ChronicleEvent, CultureEntry
from .services import (
    ChronicleService,
    LearningService,
    MemoryCommandSuite,
    build_social_graph,
    encode_avatar_data_urls,
    fetch_qq_avatars,
)
from .store import ChronicleStore, UnifiedMemoryStore


def register_learning_chronicle_api(
    handle: ExtensionHandle,
    store: UnifiedMemoryStore,
    chronicle_store: ChronicleStore,
    learning: LearningService,
    chronicle: ChronicleService,
    *,
    extract_args: Callable[..., dict[str, Any]],
    as_bool: Callable[[Any, bool], bool],
    as_int: Callable[[Any, int], int],
) -> None:
    """Register all Learning (traits/revisions/members/redlines) & Chronicle (CRUD/privacy) routes."""

    # ---- Learning: Traits, Revisions, Members, Redlines -------------------

    async def list_traits(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        return await store.arun(
            lambda: store.traits.paginate_traits(
                umo=str(q.get("umo", "")).strip(),
                persona_id=str(q.get("persona_id", "")).strip(),
                member_id=str(q.get("member_id", "")).strip(),
                category=str(q.get("category", "")).strip(),
                status=str(q.get("status", "active")).strip(),
                query=str(q.get("q", q.get("query", ""))).strip(),
                limit=max(1, min(as_int(q.get("limit"), 50), 200)),
                offset=max(0, as_int(q.get("offset"), 0)),
            )
        )

    async def create_trait(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        umo = str(q.get("umo", "")).strip()
        category = str(q.get("category", "")).strip()
        trait_key = str(q.get("trait_key", "")).strip()
        if not umo or not category or not trait_key:
            raise ValueError("'umo', 'category', and 'trait_key' are required.")
        raw_val = q.get("value")
        value = raw_val if isinstance(raw_val, dict) else {"text": str(raw_val or "")}
        raw_eids = q.get("evidence_ids") if isinstance(q.get("evidence_ids"), list) else []
        eids = [as_int(i, 0) for i in raw_eids if as_int(i, 0) > 0]
        return await store.arun(
            lambda: learning.create_manual_trait(
                umo=umo,
                persona_id=str(q.get("persona_id", "")).strip(),
                category=category,
                trait_key=trait_key,
                value=value,
                member_id=str(q.get("member_id", "")).strip(),
                evidence_ids=eids,
                reason=str(q.get("reason", "admin_manual")).strip() or "admin_manual",
                auto_approve=as_bool(q.get("auto_approve"), True),
                actor=str(q.get("actor", "admin")).strip() or "admin",
            )
        )

    async def update_trait(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        trait_id = as_int(q.get("trait_id"), 0)
        if trait_id <= 0:
            raise ValueError("trait_id (>0) is required.")
        raw_val = q.get("value")
        value = (
            raw_val
            if isinstance(raw_val, dict)
            else ({"text": str(raw_val)} if raw_val is not None else None)
        )
        status = str(q["status"]).strip() if q.get("status") is not None else None
        reason = str(q.get("reason", "manual_edit")).strip() or "manual_edit"
        actor = str(q.get("actor", "admin")).strip() or "admin"
        return await store.arun(
            lambda: learning.update_trait(trait_id, value=value, status=status, reason=reason, actor=actor)
        )

    async def delete_trait(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        trait_id = as_int(q.get("trait_id"), 0)
        if trait_id <= 0:
            raise ValueError("trait_id (>0) is required.")
        deleted = await store.arun(lambda: store.traits.delete_trait(trait_id))
        return {"deleted": deleted, "trait_id": trait_id}

    async def list_trait_revisions(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        trait_id = as_int(q.get("trait_id"), 0)
        if trait_id <= 0:
            raise ValueError("trait_id (>0) is required.")
        trait = await store.arun(lambda: store.get_trait(trait_id))
        revisions = await store.arun(lambda: store.list_trait_revisions(trait_id))
        return {"trait": trait.to_dict() if trait else None, "revisions": revisions}

    async def rollback_trait(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        trait_id = as_int(q.get("trait_id"), 0)
        if trait_id <= 0:
            raise ValueError("trait_id (>0) is required.")
        target_rev = q.get("target_revision")
        parsed_rev = as_int(target_rev, 0) if target_rev is not None else None
        actor = str(q.get("actor", "admin")).strip() or "admin"
        trait = await store.arun(lambda: learning.rollback_trait(trait_id, target_revision=parsed_rev, actor=actor))
        revisions = await store.arun(lambda: store.list_trait_revisions(trait_id))
        return {"trait": trait, "revisions": revisions}

    async def list_members(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        umo = str(q.get("umo", "")).strip()
        lim = max(1, min(as_int(q.get("limit"), 50), 200))
        off = max(0, as_int(q.get("offset"), 0))

        def _query() -> dict[str, Any]:
            page = store.traits.list_member_profiles(umo, limit=lim, offset=off)
            for p in page["items"]:
                grade = chronicle.evaluate_member_tier(p["umo"], p["member_id"])
                p["biography_tier"] = grade["tier"]
                p["points"] = grade["points"]
                p["event_count"] = grade["event_count"]
                p["trait_count"] = len(p["traits"])
            return page

        return await store.arun(_query)

    async def list_relations(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        return await store.arun(
            lambda: store.relations.paginate_relations(
                umo=str(q.get("umo", "")).strip(),
                member_id=str(q.get("member_id", "")).strip(),
                query=str(q.get("q", q.get("query", ""))).strip(),
                limit=max(1, min(as_int(q.get("limit"), 50), 200)),
                offset=max(0, as_int(q.get("offset"), 0)),
            )
        )

    async def get_relations_graph(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        umo = str(q.get("umo", "")).strip()
        mode = str(q.get("mode", "group")).strip().lower()
        center_id = str(q.get("center_id", "")).strip()
        hops = 2 if as_int(q.get("hops"), 1) == 2 else 1
        top_n = max(10, min(as_int(q.get("top_n"), 36), 100))
        try:
            min_score = max(0.0, float(q.get("min_score", 0.0) or 0.0))
        except (TypeError, ValueError):
            min_score = 0.0
        tone = str(q.get("tone", "all")).strip() or "all"
        return await store.arun(
            lambda: build_social_graph(
                store,
                umo=umo,
                mode=mode,
                center_id=center_id,
                hops=hops,
                top_n=top_n,
                min_score=min_score,
                tone=tone,
            )
        )

    async def upsert_relation(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        umo = str(q.get("umo", "")).strip()
        member_a = str(q.get("member_a", "")).strip()
        member_b = str(q.get("member_b", "")).strip()
        if not umo or not member_a or not member_b:
            raise ValueError("'umo', 'member_a', and 'member_b' are required.")
        rel = await store.arun(
            lambda: store.relations.upsert_relation(
                umo,
                member_a,
                member_b,
                score=float(q.get("score", 0.0) or 0.0),
                hits=as_int(q.get("hits"), 0),
                friendly_score=float(q.get("friendly_score", 0.0) or 0.0),
                hostile_score=float(q.get("hostile_score", 0.0) or 0.0),
                directed_hits=as_int(q.get("directed_hits"), 0),
                reply_hits=as_int(q.get("reply_hits"), 0),
                at_hits=as_int(q.get("at_hits"), 0),
                active_days=as_int(q.get("active_days"), 0),
                reasons=str(q.get("reasons", "")),
            )
        )
        return {"relation": rel}

    async def get_redlines(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _ = extract_args(params, **kwargs)
        return await store.arun(learning.get_redlines)

    async def update_redlines(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        policy = str(q["policy"]) if q.get("policy") is not None else None
        custom = q.get("custom_phrases") if isinstance(q.get("custom_phrases"), list) else None
        return await store.arun(lambda: learning.update_redlines(policy=policy, custom_phrases=custom))

    # ---- Chronicle: Events, Volumes, Biographies, Culture, Privacy --------

    async def list_chronicle_events(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        items = await store.arun(
            lambda: chronicle_store.list_events(
                str(q.get("umo", "")).strip(),
                status=str(q.get("status", "admitted")).strip(),
                member_id=str(q.get("member_id", "")).strip(),
                limit=as_int(q.get("limit"), 100),
            )
        )
        return {"items": [e.to_dict() for e in items]}

    async def create_chronicle_event(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        umo = str(q.get("umo", "")).strip()
        title = str(q.get("title", "")).strip()[:80]
        detail = str(q.get("detail", "")).strip()[:1000]
        if not umo or not title or not detail:
            raise ValueError("'umo', 'title', and 'detail' are required.")
        kind = str(q.get("kind", "activity")).strip()
        if kind not in CHRONICLE_EVENT_KINDS:
            kind = "activity"
        ev = ChronicleEvent(
            umo=umo,
            kind=kind,
            title=title,
            detail=detail,
            importance=max(1, min(3, as_int(q.get("importance"), 1))),
            positive=as_bool(q.get("positive"), True),
            risk=as_bool(q.get("risk"), False),
            corroborated=as_bool(q.get("corroborated"), True),
            participants=list(q.get("participants") or []) if isinstance(q.get("participants"), list) else [],
            evidence_ids=[as_int(i, 0) for i in (q.get("evidence_ids") or []) if as_int(i, 0) > 0],
            status=str(q.get("status", "admitted")).strip() or "admitted",
        )
        saved = await store.arun(lambda: chronicle_store.add_event(ev))
        return {"event": saved.to_dict()}

    async def update_chronicle_event(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        event_id = as_int(q.get("event_id"), 0)
        if event_id <= 0:
            raise ValueError("event_id (>0) is required.")
        updated = await store.arun(
            lambda: chronicle_store.update_event(
                event_id,
                kind=q.get("kind"),
                title=q.get("title"),
                detail=q.get("detail"),
                importance=q.get("importance"),
                positive=q.get("positive"),
                risk=q.get("risk"),
                status=q.get("status"),
            )
        )
        if updated is None:
            raise KeyError(f"Chronicle event {event_id} not found.")
        return {"event": updated.to_dict()}

    async def delete_chronicle_event(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        event_id = as_int(q.get("event_id"), 0)
        if event_id <= 0:
            raise ValueError("event_id (>0) is required.")
        deleted = await store.arun(lambda: chronicle_store.delete_event(event_id))
        return {"deleted": deleted, "event_id": event_id}

    async def list_chronicle_volumes(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        vols = await store.arun(
            lambda: chronicle_store.list_volumes(str(q.get("umo", "")).strip(), limit=as_int(q.get("limit"), 20))
        )
        return {"items": [v.to_dict() for v in vols]}

    async def compile_volume(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        umo = str(q.get("umo", "")).strip()
        if not umo:
            raise ValueError("'umo' is required.")
        vol = await chronicle.compile_volume(
            umo,
            title=str(q.get("title", "")).strip(),
            since=float(q.get("since", 0.0) or 0.0),
            style=str(q.get("style", "official")).strip() or "official",
        )
        return {"volume": vol.to_dict()}

    async def update_volume(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        volume_id = as_int(q.get("volume_id"), 0)
        if volume_id <= 0:
            raise ValueError("volume_id (>0) is required.")
        updated = await store.arun(
            lambda: chronicle_store.update_volume(
                volume_id,
                title=str(q["title"]) if q.get("title") is not None else None,
                content=str(q["content"]) if q.get("content") is not None else None,
                style=str(q["style"]) if q.get("style") is not None else None,
            )
        )
        if updated is None:
            raise KeyError(f"Chronicle volume {volume_id} not found.")
        return {"volume": updated.to_dict()}

    async def delete_volume(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        volume_id = as_int(q.get("volume_id"), 0)
        if volume_id <= 0:
            raise ValueError("volume_id (>0) is required.")
        deleted = await store.arun(lambda: chronicle_store.delete_volume(volume_id))
        return {"deleted": deleted, "volume_id": volume_id}

    async def list_biographies(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        rows = await store.arun(lambda: chronicle_store.list_biographies(str(q.get("umo", "")).strip()))
        return {"items": rows}

    async def compile_biography(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        umo = str(q.get("umo", "")).strip()
        member_id = str(q.get("member_id", "")).strip()
        if not umo or not member_id:
            raise ValueError("'umo' and 'member_id' are required.")
        bio = await chronicle.compile_biography(
            umo,
            member_id,
            member_name=str(q.get("member_name", "")).strip(),
            style=str(q.get("style", "official")).strip() or "official",
            force=as_bool(q.get("force"), False),
        )
        return {"biography": bio.to_dict()}

    async def update_biography(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        umo = str(q.get("umo", "")).strip()
        member_id = str(q.get("member_id", "")).strip()
        content = str(q.get("content", "")).strip()
        if not umo or not member_id or not content:
            raise ValueError("'umo', 'member_id', and 'content' are required.")
        style = str(q.get("style", "official")).strip() or "official"
        grade = await store.arun(lambda: chronicle.evaluate_member_tier(umo, member_id))
        rev = await store.arun(lambda: chronicle_store.privacy_revision(umo))
        bio = BiographyResult(
            umo=umo,
            member_id=member_id,
            member_name=str(q.get("member_name") or member_id).strip(),
            tier=str(q.get("tier") or grade["tier"]).strip(),
            points=int(grade["points"]),
            event_count=int(grade["event_count"]),
            span_days=float(grade["span_days"]),
            style=style,
            content=content[:3000],
            hidden=False,
            privacy_revision=rev,
        )
        await store.arun(lambda: chronicle_store.save_biography(bio))
        return {"biography": bio.to_dict()}

    async def list_culture(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        items = await store.arun(
            lambda: chronicle_store.list_culture(
                str(q.get("umo", "")).strip(),
                status=str(q.get("status", "approved")).strip(),
                kind=str(q.get("kind", "")).strip(),
                limit=as_int(q.get("limit"), 100),
            )
        )
        return {"items": [c.to_dict() for c in items]}

    async def create_culture(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        umo = str(q.get("umo", "")).strip()
        name = str(q.get("name", "")).strip()[:80]
        meaning = str(q.get("meaning", "")).strip()[:400]
        if not umo or not name or not meaning:
            raise ValueError("'umo', 'name', and 'meaning' are required.")
        kind = str(q.get("kind", "slang")).strip()
        if kind not in CULTURE_KINDS:
            kind = "slang"
        entry = CultureEntry(
            umo=umo,
            name=name,
            kind=kind,
            meaning=meaning,
            usage=str(q.get("usage", "")).strip()[:200],
            aliases=[str(a).strip() for a in (q.get("aliases") or []) if str(a).strip()][:10],
            subjects=[str(s).strip() for s in (q.get("subjects") or []) if str(s).strip()][:20],
            evidence_ids=[as_int(i, 0) for i in (q.get("evidence_ids") or []) if as_int(i, 0) > 0],
            risk=as_bool(q.get("risk"), False),
            status=str(q.get("status", "approved")).strip() or "approved",
        )
        saved = await store.arun(lambda: chronicle_store.upsert_culture(entry))
        return {"culture": saved.to_dict()}

    async def update_culture(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        culture_id = as_int(q.get("culture_id"), 0)
        if culture_id <= 0:
            raise ValueError("culture_id (>0) is required.")
        updated = await store.arun(
            lambda: chronicle_store.update_culture(
                culture_id,
                name=q.get("name"),
                kind=q.get("kind"),
                meaning=q.get("meaning"),
                usage=q.get("usage"),
                aliases=q.get("aliases"),
                subjects=q.get("subjects"),
                risk=q.get("risk"),
                status=q.get("status"),
            )
        )
        if updated is None:
            raise KeyError(f"Culture entry {culture_id} not found.")
        return {"culture": updated.to_dict()}

    async def delete_culture(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        culture_id = as_int(q.get("culture_id"), 0)
        if culture_id <= 0:
            raise ValueError("culture_id (>0) is required.")
        deleted = await store.arun(lambda: chronicle_store.delete_culture(culture_id))
        return {"deleted": deleted, "culture_id": culture_id}

    async def list_privacy(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        umo = str(q.get("umo", "")).strip()
        items = await store.arun(lambda: chronicle_store.list_privacy_hides(umo))
        rev = await store.arun(lambda: chronicle_store.privacy_revision(umo)) if umo else 0
        return {"umo": umo, "privacy_revision": rev, "items": items}

    async def update_privacy(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        umo = str(q.get("umo", "")).strip()
        target_type = str(q.get("target_type", "")).strip()
        target_id = str(q.get("target_id", "")).strip()
        if not umo or not target_type or not target_id:
            raise ValueError("'umo', 'target_type', and 'target_id' are required.")
        if as_bool(q.get("hidden"), True):
            return await store.arun(
                lambda: chronicle.hide_privacy_target(
                    umo, target_type, target_id, actor=str(q.get("actor", "admin")), note=str(q.get("note", ""))
                )
            )
        return await store.arun(lambda: chronicle.unhide_privacy_target(umo, target_type, target_id))

    async def export_chronicle(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(params, **kwargs)
        umo = str(q.get("umo", "")).strip()
        kind = str(q.get("kind", "volume")).strip().lower()
        target_id = str(q.get("id", "")).strip()
        if kind not in {"volume", "biography"}:
            raise ValueError("kind must be 'volume' or 'biography'.")

        def _build() -> dict[str, Any]:
            if kind == "volume":
                vol = chronicle_store.get_volume(as_int(target_id, 0)) if target_id.isdigit() else None
                if vol is None:
                    vols = chronicle_store.list_volumes(umo, limit=1)
                    vol = vols[0] if vols else None
                if vol is None:
                    raise KeyError("Chronicle volume not found.")
                md = (
                    f"# {vol.title}\n\n"
                    f"> 卷号：第 {vol.volume_no} 卷 · 文风：{vol.style} · 收录事件：{len(vol.event_ids)} 件\n\n"
                    f"{vol.content}\n"
                )
                return {
                    "filename": f"chronicle_volume_{vol.volume_no}.md",
                    "markdown": md,
                    "kind": "volume",
                    "id": vol.id,
                    "title": vol.title,
                }

            row = None
            if target_id.isdigit():
                row = store.fetchone("SELECT * FROM chronicle_biographies WHERE id = ?", (int(target_id),))
            if row is None and target_id:
                sql = "SELECT * FROM chronicle_biographies WHERE member_id = ?" + (" AND umo = ?" if umo else "") + " ORDER BY updated_at DESC LIMIT 1"
                row = store.fetchone(sql, (target_id, umo) if umo else (target_id,))
            if row is None:
                bios = chronicle_store.list_biographies(umo)
                row = bios[0] if bios else None
            if row is None:
                raise KeyError("Chronicle biography not found.")
            m_id = str(row["member_id"])
            m_name = str(row["member_name"] or m_id)
            tier = str(row["tier"])
            md = (
                f"# {m_name} · {tier}\n\n"
                f"> 成员：{m_id} · 贡献分：{row['points']} · 正式事件：{row['event_count']} 件 · 跨度：{row['span_days']} 天\n\n"
                f"{row['content']}\n"
            )
            return {
                "filename": f"biography_{m_id}.md",
                "markdown": md,
                "kind": "biography",
                "id": int(row["id"]),
                "title": f"{m_name} · {tier}",
            }

        return await store.arun(_build)

    async def fetch_relation_avatars(body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        q = extract_args(body=body, **kwargs)
        raw_ids = q.get("member_ids")
        ids = [str(x).strip() for x in raw_ids] if isinstance(raw_ids, list) else []
        cache_dir = Path(store.db_path).parent / "avatar_cache"
        raw = await fetch_qq_avatars(cache_dir, ids[:100])
        return {"avatars": encode_avatar_data_urls(raw)}

    async def list_commands(params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        _ = extract_args(params, **kwargs)
        return {"items": MemoryCommandSuite.command_catalog()}

    routes = (
        ("GET", f"{API_PREFIX}/commands", list_commands, "查询记忆插件已注册聊天指令与 LLM 工具一览"),
        ("GET", f"{API_PREFIX}/traits", list_traits, "查询生效中的学习特征"),
        ("POST", f"{API_PREFIX}/traits/create", create_trait, "手动新增或提议学习特征（含人格红线校验）"),
        ("POST", f"{API_PREFIX}/traits/update", update_trait, "编辑学习特征并记录新版本"),
        ("POST", f"{API_PREFIX}/traits/delete", delete_trait, "删除学习特征"),
        ("GET", f"{API_PREFIX}/traits/revisions", list_trait_revisions, "查看学习特征版本历史与字段差异"),
        ("POST", f"{API_PREFIX}/traits/rollback", rollback_trait, "按版本回滚学习特征"),
        ("GET", f"{API_PREFIX}/members", list_members, "查询成员画像、社交关系与传记等级卡片"),
        ("GET", f"{API_PREFIX}/relations", list_relations, "查询群成员社交关系与亲密度榜单"),
        ("GET", f"{API_PREFIX}/relations/graph", get_relations_graph, "生成群核心圈层或个人星图关系图谱数据"),
        ("POST", f"{API_PREFIX}/relations/avatars", fetch_relation_avatars, "批量获取并缓存群成员 QQ 头像（Base64 Data URL）"),
        ("POST", f"{API_PREFIX}/relations/upsert", upsert_relation, "手动新增或更新成员社交关系分值"),
        ("GET", f"{API_PREFIX}/redlines", get_redlines, "获取人格红线规则与禁用指令词"),
        ("POST", f"{API_PREFIX}/redlines", update_redlines, "更新自定义人格红线规则"),
        ("GET", f"{API_PREFIX}/chronicle/events", list_chronicle_events, "查询群史记事件列表"),
        ("POST", f"{API_PREFIX}/chronicle/events/create", create_chronicle_event, "手动登记群史事件"),
        ("POST", f"{API_PREFIX}/chronicle/events/update", update_chronicle_event, "编辑、收录、驳回或归档群史事件"),
        ("POST", f"{API_PREFIX}/chronicle/events/delete", delete_chronicle_event, "删除群史事件"),
        ("GET", f"{API_PREFIX}/chronicle/volumes", list_chronicle_volumes, "查询已编纂群史卷宗"),
        ("POST", f"{API_PREFIX}/chronicle/volumes/compile", compile_volume, "编纂新的群史卷宗"),
        ("POST", f"{API_PREFIX}/chronicle/volumes/update", update_volume, "编辑群史卷宗标题与正文"),
        ("POST", f"{API_PREFIX}/chronicle/volumes/delete", delete_volume, "删除群史卷宗"),
        ("GET", f"{API_PREFIX}/chronicle/biographies", list_biographies, "查询已缓存成员传记"),
        ("POST", f"{API_PREFIX}/chronicle/biographies/compile", compile_biography, "编纂成员传记（小记/小传/列传）"),
        ("POST", f"{API_PREFIX}/chronicle/biographies/update", update_biography, "编辑保存成员传记正文"),
        ("GET", f"{API_PREFIX}/chronicle/export", export_chronicle, "导出群史卷宗或成员传记为 Markdown"),
        ("GET", f"{API_PREFIX}/chronicle/culture", list_culture, "查询群文化与梗词典"),
        ("POST", f"{API_PREFIX}/chronicle/culture/create", create_culture, "新增群文化或黑话词条"),
        ("POST", f"{API_PREFIX}/chronicle/culture/update", update_culture, "编辑、通过或驳回群文化词条"),
        ("POST", f"{API_PREFIX}/chronicle/culture/delete", delete_culture, "删除群文化词条"),
        ("GET", f"{API_PREFIX}/chronicle/privacy", list_privacy, "查询隐私隐藏名单"),
        ("POST", f"{API_PREFIX}/chronicle/privacy", update_privacy, "即时隐藏或恢复群史隐私对象"),
    )
    for method, path, fn, summary in routes:
        handle.register_api(method, path, fn, summary=summary)
