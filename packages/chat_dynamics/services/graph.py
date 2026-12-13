"""Deterministic ConversationDAG and switchable Rerank/LLM multi-speaker attribution."""

from __future__ import annotations

import json
import logging
import math
import re
import time
from typing import Any

from ..defaults import (
    DEFAULT_DAG_MAX_NODES,
    DEFAULT_DAG_TTL_SECONDS,
    DEFAULT_RECIPIENT_GAP_SECONDS,
    DEFAULT_RECIPIENT_LIFETIME_SECONDS,
    DEFAULT_REPLY_HISTORY_MESSAGES,
    DEFAULT_TOPIC_WINDOW_SECONDS,
    DISCUSSION_LLM_SYSTEM_PROMPT,
    RERANK_HIGH_RULE_CONFIDENCE,
    RERANK_MARGIN,
    RERANK_THRESHOLD,
    RERANK_TIMEOUT_SECONDS,
    ROUTING_LLM_TIMEOUT_SECONDS,
)
from ..models import ConversationNode, RoutingResult, TopicRecord
from ..sdk import LLMGateway

logger = logging.getLogger("chat_dynamics.graph")

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]{1,2}", re.IGNORECASE)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_EDGE_KINDS = frozenset({"reply", "mention", "inferred_reply"})
_FILLER_RE = re.compile(r"^(?:嗯+|哦+|啊+|哈+|6+|ok|好的|行|收到|笑死|确实|对+|草+|\+1|[~～?？!！.\s]+)$", re.I)


def unwrap_fenced_json(text: str) -> str:
    raw = (text or "").strip()
    m = _FENCED_JSON_RE.search(raw)
    return m.group(1).strip() if m else raw


def _lexical_tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall((text or "").lower()))


def _matches_bot_name(text: str, name: str) -> bool:
    """Match bot nickname safely: ASCII tokens require word boundaries to avoid substring hits like 'AI' in 'email'."""
    clean = (name or "").strip()
    if not clean or not text:
        return False
    if clean.isascii() and any(ch.isalnum() for ch in clean):
        return re.search(rf"(?<![A-Za-z0-9_]){re.escape(clean)}(?![A-Za-z0-9_])", text, re.IGNORECASE) is not None
    return clean.lower() in text.lower()


class ConversationDAG:
    """Deterministic, cycle-safe per-UMO conversation graph with reply & topic links."""

    def __init__(
        self,
        umo: str,
        *,
        max_nodes: int = DEFAULT_DAG_MAX_NODES,
        ttl_seconds: float = DEFAULT_DAG_TTL_SECONDS,
    ) -> None:
        self.umo = umo
        self.max_nodes = max(16, int(max_nodes))
        self.ttl_seconds = max(60.0, float(ttl_seconds))
        self.nodes: dict[str, ConversationNode] = {}
        self.chronological_ids: list[str] = []
        self._order_dirty = False
        self._waiting_children: dict[str, set[str]] = {}
        self.topics: dict[str, TopicRecord] = {}

    def add_message(
        self,
        *,
        msg_id: str,
        user_id: str,
        sender_name: str,
        text: str,
        timestamp: float | None = None,
        reply_to_id: str = "",
        mentioned_users: list[str] | None = None,
        is_bot: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> ConversationNode:
        if msg_id in self.nodes:
            return self.nodes[msg_id]
        ts = time.time() if timestamp is None else float(timestamp)
        node = ConversationNode(
            msg_id=msg_id, user_id=user_id, sender_name=sender_name, text=text, timestamp=ts,
            reply_to_id=reply_to_id or "", mentioned_users=list(mentioned_users or ()),
            thread_id=msg_id, is_bot=is_bot, metadata=dict(metadata or {}),
        )
        self.nodes[msg_id] = node
        if self.chronological_ids:
            last = self.nodes.get(self.chronological_ids[-1])
            if last is not None and ts < last.timestamp:
                self._order_dirty = True
        self.chronological_ids.append(msg_id)

        if node.reply_to_id:
            if node.reply_to_id in self.nodes:
                if self._link_parent(msg_id, node.reply_to_id, kind="reply"):
                    self._adopt_thread(msg_id, self.nodes[node.reply_to_id].thread_id)
            else:
                self._waiting_children.setdefault(node.reply_to_id, set()).add(msg_id)

        for waiting_id in list(self._waiting_children.pop(msg_id, set())):
            if self._link_parent(waiting_id, msg_id, kind="reply"):
                self._adopt_thread(waiting_id, node.thread_id)

        if len(self.nodes) > self.max_nodes:
            self.prune(now=ts)
        return node

    def _link_parent(self, child_id: str, parent_id: str, *, kind: str) -> bool:
        if kind not in _EDGE_KINDS or child_id == parent_id:
            return False
        child, parent = self.nodes.get(child_id), self.nodes.get(parent_id)
        if child is None or parent is None:
            return False
        if child.edge_kinds.get(parent_id) == "reply" and kind != "reply":
            return False
        # Cycle check: parent must not be reachable downward from child.
        stack, visited = [child_id], set()
        while stack:
            curr = stack.pop()
            if curr == parent_id:
                return False
            if curr in visited:
                continue
            visited.add(curr)
            if (curr_node := self.nodes.get(curr)) is not None:
                stack.extend(curr_node.child_ids - visited)
        child.parent_ids.add(parent_id)
        parent.child_ids.add(child_id)
        child.edge_kinds[parent_id] = kind
        return True

    def _adopt_thread(self, node_id: str, thread_id: str) -> None:
        start = self.nodes.get(node_id)
        if start is None or not thread_id or start.thread_id == thread_id:
            return
        stack, visited = [node_id], set()
        while stack:
            curr_id = stack.pop()
            if curr_id in visited:
                continue
            visited.add(curr_id)
            curr = self.nodes.get(curr_id)
            if curr is None:
                continue
            curr.thread_id = thread_id
            for cid in sorted(curr.child_ids):
                c_node = self.nodes.get(cid)
                if c_node is not None and c_node.edge_kinds.get(curr_id) in {"reply", "inferred_reply"}:
                    stack.append(cid)

    def link_inferred_reply(self, child_id: str, parent_id: str, *, confidence: float) -> bool:
        child, parent = self.nodes.get(child_id), self.nodes.get(parent_id)
        if child is None or parent is None or child_id == parent_id:
            return False
        if child.reply_to_id or any(k == "reply" for k in child.edge_kinds.values()):
            return False
        if child.timestamp < parent.timestamp - 0.05:
            return False
        if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
            return False
        if not self._link_parent(child_id, parent_id, kind="inferred_reply"):
            return False
        child.metadata["inferred_parent_id"] = parent_id
        child.metadata["inferred_confidence"] = float(confidence)
        self._adopt_thread(child_id, parent.thread_id)
        return True

    def assign_topic(self, node: ConversationNode, topic_id: str) -> TopicRecord:
        tid = topic_id or node.msg_id
        topic = self.topics.get(tid)
        if topic is None:
            topic = TopicRecord(
                topic_id=tid,
                label=node.text.strip()[:48] or tid,
                created_at=node.timestamp,
                updated_at=node.timestamp,
            )
            self.topics[tid] = topic
        if node.msg_id not in topic.message_ids:
            topic.message_ids.append(node.msg_id)
        topic.participants.add(node.user_id)
        topic.updated_at = max(topic.updated_at, node.timestamp)
        node.topic_id = tid
        return topic

    def get_recent_nodes(self, limit: int = 20) -> list[ConversationNode]:
        if self._order_dirty:
            self.chronological_ids.sort(key=lambda mid: self.nodes[mid].timestamp if mid in self.nodes else 0.0)
            self._order_dirty = False
        ids = self.chronological_ids if limit <= 0 else self.chronological_ids[-limit:]
        return [self.nodes[mid] for mid in ids if mid in self.nodes]

    def last_bot_node(self) -> ConversationNode | None:
        for node in reversed(self.get_recent_nodes(50)):
            if node.is_bot:
                return node
        return None

    def prune(self, *, now: float | None = None) -> int:
        cur = time.time() if now is None else float(now)
        cutoff = cur - self.ttl_seconds
        ordered = self.get_recent_nodes(0)
        keep_ids = {n.msg_id for n in ordered[-self.max_nodes :] if n.timestamp >= cutoff}
        drop_ids = [mid for mid in list(self.nodes) if mid not in keep_ids]
        for mid in drop_ids:
            node = self.nodes.pop(mid, None)
            if node is None:
                continue
            for pid in node.parent_ids:
                if (p := self.nodes.get(pid)) is not None:
                    p.child_ids.discard(mid)
            for cid in node.child_ids:
                if (c := self.nodes.get(cid)) is not None:
                    c.parent_ids.discard(mid)
                    c.edge_kinds.pop(mid, None)
        if drop_ids:
            self.chronological_ids = [mid for mid in self.chronological_ids if mid in self.nodes]
            for tid, topic in list(self.topics.items()):
                topic.message_ids = [m for m in topic.message_ids if m in self.nodes]
                if not topic.message_ids:
                    self.topics.pop(tid, None)
            for pid, children in list(self._waiting_children.items()):
                alive = {c for c in children if c in self.nodes}
                if alive:
                    self._waiting_children[pid] = alive
                else:
                    self._waiting_children.pop(pid, None)
        return len(drop_ids)


class ConversationRouter:
    """Deterministic conversation routing + out-of-lock switchable Rerank/LLM attribution."""

    def __init__(
        self,
        *,
        topic_window_seconds: float = DEFAULT_TOPIC_WINDOW_SECONDS,
        recipient_gap: float = DEFAULT_RECIPIENT_GAP_SECONDS,
        recipient_lifetime: float = DEFAULT_RECIPIENT_LIFETIME_SECONDS,
        ongoing_thread_window: float = 120.0,
        rerank_threshold: float = RERANK_THRESHOLD,
        rerank_margin: float = RERANK_MARGIN,
        rerank_timeout: float = RERANK_TIMEOUT_SECONDS,
        llm_timeout: float = ROUTING_LLM_TIMEOUT_SECONDS,
        enabled: bool = True,
        history_messages: int = DEFAULT_REPLY_HISTORY_MESSAGES,
    ) -> None:
        self.topic_window_seconds = topic_window_seconds
        self.recipient_gap = recipient_gap
        self.recipient_lifetime = recipient_lifetime
        self.ongoing_thread_window = max(1.0, float(ongoing_thread_window))
        self.rerank_threshold = rerank_threshold
        self.rerank_margin = rerank_margin
        self.rerank_timeout = rerank_timeout
        self.llm_timeout = llm_timeout
        self.enabled = enabled
        self.history_messages = max(16, int(history_messages))

    def configure(
        self,
        *,
        topic_window_seconds: float | None = None,
        ongoing_thread_window: float | None = None,
        rerank_threshold: float | None = None,
        rerank_margin: float | None = None,
        rerank_timeout: float | None = None,
        llm_timeout: float | None = None,
        enabled: bool | None = None,
        history_messages: int | None = None,
    ) -> None:
        if topic_window_seconds is not None:
            self.topic_window_seconds = max(30.0, float(topic_window_seconds))
        if ongoing_thread_window is not None:
            self.ongoing_thread_window = max(5.0, min(600.0, float(ongoing_thread_window)))
        if rerank_threshold is not None:
            self.rerank_threshold = max(0.0, min(1.0, float(rerank_threshold)))
        if rerank_margin is not None:
            self.rerank_margin = max(0.0, min(1.0, float(rerank_margin)))
        if rerank_timeout is not None:
            self.rerank_timeout = max(1.0, min(30.0, float(rerank_timeout)))
        if llm_timeout is not None:
            self.llm_timeout = max(1.0, min(30.0, float(llm_timeout)))
        if enabled is not None:
            self.enabled = bool(enabled)
        if history_messages is not None:
            self.history_messages = max(16, int(history_messages))

    def route_deterministic(
        self,
        dag: ConversationDAG,
        node: ConversationNode,
        *,
        bot_id: str,
        bot_names: tuple[str, ...] = (),
        exclude_msg_ids: set[str] | None = None,
    ) -> tuple[RoutingResult, list[dict[str, Any]], list[dict[str, Any]]]:
        """Fast deterministic pass (in-lock safe). Returns (result, topic_candidates, history)."""
        explicit_mention = bool(bot_id and bot_id in node.mentioned_users)
        vocative_mention = False
        if not node.mentioned_users and bot_names:
            vocative_mention = any(_matches_bot_name(node.text, name) for name in bot_names if name)

        quoted = dag.nodes.get(node.reply_to_id) if node.reply_to_id else None
        reply_sender_id = str(node.metadata.get("reply_sender_id") or "").strip()
        explicit_reply_to_bot = (not node.mentioned_users or explicit_mention) and bool(
            (quoted is not None and (quoted.is_bot or quoted.user_id == bot_id))
            or (reply_sender_id and bot_id and reply_sender_id == bot_id)
        )

        addressees: list[str] = []
        addr_conf = 0.0
        reason = "rule_ambient"
        ongoing_bot_thread = False

        if node.mentioned_users:
            addressees = list(dict.fromkeys(node.mentioned_users))
            addr_conf = 1.0
            reason = "rule_explicit_mention"
        elif quoted is not None:
            addressees = [quoted.user_id]
            addr_conf = 0.95
            reason = "rule_explicit_quote"
        elif reply_sender_id:
            addressees = [reply_sender_id]
            addr_conf = 0.95
            reason = "rule_explicit_quote"
        elif vocative_mention and bot_id:
            addressees = [bot_id]
            addr_conf = 0.72
            reason = "rule_bot_vocative"
        else:
            # Recent active dyad continuation check + cross-interruption bot-thread tracking
            past = [n for n in dag.get_recent_nodes(21) if n.msg_id != node.msg_id and n.timestamp <= node.timestamp][-20:]
            for prev in reversed(past):
                gap = node.timestamp - prev.timestamp
                if gap > self.recipient_lifetime:
                    break
                if prev.user_id == node.user_id:
                    if self._switched_to_other(dag, prev, node.user_id, bot_id):
                        break
                    continue
                if gap <= self.recipient_gap:
                    if not (prev.is_bot or (bool(bot_id) and prev.user_id == bot_id)):
                        addressees, addr_conf, reason = [prev.user_id], 0.55, "rule_recent_peer_exchange"
                    break
            if (bot_node := self._find_ongoing_bot_thread(dag, node, past, bot_id)) is not None:
                ongoing_bot_thread = True
                addressees, addr_conf, reason = [bot_id or bot_node.user_id], 0.68, "rule_recent_bot_exchange"

        topic_id = ""
        topic_conf = 0.0
        if quoted is not None and quoted.topic_id:
            topic_id, topic_conf = quoted.topic_id, 0.95
            dag.assign_topic(node, topic_id)
        elif quoted is not None:
            topic_id, topic_conf = quoted.msg_id, 0.90
            dag.assign_topic(quoted, topic_id)
            dag.assign_topic(node, topic_id)
        else:
            # Lexical overlap heuristic against active topics
            candidates = self._build_candidates(dag, node)
            node_toks = _lexical_tokens(node.text)
            best_tid, best_score = "", 0.0
            for cand in candidates:
                ctoks = _lexical_tokens(cand["summary"] + " " + " ".join(cand["recent_messages"]))
                if node_toks and ctoks:
                    score = len(node_toks & ctoks) / max(1, min(len(node_toks), len(ctoks)))
                    if score > best_score:
                        best_tid, best_score = cand["id"], score
            if best_score >= 0.45:
                topic_id, topic_conf = best_tid, round(min(0.82, best_score), 3)
            elif not _FILLER_RE.match(node.text.strip()):
                topic_id, topic_conf = node.msg_id, 0.50

        bot_targeted = (
            explicit_mention
            or vocative_mention
            or explicit_reply_to_bot
            or ongoing_bot_thread
            or (bool(bot_id) and bot_id in addressees)
        )
        result = RoutingResult(
            topic_id=topic_id, topic_confidence=topic_conf,
            addressee_ids=tuple(addressees), addressee_confidence=addr_conf,
            bot_is_addressee=bot_targeted, explicit_mention=explicit_mention,
            vocative_mention=vocative_mention, explicit_reply_to_bot=explicit_reply_to_bot,
            ongoing_bot_thread=ongoing_bot_thread, backend_used="rules", reason=reason,
        )
        candidates = self._build_candidates(dag, node)
        skip_ids = {node.msg_id, *(exclude_msg_ids or ())}
        history = [
            {
                "id": n.msg_id, "user_id": n.user_id, "sender_name": n.sender_name or n.user_id,
                "is_bot": n.is_bot, "text": n.text[:300], "mentions": list(n.mentioned_users), "quote_id": n.reply_to_id,
            }
            for n in dag.get_recent_nodes(max(16, self.history_messages) + len(skip_ids))
            if n.msg_id not in skip_ids and (node.timestamp - n.timestamp) <= self.topic_window_seconds
        ]
        return result, candidates, history

    @staticmethod
    def _switched_to_other(dag: ConversationDAG, cur: ConversationNode, user_id: str, bot_id: str) -> bool:
        other_at = any(u and u != bot_id and u != user_id for u in cur.mentioned_users)
        if other_at and (not bot_id or bot_id not in cur.mentioned_users):
            return True
        cq = dag.nodes.get(cur.reply_to_id) if cur.reply_to_id else None
        c_rep = str(cur.metadata.get("reply_sender_id") or "").strip()
        return (cq is not None and not cq.is_bot and cq.user_id not in {bot_id, user_id}) or (
            bool(c_rep) and c_rep not in {bot_id, user_id}
        )

    def _find_ongoing_bot_thread(
        self, dag: ConversationDAG, node: ConversationNode, past: list[ConversationNode], bot_id: str
    ) -> ConversationNode | None:
        if node.is_bot or (bool(bot_id) and node.user_id == bot_id):
            return None
        bystanders = 0
        for idx in range(len(past) - 1, -1, -1):
            cur = past[idx]
            if node.timestamp - cur.timestamp > self.ongoing_thread_window:
                break
            if cur.is_bot or (bool(bot_id) and cur.user_id == bot_id):
                replied = dag.nodes.get(cur.reply_to_id) if cur.reply_to_id else None
                if replied is not None and replied.user_id == node.user_id:
                    return cur
                if replied is None and idx > 0:
                    before = past[idx - 1]
                    if before.user_id == node.user_id and 0.0 <= cur.timestamp - before.timestamp <= 60.0:
                        return cur
                bystanders += 1
            elif cur.user_id == node.user_id:
                if self._switched_to_other(dag, cur, node.user_id, bot_id):
                    break
            else:
                bystanders += 1
            if bystanders > 6:
                break
        return None

    def _build_candidates(self, dag: ConversationDAG, node: ConversationNode) -> list[dict[str, Any]]:
        out: list[tuple[float, dict[str, Any]]] = []
        for topic in dag.topics.values():
            if topic.created_at > node.timestamp or (node.timestamp - topic.updated_at) > self.topic_window_seconds:
                continue
            rows = [dag.nodes[m] for m in topic.message_ids if m in dag.nodes and m != node.msg_id]
            if not rows:
                continue
            recent = sorted(rows, key=lambda r: r.timestamp)[-3:]
            out.append((
                topic.updated_at,
                {"id": topic.topic_id, "summary": topic.label[:300], "recent_messages": [r.text[:200] for r in recent]},
            ))
        out.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in out[:8]]

    async def attribute_out_of_lock(
        self,
        *,
        base: RoutingResult,
        text: str,
        author_id: str,
        bot_id: str,
        candidates: list[dict[str, Any]],
        history: list[dict[str, Any]],
        backend: str,
        llm: LLMGateway,
        rerank_provider: str = "",
        chat_provider: str = "",
        umo: str = "",
    ) -> RoutingResult:
        """Switchable out-of-lock Rerank or LLM discussion & recipient attribution."""
        if not self.enabled or not text.strip() or base.topic_confidence >= RERANK_HIGH_RULE_CONFIDENCE:
            return base
        mode = (backend or "rerank").strip().lower()
        if mode == "rerank":
            return await self._attribute_rerank(base, text, candidates, llm, rerank_provider, umo=umo)
        if mode == "llm":
            return await self._attribute_llm(base, text, author_id, bot_id, candidates, history, llm, chat_provider, umo=umo)
        return base

    async def _attribute_rerank(
        self,
        base: RoutingResult,
        text: str,
        candidates: list[dict[str, Any]],
        llm: LLMGateway,
        provider_id: str,
        *,
        umo: str = "",
    ) -> RoutingResult:
        if len(candidates) < 2:
            return base
        docs = [json.dumps({"discussion": c["summary"], "recent": c["recent_messages"]}, ensure_ascii=False) for c in candidates]
        query = f"判断当前消息是否延续候选中的同一具体事项；相同参与者不代表同一讨论。当前消息：{text[:800]}"
        try:
            rows = await llm.rerank(query, docs, top_n=len(docs), provider_id=provider_id, timeout=self.rerank_timeout, umo=umo)
        except Exception as exc:
            logger.debug("Rerank attribution unavailable (%s); keeping rule routing.", exc)
            return base
        scored: list[tuple[float, str]] = []
        for row in rows or ():
            idx, score = row.get("index"), row.get("relevance_score", row.get("score"))
            if isinstance(idx, int) and 0 <= idx < len(candidates) and isinstance(score, (int, float)) and math.isfinite(score):
                if 0.0 <= float(score) <= 1.0:
                    scored.append((float(score), str(candidates[idx]["id"])))
        scored.sort(reverse=True)
        if not scored:
            return base
        top_score, top_tid = scored[0]
        second = scored[1][0] if len(scored) > 1 else 0.0
        if top_score >= self.rerank_threshold and (top_score - second) >= self.rerank_margin:
            return RoutingResult(
                topic_id=top_tid, topic_confidence=top_score,
                addressee_ids=base.addressee_ids, addressee_confidence=base.addressee_confidence,
                bot_is_addressee=base.bot_is_addressee, explicit_mention=base.explicit_mention,
                vocative_mention=base.vocative_mention, explicit_reply_to_bot=base.explicit_reply_to_bot,
                ongoing_bot_thread=base.ongoing_bot_thread, backend_used="rerank", reason="rerank_matched",
            )
        return base

    async def _attribute_llm(
        self,
        base: RoutingResult,
        text: str,
        author_id: str,
        bot_id: str,
        candidates: list[dict[str, Any]],
        history: list[dict[str, Any]],
        llm: LLMGateway,
        provider_id: str,
        *,
        umo: str = "",
    ) -> RoutingResult:
        if not history:
            return base
        eligible = sorted({str(r["user_id"]) for r in history if str(r["user_id"]) != author_id})
        payload = json.dumps(
            {
                "speaker_id": author_id, "message": text[:1600], "eligible_recipients": eligible,
                "history": history[-12:], "discussions": candidates,
            },
            ensure_ascii=False,
        )
        try:
            raw = await llm.chat(
                payload, system=DISCUSSION_LLM_SYSTEM_PROMPT, provider_id=provider_id, timeout=self.llm_timeout, umo=umo
            )
            parsed = json.loads(unwrap_fenced_json(raw))
            if not isinstance(parsed, dict):
                return base
            offered = {c["id"] for c in candidates}
            topic = str(parsed.get("topic") or "UNKNOWN")
            t_conf = float(parsed.get("topic_confidence", 0.0))
            r_status = str(parsed.get("recipient_status") or "UNKNOWN")
            r_conf = float(parsed.get("recipient_confidence", 0.0))
            recs = parsed.get("recipients")
            if (
                topic not in (offered | {"NONE", "UNKNOWN"})
                or r_status not in {"MATCH", "NONE", "UNKNOWN"}
                or not isinstance(recs, list)
                or not (0.0 <= t_conf <= 1.0 and 0.0 <= r_conf <= 1.0)
                or any(not isinstance(u, str) or u not in eligible for u in recs)
            ):
                return base
            thr = self.rerank_threshold
            new_topic = topic if topic in offered and t_conf >= thr else base.topic_id
            new_t_conf = t_conf if topic in offered and t_conf >= thr else base.topic_confidence
            explicit_recipient = base.explicit_mention or base.explicit_reply_to_bot or base.vocative_mention or (
                base.reason in {"rule_explicit_mention", "rule_explicit_quote", "rule_bot_vocative"}
            )
            if not explicit_recipient and r_status == "MATCH" and recs:
                new_addrs = tuple(dict.fromkeys(recs))
                new_r_conf = r_conf
            else:
                new_addrs = base.addressee_ids
                new_r_conf = base.addressee_confidence
            bot_targeted = (
                base.explicit_mention
                or base.vocative_mention
                or base.explicit_reply_to_bot
                or (bool(bot_id) and bot_id in new_addrs)
            )
            return RoutingResult(
                topic_id=new_topic, topic_confidence=new_t_conf,
                addressee_ids=new_addrs, addressee_confidence=new_r_conf,
                bot_is_addressee=bot_targeted, explicit_mention=base.explicit_mention,
                vocative_mention=base.vocative_mention, explicit_reply_to_bot=base.explicit_reply_to_bot,
                ongoing_bot_thread=base.ongoing_bot_thread, backend_used="llm", reason="llm_attributed",
            )
        except Exception as exc:
            logger.debug("LLM attribution unavailable/invalid (%s); keeping rule routing.", exc)
            return base
