"""Live Horizons sharing permissions for the World intent ledger."""

from __future__ import annotations

import time
from typing import Any

from chat_dynamics.sdk.growth import group_id, group_scope


class ReadingPermissions:
    """Take a fresh subscription snapshot for each query, claim or delivery check."""

    def __init__(self, store: Any, horizons: Any) -> None:
        self.store = store
        self.horizons = horizons
        saved = store.get_internal_state("horizons_opt_outs", {})
        self.mutes = {
            str(scope): {str(t).strip().casefold() for t in topics if str(t).strip()}
            for scope, topics in saved.items() if isinstance(topics, list)
        } if isinstance(saved, dict) else {}
        self.by_group: dict[str, set[str]] = {}
        for scope, topics in self.mutes.items():
            if group_scope(scope):
                self.by_group.setdefault(group_id(scope), set()).update(topics)

    def _allowed(self, target: str, content: str) -> bool:
        if not target:
            return False
        if self.horizons is not None and (
            not self.horizons.is_proactive_allowed(target) or not self.horizons.is_session_allowed(target)
        ):
            return False
        return not any(t == "*" or t in content for t in self.muted(target))

    def muted(self, target: str, gid: str = "") -> set[str]:
        scopes = {target, "global", gid} - {""}
        if group_scope(target):
            gid = group_id(target)
            scopes.update((gid, target.rsplit(":", 1)[-1]))
            if target.count(":") == 2:
                adapter = target.split(":", 1)[0]
                scopes.update((f"{adapter}:GroupMessage:{gid}", f"{adapter}:group:{gid}"))
        muted = {t for scope in scopes for t in self.mutes.get(scope, ())}
        if ":" not in target:
            # A legacy bare group has no adapter binding. Never use it to
            # bypass a same-number opt-out on a concrete session.
            muted.update(self.by_group.get(target, ()))
        return muted

    def allows(self, item: dict, note: Any, *, umo: str = "", gid: str = "", revoke: bool = False) -> bool:
        if note and note.visibility != "public":
            return False
        targets = item.get("target_umos") or [item.get("target_umo")]
        if not isinstance(targets, list) or not all(isinstance(t, str) and t.strip() for t in targets):
            return False
        text = [item.get("topic"), item.get("draft_text")]
        if note:
            text.extend((note.title, note.digest, note.reflection, note.creator))
        content = " ".join(str(t or "") for t in text).casefold()
        scope = str(item.get("audience_scope") or "")
        allowed = [t for t in targets if self._allowed(t, content) and scope in {
            "", "free", f"umo:{t}", f"group:{group_id(t)}", f"group:{t.rsplit(':', 1)[-1]}",
        }]
        if revoke and allowed != targets:
            self._restrict(item, allowed)
        if not allowed:
            return False
        if umo:
            # Older producers sometimes supplied a bare group as the target.
            # In that case also check the exact host session chosen by Core.
            if umo not in allowed and (not gid or gid not in allowed):
                return False
            if not self._allowed(umo, content):
                return False
        if allowed != targets:
            item.update(target_umo=allowed[0], target_umos=allowed, target_umos_json=self.store.dumps_json(allowed))
        return True

    def _restrict(self, item: dict, targets: list[str]) -> None:
        # Narrow an explicit multi-target audience, never convert an empty one to "free".
        args = (time.time(), item["intent_id"], item["persona_id"])
        where = ("updated_at=? WHERE intent_id=? AND persona_id=? AND source='reading' "
                 "AND status IN ('pending','deferred','claimed')")
        if targets:
            self.store.execute(
                "UPDATE outreach_intents SET target_umo=?, target_umos_json=?, " + where,
                (targets[0], self.store.dumps_json(targets), *args),
            )
        else:
            self.store.execute(
                "UPDATE outreach_intents SET status='cancelled', drop_reason='reading_sharing_disabled', "
                "claimed_at=0, claimed_by='', claimed_umo='', " + where, args,
            )

    def cancel_disallowed(self) -> None:
        """Apply subscription changes even when Core is off or no cycle runs before opt-in."""
        with self.store.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            items = self.store.fetchall(
                "SELECT * FROM outreach_intents WHERE source='reading' "
                "AND status IN ('pending','deferred','claimed') AND (expires_at=0 OR expires_at>?)",
                (time.time(),),
            )
            for item in items:
                item["target_umos"] = self.store.loads_json(item["target_umos_json"], [])
                ref = item["source_ref"] or item["source_event_id"]
                note = self.store.get_note(item["persona_id"], ref) if self.mutes and ref else None
                self.allows(item, note, revoke=True)
