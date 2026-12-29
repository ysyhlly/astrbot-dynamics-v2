"""Room-bound reading projections. Administrative enumeration is intentionally separate."""
from __future__ import annotations

from typing import Any

from chat_dynamics.sdk.growth import group_scope

from ..store.reading_sources import source_available
from .intent_reading import ReadingPermissions


def visible_note(note, umo: str, sender_id: str = "") -> bool:
    if note.visibility == "public":
        return True
    return bool(note.visibility == "session" and umo and umo == note.origin_umo
                and (group_scope(umo) or (sender_id and note.origin_sender == sender_id)))


def project(horizons: Any, pid: str, umo: str, gid: str, sender_id: str = "") -> tuple[list, list, list]:
    permissions = ReadingPermissions(horizons.store, horizons)
    if not horizons.world_enabled or not horizons.is_session_allowed(umo):
        return [], [], []
    if umo and ":" in umo and gid and not group_scope(umo, gid):
        return [], [], []
    muted = permissions.muted(umo or gid, gid)
    if "*" in muted:
        return [], [], []

    def allowed(*fields: str) -> bool:
        combined = " ".join(fields).casefold()
        return not any(word in combined for word in muted)

    notes = [n for n in horizons.store.list_notes(pid, review_state="approved", limit=32)
             if visible_note(n, umo, sender_id) and allowed(n.title, n.digest, n.reflection, n.creator)]
    interests = [i for i in horizons.list_interests(pid) if allowed(i["topic"], i.get("summary", ""))]
    discussions = []
    scoped_notes = {n.note_id: n for n in notes}
    for d in horizons.store.list_discussions(pid, group_id=gid, status="open"):
        if d.group_id and d.group_id != gid:
            continue
        # Older in-process clients supply a matching bare room number only.
        legacy_room = not umo and bool(gid) and d.group_id == gid and group_scope(d.target_umo, gid)
        if d.target_umo and d.target_umo != umo and not legacy_room:
            continue
        if not allowed(d.topic, d.question):
            continue
        if d.note_id:
            note = scoped_notes.get(d.note_id) or horizons.store.get_note(pid, d.note_id)
            if not note or note.review_state != "approved" or not visible_note(note, umo, sender_id):
                continue
            if not allowed(note.title, note.digest, note.reflection, note.creator):
                continue
        discussions.append(d)
    return notes, interests, discussions


def submission_scope(candidate) -> dict:
    if candidate is None or candidate.source_id != "anli":
        return {}
    umo = str(candidate.meta.get("origin_umo") or "")
    sender = str(candidate.meta.get("origin_sender") or "")
    return {"visibility": "session" if umo and sender else "unconfirmed", "origin_umo": umo, "origin_sender": sender}


def publish(store, pid: str, note_id: str) -> dict:
    with store.reading_transaction():
        note = store.get_note(pid, note_id)
        if note is None:
            raise KeyError("Reading note not found")
        if note.review_state != "approved" or not source_available(store, note):
            raise ValueError("请先核实来源并通过内容审核")
        note.visibility = "public"
        store.save_note(note)
        return note.to_dict()
