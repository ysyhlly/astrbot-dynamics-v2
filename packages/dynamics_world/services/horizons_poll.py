"""Fetch an active source's next batch without holding a database lock over I/O."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..adapters import normalize_candidate_dict
from ..defaults import HORIZON_SLOT_ID
from ..models import HorizonCandidate, HorizonSource, new_uid
from .horizons_helpers import AdapterChanged, invoke_adapter

if TYPE_CHECKING:
    from .horizons import HorizonsService


def _normalize_item(src: HorizonSource, raw: dict[str, Any], ts: float) -> HorizonCandidate:
    fields = normalize_candidate_dict(
        external_id=str(raw.get("external_id") or new_uid("ext_")),
        source_kind=str(raw.get("source_kind") or src.source_kind),
        title=str(raw.get("title") or "未命名"),
        creator=str(raw.get("creator") or ""),
        summary=str(raw.get("summary") or ""),
        url=str(raw.get("url") or ""),
        published_at=float(raw.get("published_at") or ts),
        content_ready=bool(raw.get("content_ready")),
        full_text=str(raw.get("full_text") or ""),
        meta=dict(raw.get("meta") or {}),
    )
    return HorizonCandidate(
        persona_id=src.persona_id, source_id=src.source_id, provider_id=src.provider_id, **fields
    )


async def poll_sources(service: HorizonsService, persona_id: str, *, force: bool, ts: float, source_id: str = "") -> dict[str, Any]:
    slots = service.handle.slots

    def active(provider_id):
        return next((c for c in slots.get_active_candidates(HORIZON_SLOT_ID) if c.provider_id == provider_id), None)

    totals = {"inserted": 0, "updated": 0, "duplicate": 0, "failed": 0, "backoff": 0}
    sources = []
    polled = 0
    errors: list[str] = []
    for listed in service.store.list_horizon_sources(persona_id):
        if source_id and source_id != listed.source_id:
            continue
        # A previous adapter may have yielded while the next source was edited.
        snapshot = service.store.poll_snapshot(persona_id, listed.source_id)
        if snapshot is None:
            continue
        src, revision = snapshot
        candidate = active(src.provider_id)
        report = {"source_id": src.source_id, "name": src.name, "inserted": 0, "updated": 0, "duplicate": 0}
        sources.append(report)
        if src.cooldown_until > ts or candidate is None:
            totals["backoff"] += 1
            report["status"] = "backoff"
            continue
        if not force and src.last_polled_at > 0 and ts - src.last_polled_at < service.min_poll_interval_seconds:
            report["status"] = "not_due"
            continue
        polled += 1
        report["status"] = "superseded"
        try:
            source = src.to_dict()
            if src.source_kind == "bilibili" and service.bilibili_shared_cookie and not source["config"].get("cookie"):
                source["config"]["cookie"] = service.bilibili_shared_cookie
            result = await invoke_adapter(
                candidate.handler, "poll", (source, source["cursor"]),
                {"action": "poll", "source": source, "cursor": source["cursor"]}, timeout=15.0,
                current=lambda selected=candidate: not service.handle.disposed and active(selected.provider_id) is selected,
            )
            data = result if isinstance(result, dict) else {"status": "error:invalid_result"}
            status = str(data.get("status", "ok"))
            progress = replace(
                src, cursor=dict(data.get("next_cursor") or src.cursor),
                cooldown_until=float(data.get("cooldown_until") or 0.0), last_polled_at=ts,
                last_error="" if status.startswith(("ok", "not_modified")) else status,
            )
            if progress.last_error:
                progress.cursor = src.cursor
            items = [] if progress.last_error else [
                _normalize_item(src, raw, ts) for raw in data.get("items") or [] if isinstance(raw, dict)
            ]
            if active(src.provider_id) is not candidate:
                continue
            counts = service.store.commit_horizon_poll(progress, revision, items)
            if counts is None:
                continue
            report.update(counts, status=status)
            for key, count in counts.items():
                totals[key] += count
            if progress.last_error:
                totals["backoff" if progress.cooldown_until > ts else "failed"] += 1
                errors.append(f"{src.name}: {status}")
            else:
                slots.record_success(HORIZON_SLOT_ID, src.provider_id)
        except AdapterChanged:
            continue
        except Exception as exc:
            failure = replace(src, last_error=str(exc)[:180], last_polled_at=ts)
            if active(src.provider_id) is candidate and service.store.commit_horizon_poll(failure, revision, []):
                totals["failed"] += 1
                report["status"] = "error"
                slots.record_failure(HORIZON_SLOT_ID, src.provider_id, exc)
                errors.append(f"{src.provider_id}: {exc}")

    return {"polled": polled, "ingested": totals["inserted"], "errors": errors, "sources": sources, **totals}
