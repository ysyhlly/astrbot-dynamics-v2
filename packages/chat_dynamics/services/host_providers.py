"""AstrBot host provider resolution and introspection helpers."""

from __future__ import annotations

import contextlib
import inspect
import logging
from typing import Any

logger = logging.getLogger("chat_dynamics.host")

__all__ = [
    "collect_host_providers",
    "resolve_chat_provider_id",
    "resolve_embedding_provider",
]


async def _maybe_await(val: Any) -> Any:
    return await val if inspect.isawaitable(val) else val


async def resolve_chat_provider_id(context: Any, umo: str, configured_provider_id: str = "") -> str:
    """Resolve explicit provider ID or fall back to AstrBot's active UMO provider."""
    if configured_provider_id and configured_provider_id.strip():
        return configured_provider_id.strip()
    if callable(getter := getattr(context, "get_current_chat_provider_id", None)):
        try:
            if pid := await _maybe_await(getter(umo)):
                return str(pid).strip()
        except Exception as exc:
            logger.debug("get_current_chat_provider_id(%s) failed: %s", umo, exc)
    if callable(get_using := getattr(context, "get_using_provider", None)):
        with contextlib.suppress(Exception):
            prov = await _maybe_await(get_using(umo))
            if callable(meta_fn := getattr(prov, "meta", None)) and getattr(meta := meta_fn(), "id", ""):
                return str(meta.id)
    return ""


def resolve_embedding_provider(context: Any, provider_id: str = "") -> Any:
    """Resolve an explicit embedding provider ID or fall back to AstrBot's default embedding provider."""
    if (pid := (provider_id or "").strip()) and callable(getter := getattr(context, "get_provider_by_id", None)):
        if (prov := getter(pid)) is not None:
            return prov
    if callable(get_all := getattr(context, "get_all_embedding_providers", None)):
        with contextlib.suppress(Exception):
            if provs := list(get_all() or ()):
                return provs[0]
    if (prov_mgr := getattr(context, "provider_manager", None)) is not None:
        if (curr := getattr(prov_mgr, "curr_embedding_prov", None)) is not None:
            return curr
        if isinstance(provs := getattr(prov_mgr, "embedding_providers", None), list) and provs:
            return provs[0]
    return None


def _extract_provider_entry(prov: Any, pool_type: str) -> dict[str, str] | None:
    if prov is None:
        return None
    cfg = getattr(prov, "provider_config", None)
    if isinstance(cfg, dict) and cfg.get("enable") is False:
        return None
    meta_fn = getattr(prov, "meta", None)
    meta = meta_fn() if callable(meta_fn) else None
    pid = str(getattr(meta, "id", "") or getattr(prov, "id", "") or (cfg.get("id", "") if isinstance(cfg, dict) else "") or "").strip()
    if not pid:
        return None
    model = next((c.strip() for c in (getattr(prov, "model_name", None), getattr(prov, "model", None), getattr(meta, "model", None)) if isinstance(c, str) and c.strip()), "")
    if not model and callable(getattr(prov, "get_model", None)):
        with contextlib.suppress(Exception):
            gm = prov.get_model()
            model = gm.strip() if isinstance(gm, str) and gm.strip() else ""
    if not model and isinstance(cfg, dict):
        mc = cfg.get("model_config")
        raw_m = cfg.get("model") or (mc.get("model") if isinstance(mc, dict) else "")
        model = raw_m.strip() if isinstance(raw_m, str) and raw_m.strip() else ""
    resolved = model or pid
    return {"id": pid, "model": resolved, "type": pool_type, "label": f"{pid} · {resolved}" if resolved != pid else pid}


def _collect_pool(context: Any, pool_type: str, ctx_getters: tuple[str, ...], mgr_attrs: tuple[str, ...]) -> list[dict[str, str]]:
    if context is None:
        return []
    raw_items: list[Any] = []
    for name in ctx_getters:
        if callable(fn := getattr(context, name, None)):
            with contextlib.suppress(Exception):
                raw_items.extend(list(fn() or ()))
    if (prov_mgr := getattr(context, "provider_manager", None)) is not None:
        for attr in mgr_attrs:
            val = getattr(prov_mgr, attr, None)
            if isinstance(val, (list, tuple, set)):
                raw_items.extend(val)
            elif val is not None:
                raw_items.append(val)
    by_id: dict[str, dict[str, str]] = {}
    for prov in raw_items:
        if (entry := _extract_provider_entry(prov, pool_type)) is None:
            continue
        prev = by_id.get(entry["id"])
        if prev is None or (prev["model"] == prev["id"] and entry["model"] != entry["id"]):
            by_id[entry["id"]] = entry
    return list(by_id.values())


def collect_host_providers(context: Any) -> dict[str, list[dict[str, str]]]:
    """Introspect AstrBot Context & ProviderManager across chat/decision/rerank/embedding/stt pools."""
    pools: dict[str, list[dict[str, str]]] = {
        "chat": _collect_pool(context, "chat", ("get_all_providers",), ("provider_insts", "curr_provider_inst")),
        "decision": _collect_pool(context, "decision", ("get_all_decision_providers",), ("decision_provider_insts", "curr_decision_provider_inst")),
        "rerank": _collect_pool(context, "rerank", ("get_all_rerank_providers",), ("rerank_provider_insts", "curr_rerank_prov", "curr_rerank_provider_inst")),
        "embedding": _collect_pool(context, "embedding", ("get_all_embedding_providers",), ("embedding_provider_insts", "embedding_providers", "curr_embedding_prov", "curr_embedding_provider_inst")),
        "stt": _collect_pool(context, "stt", ("get_all_stt_providers",), ("stt_provider_insts", "curr_stt_provider_inst")),
    }
    seen_all: set[str] = set()
    pools["all"] = [item for key in ("chat", "decision", "rerank", "embedding", "stt") for item in pools[key] if item["id"] not in seen_all and not seen_all.add(item["id"])]
    return pools
