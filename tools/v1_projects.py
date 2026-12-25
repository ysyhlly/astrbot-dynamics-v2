"""Resolve v1 scene stories and their linked carrier notes without positional project IDs."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from .v1_common import _loads, _open_ro, _tables, _to_epoch


def _story_key(doc: dict[str, Any]) -> str:
    # Old imports generated the outer timestamps at import time when absent.
    body = {k: v for k, v in doc.items() if k not in {"project_id", "created_at", "updated_at"}}
    if body.get("title") == doc.get("project_id"):
        body["title"] = ""
    return json.dumps(body, sort_keys=True, ensure_ascii=False)


def reuse_positional_stories(target: Path, stories: dict[str, list], notes: dict[str, list]) -> dict[str, str]:
    """Reuse only matching historical imports. Never rename or replace a v2 work."""
    owners: dict[str, str] = {}
    legacy: dict[str, list[str]] = {}
    if not target.exists() or not stories:
        return owners
    with _open_ro(target) as db:
        if "creative_projects" not in _tables(db):
            return owners
        for old_id, pid, raw in db.execute(
            "SELECT project_id,persona_id,project_json FROM creative_projects WHERE project_id GLOB 'proj_[0-9]*'"
        ):
            doc = _loads(raw, {})
            if (old_id.removeprefix("proj_").isdigit() and doc.get("kind") == "story" and "total_chars" in doc
                    and doc.get("project_id") == old_id and doc.get("persona_id") == pid):
                owners[old_id] = pid
                legacy.setdefault(_story_key(doc), []).append(old_id)
    if not legacy:
        return owners
    for pid, projects in stories.items():
        replacements = {}
        for project in projects:
            generated = project["project_id"]
            if generated.startswith("proj_v1_") and (matches := legacy.get(_story_key(project))):
                replacements[generated] = project["project_id"] = matches.pop()
        for note in notes.get(pid, []):
            if note.get("linked_project_id") in replacements:
                note["linked_project_id"] = replacements[note["linked_project_id"]]
    return owners


def repair_positional_links(existing: list, incoming: list, pid: str, owners: dict[str, str]) -> int:
    """Repair an unchanged v1 note only if the old positional ID belongs to another persona."""
    if not owners:
        return 0
    by_id = {note["id"]: note for note in incoming}
    repaired = 0
    for idx, note in enumerate(existing):
        old = note.get("linked_project_id")
        if not isinstance(old, str) or old not in owners or owners[old] == pid:
            continue
        candidate = by_id.get(note.get("id"))
        if not candidate or not candidate["linked_project_id"].startswith("proj_v1_"):
            continue
        corrected = {**note, "linked_project_id": candidate["linked_project_id"]}
        if corrected == candidate:
            existing[idx] = corrected
            repaired += 1
    return repaired


def _project_entries(raw, persona_id: str, source_identity: str):
    if isinstance(raw, dict):
        pairs = raw.items()
    elif isinstance(raw, list):
        pairs = (("", item) for item in raw)
    else:
        return
    occurrences: Counter[str] = Counter()
    for key, item in pairs:
        if not isinstance(item, dict):
            continue
        explicit = str(item.get("id") or item.get("project_id") or key or "").strip()
        if explicit:
            yield explicit, item
            continue
        # Exclude changing progress and timestamps. Identical anonymous
        # works retain their multiplicity without depending on list order.
        identity = {k: item[k] for k in ("title", "created_at", "outline", "kind") if k in item}
        stable = json.dumps(
            ["world_scene_state", persona_id, source_identity, identity or item],
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        digest = hashlib.sha256(stable.encode()).hexdigest()[:32]
        occurrences[digest] += 1
        suffix = "" if occurrences[digest] == 1 else f"_{occurrences[digest]}"
        yield f"proj_v1_{digest}{suffix}", item


def _extract_world_works_and_notes(
    scene_state: dict[str, Any], persona_id: str, *, source_identity: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve v1 `world_scene_state.state` projects + carrier notes/documents into rich v2 records."""
    items_map = scene_state.get("items") if isinstance(scene_state.get("items"), dict) else {}
    note_lookup: dict[tuple[str, str], dict[str, Any]] = {}
    note_by_id: dict[str, dict[str, Any]] = {}
    all_notes: list[dict[str, Any]] = []

    for item_id, item in items_map.items():
        if not isinstance(item, dict):
            continue
        carrier_name = str(item.get("name") or item.get("kind") or item_id)
        for bucket in ("notes", "documents"):
            for entry in item.get(bucket) or ():
                if not isinstance(entry, dict):
                    continue
                nid = str(entry.get("id") or entry.get("record_id") or "")
                text = str(entry.get("text") or entry.get("content") or "").strip()
                if not nid and not text:
                    continue
                rec = {
                    "id": nid or hashlib.sha256(f"{item_id}:{text}".encode()).hexdigest()[:16],
                    "carrier_id": str(item_id),
                    "carrier": carrier_name,
                    "title": str(entry.get("title") or "未命名记录"),
                    "text": text,
                    "created_at": _to_epoch(entry.get("created_at")),
                    "linked_project_id": "",
                }
                note_lookup[(str(item_id), rec["id"])] = rec
                note_by_id[rec["id"]] = rec
                all_notes.append(rec)

    def _resolve_ref(ref: Any) -> dict[str, Any] | None:
        if not isinstance(ref, dict):
            return None
        iid = str(ref.get("item_id") or "")
        rid = str(ref.get("record_id") or ref.get("note_id") or "")
        return note_lookup.get((iid, rid)) or note_by_id.get(rid)

    resolved_projects: list[dict[str, Any]] = []
    for proj_id, p in _project_entries(scene_state.get("projects"), persona_id, source_identity):
        title = str(p.get("title") or proj_id)
        chapters: list[dict[str, Any]] = []
        used_note_ids: set[str] = set()
        carrier_name = ""

        # 1. Outline / concept
        outline_text = ""
        outline_ref = p.get("outline")
        if isinstance(outline_ref, str):
            outline_text = outline_ref.strip()
        elif (onote := _resolve_ref(outline_ref)) is not None:
            outline_text = onote["text"]
            onote["linked_project_id"] = proj_id
            used_note_ids.add(onote["id"])
            carrier_name = carrier_name or onote["carrier"]
            chapters.append({
                "index": 0, "section": 0, "title": "构思与大纲", "stage": "concept",
                "carrier_name": onote["carrier"], "note_id": onote["id"],
                "text": outline_text, "created_at": onote["created_at"],
            })

        # 2. Structured parts (draft + revision)
        parts_out: list[dict[str, Any]] = []
        for part in p.get("parts") or ():
            if not isinstance(part, dict):
                continue
            sec = int(part.get("number") or part.get("section") or (len(parts_out) + 1))
            dnote = _resolve_ref(part.get("draft"))
            rnote = _resolve_ref(part.get("revision"))
            draft_text = dnote["text"] if dnote else ""
            rev_text = rnote["text"] if rnote else ""
            part_carrier = (rnote["carrier"] if rnote else "") or (dnote["carrier"] if dnote else "") or carrier_name
            carrier_name = carrier_name or part_carrier
            if dnote:
                dnote["linked_project_id"] = proj_id
                used_note_ids.add(dnote["id"])
                chapters.append({
                    "index": len(chapters), "section": sec, "title": f"第 {sec} 段（初稿）", "stage": "draft",
                    "carrier_name": dnote["carrier"], "note_id": dnote["id"],
                    "text": draft_text, "created_at": dnote["created_at"],
                })
            if rnote:
                rnote["linked_project_id"] = proj_id
                used_note_ids.add(rnote["id"])
                chapters.append({
                    "index": len(chapters), "section": sec, "title": f"第 {sec} 段（修订稿）", "stage": "revision",
                    "carrier_name": rnote["carrier"], "note_id": rnote["id"],
                    "text": rev_text, "created_at": rnote["created_at"],
                })
            parts_out.append({
                "section": sec,
                "title": str(part.get("title") or f"第 {sec} 段"),
                "draft": draft_text,
                "revision": rev_text,
                "text": rev_text or draft_text,
                "draft_note_id": dnote["id"] if dnote else "",
                "revision_note_id": rnote["id"] if rnote else "",
                "carrier_name": part_carrier,
                "created_at": dnote["created_at"] if dnote else _to_epoch(p.get("created_at")),
                "revised_at": rnote["created_at"] if rnote else 0.0,
            })

        # 3. Any extra records linked to this project not already covered
        for rec_ref in p.get("records") or ():
            rnote = _resolve_ref(rec_ref)
            if rnote and rnote["id"] not in used_note_ids:
                rnote["linked_project_id"] = proj_id
                used_note_ids.add(rnote["id"])
                carrier_name = carrier_name or rnote["carrier"]
                chapters.append({
                    "index": len(chapters), "section": int(rec_ref.get("section") or 0),
                    "title": rnote["title"], "stage": "note",
                    "carrier_name": rnote["carrier"], "note_id": rnote["id"],
                    "text": rnote["text"], "created_at": rnote["created_at"],
                })

        if not carrier_name and p.get("last_item_id") in items_map:
            carrier_name = str(items_map[p["last_item_id"]].get("name") or "")
        total_chars = sum(len(ch["text"]) for ch in chapters)
        created_ts = _to_epoch(p.get("created_at"))
        updated_ts = _to_epoch(p.get("updated_at") or p.get("finished_at"), created_ts)
        resolved_projects.append({
            "project_id": proj_id,
            "persona_id": persona_id,
            "kind": "story",
            "title": title,
            "outline": outline_text,
            "status": str(p.get("status") or "active"),
            "stage": str(p.get("stage") or "draft"),
            "target_parts": int(p.get("target_parts") or max(1, len(parts_out))),
            "carrier_name": carrier_name or "随身素描本",
            "total_chars": total_chars,
            "parts": parts_out,
            "chapters": chapters,
            "revision": int(p.get("revision") or 1),
            "created_at": created_ts,
            "updated_at": updated_ts,
        })

    return resolved_projects, all_notes
