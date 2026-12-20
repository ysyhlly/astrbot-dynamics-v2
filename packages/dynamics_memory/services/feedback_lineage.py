"""Read-only checks for feedback used by prompts, lessons and exports."""

from __future__ import annotations

import json
from types import SimpleNamespace

from .feedback_quality import FeedbackVisibility, visible
from .speaker_recall import is_group_umo, is_private_umo


def source_ids(raw):
    if not isinstance(raw, list) or any(type(i) is not int or not 0 < i < 2**63 for i in raw):
        raise ValueError("Invalid feedback sources")
    return set(raw)


def _manual(row):
    actor = row["actor"].strip().lower()
    reason = row["reason"].strip().lower()
    if "distill" in reason or "review" in reason or "提炼" in reason:
        return False
    return actor in {"admin", "manual", "human", "operator"} or reason in {"manual", "manual_create", "seed"}


def check_move(store, lesson, destination):
    if lesson.umo and not is_group_umo(lesson.umo):
        raise ValueError("Conversation-local lessons cannot be transferred")
    if destination and (not is_group_umo(destination) or lesson.umo):
        raise ValueError("Cannot move lessons between conversations")
    if not FeedbackLineage(store).lesson(lesson.to_dict(), lesson.umo):
        raise ValueError("Lesson has unavailable sources")


class FeedbackLineage:
    """Request-local cache. Verify the full graph, including previous revisions.

    A case can use a lesson that later absorbs that same case. Walk each node
    once per traversal rather than assuming a tree or recursing on cycles.
    """

    def __init__(self, store):
        self.store = store
        self.visibility = FeedbackVisibility(store)
        self._nodes = {}
        self._safe = set()

    def case(self, rec, *, persona_id=""):
        return self._check(("case", rec.id, rec.umo, persona_id or rec.persona_id))

    def lesson(self, row, target, *, persona_id=""):
        return self._check(("lesson", row["id"], target, persona_id or None))

    def _check(self, root):
        pending = [root]
        seen = set()
        try:
            while pending:
                kind, key, target, persona = pending.pop()
                node = kind, key
                if node not in self._nodes:
                    load = self._case if kind == "case" else self._lesson
                    self._nodes[node] = load(key)
                result = self._nodes[node]
                if result is None:
                    return False
                umo, owner, edges = result
                # Scope and persona belong to the incoming edge. Even a previously
                # verified node must be checked against each new consumer.
                if owner and persona is not None and owner != persona:
                    return False
                if kind == "case" and not target:
                    if not is_group_umo(umo) or not all(s.strip() for s in umo.split(":", 2)):
                        return False
                elif umo and umo != target:
                    return False
                if node in seen or node in self._safe:
                    continue
                seen.add(node)
                pending.extend(edges)
        except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            return False
        self._safe.update(seen)
        return True

    def _case(self, key):
        row = self.store.fetchone("SELECT * FROM utterance_feedback WHERE id=?", (key,))
        if not row:
            return None
        evidence = source_ids(json.loads(row["evidence_ids_json"]))
        cases = source_ids(json.loads(row["injected_case_ids_json"]))
        lessons = source_ids(json.loads(row["injected_lesson_ids_json"]))
        # Decode only the projection used by visibility, without the general
        # codec's fallback to empty lists for unreadable source snapshots.
        snapshots = {}
        for field in ("history_messages", "reaction_window", "emoji_reactions"):
            entries = json.loads(row[field + "_json"])
            if not isinstance(entries, list) or not all(isinstance(r, dict) for r in entries):
                return None
            snapshots[field] = entries
        rec = SimpleNamespace(
            umo=row["umo"], persona_id=row["persona_id"], is_private=row["is_private"],
            target_member_id=row["target_member_id"], user_prompt=row["user_prompt"], status=row["status"],
            evidence_ids=evidence, bot_evidence_id=row["bot_evidence_id"], **snapshots,
        )
        if rec.is_private and not is_private_umo(rec.umo):
            return None
        if not rec.umo.strip() or not visible(self.store, rec, visibility=self.visibility):
            return None
        if "[expression_feedback]" in rec.user_prompt and not (cases or lessons):
            return None
        edges = [("case", i, rec.umo, rec.persona_id) for i in cases]
        edges.extend(("lesson", i, rec.umo, rec.persona_id) for i in lessons)
        return rec.umo, rec.persona_id, edges

    def _lesson(self, key):
        row = self.store.fetchone("SELECT * FROM expression_lessons WHERE id=?", (key,))
        if not row or row["status"] == "hidden":
            return None
        local = row["scope_type"] == "group"
        if local and not row["umo"].strip():
            return None
        if row["member_id"] and row["member_id"] in self.visibility.hidden(row["umo"]):
            return None
        history = self.store.fetchall(
            "SELECT * FROM expression_lesson_revisions WHERE lesson_id=? ORDER BY revision", (key,)
        )
        if not history or len(history) != row["revision"]:
            return None
        ids = source_ids(json.loads(row["source_feedback_ids_json"]))
        latest = history[-1]
        if (latest["scope_type"], latest["umo"]) != (row["scope_type"], row["umo"]):
            return None
        current = ids.copy()
        for n, rev in enumerate(history, 1):
            if rev["revision"] != n:
                return None
            refs = source_ids(json.loads(rev["source_feedback_ids_json"]))
            if n == len(history) and refs != current:
                return None
            if rev["scope_type"] == "group":
                if not rev["umo"] or (rev["umo"] != row["umo"] and not is_group_umo(rev["umo"])):
                    return None
            elif rev["scope_type"] != "persona_global" or rev["umo"]:
                return None
            if not refs and (not local or rev["scope_type"] == "persona_global") and not _manual(rev):
                return None
            ids.update(refs)
        if not local and (row["umo"] or row["member_id"]):
            return None
        persona = row["persona_id"]
        edges = [("case", i, row["umo"], persona) for i in ids]
        # Old approval code could mistake evidence IDs for feedback IDs.
        for review in self.store.fetchall(
            "SELECT umo,persona_id,payload_json,evidence_ids_json FROM review_queue WHERE kind='expression_lesson' AND target_id=?", (str(key),)
        ):
            origin = review["umo"]
            if origin != row["umo"] and not is_group_umo(origin):
                return None
            payload = json.loads(review["payload_json"])
            refs = source_ids(payload.get("source_feedback_ids"))
            if not refs or any(p and p != persona for p in (review["persona_id"], payload.get("persona_id"))):
                return None
            evidence = source_ids(json.loads(review["evidence_ids_json"]))
            if not self.visibility.evidence(origin, persona, evidence):
                return None
            edges.extend(("case", i, origin, persona) for i in refs)
        return row["umo"], persona, edges
