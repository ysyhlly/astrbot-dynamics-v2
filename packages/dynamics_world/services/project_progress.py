"""Project status only. Never read chapter text, titles, private goals or carrier notes."""
from __future__ import annotations

import time
from datetime import datetime

from chat_dynamics.sdk.project_progress import addressed, attach_progress


def public_stage(world, pid, umo, gid, *, now=None):
    if not world.horizons.is_session_allowed(umo) or any(
        world.commands.is_opted_out(key) for key in (umo, gid, "global")
    ):
        return {}
    if any(topic in {"小说", "创作", "作品", "写作"} for key in (umo, gid, "global")
           for topic in world.commands.muted_topics(key)):
        return {}
    # Legacy World stories have a persona-wide stage. A scoped/private project
    # or a goal link never inherits that visibility. Exclude ambiguous legacy kinds.
    rows = world.store.fetchall("""
        SELECT p.stage,p.updated_at FROM creative_projects p
        WHERE p.persona_id=? AND p.status IN ('active','completed')
        AND json_valid(p.project_json) AND json_extract(p.project_json,'$.kind')='story'
        AND json_extract(p.project_json,'$.persona_id')=p.persona_id
        AND json_extract(p.project_json,'$.project_id')=p.project_id
        AND p.stage IN ('draft','outline','revision','ready','completed')
        AND p.stage=json_extract(p.project_json,'$.stage')
        AND (p.status='completed')=(p.stage='completed')
        AND COALESCE(json_extract(p.project_json,'$.visibility'),'public') IN ('public','conversation')
        AND COALESCE(json_extract(p.project_json,'$.umo'),'') IN ('',?)
        AND COALESCE(json_extract(p.project_json,'$.group_id'),'') IN ('',?)
        AND COALESCE(json_extract(p.project_json,'$.is_private'),0)=0
        AND COALESCE(json_extract(p.project_json,'$.share_blocked'),0)=0
        AND p.project_id NOT LIKE 'commit_%' AND p.project_id NOT LIKE 'cmt_%'
        AND NOT EXISTS (SELECT 1 FROM autonomy_goals g WHERE g.project_id=p.project_id)
        ORDER BY p.updated_at DESC LIMIT 2
    """, (pid, umo, gid))
    if not rows:
        return {}
    ts = time.time() if now is None else now
    stamp = float(rows[0]["updated_at"])
    if not 0 < stamp <= ts or (len(rows) > 1 and rows[1]["updated_at"] == stamp):
        return {}
    return {"stage": rows[0]["stage"], "date": datetime.fromtimestamp(stamp).strftime("%Y-%m-%d"),
            "stale": ts - stamp > 86400}


async def finalize_progress(world, ctx):
    if world._is_enabled() and addressed(ctx) and ctx.persona_id == world._resolve_event_persona(ctx.persona_id):
        facts = await world.store.arun(lambda: public_stage(world, ctx.persona_id, ctx.umo, ctx.group_id))
        attach_progress(ctx, facts)
    return ctx
