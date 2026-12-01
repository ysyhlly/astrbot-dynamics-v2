"""Prompt Template Library and Quota / Rate Limits Governance services."""

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from ..defaults import SUPPORTED_ASPECT_RATIOS
from ..store import GovernanceStore
from .sticker_utils import normalize_labels

_TID_RE = re.compile(r"^[\w-]{1,64}$")
_VALID_SCOPE_TYPES = frozenset({"global", "group", "user"})


def _utc_day_start_ts() -> float:
    now = datetime.now(timezone.utc)
    return datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp()


class PromptTemplateService:
    """Manages reusable image generation prompt templates."""

    def __init__(self, gov_store: GovernanceStore) -> None:
        self.gov_store = gov_store

    def list_templates(self, *, category: str = "", keyword: str = "") -> list[dict[str, Any]]:
        return self.gov_store.list_templates(category=category, keyword=keyword)

    def get_template(self, template_id: str) -> dict[str, Any] | None:
        return self.gov_store.get_template(template_id)

    def upsert_template(self, data: dict[str, Any]) -> dict[str, Any]:
        tid = str(data.get("template_id") or "").strip() or f"tpl_{uuid.uuid4().hex[:8]}"
        if not _TID_RE.fullmatch(tid):
            raise ValueError("template_id must be 1-64 alphanumeric/underscore/hyphen characters.")
        prompt = str(data.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("prompt is required for a prompt template.")
        ar = str(data.get("aspect_ratio") or "1:1").strip()
        if ar not in SUPPORTED_ASPECT_RATIOS:
            ar = "1:1"
        res = str(data.get("resolution") or "1K").strip().upper()
        if res not in {"1K", "2K", "4K"}:
            res = "1K"
        return self.gov_store.upsert_template(
            {
                "template_id": tid,
                "name": str(data.get("name") or tid).strip()[:80],
                "category": str(data.get("category") or "general").strip()[:32],
                "prompt": prompt,
                "negative_prompt": str(data.get("negative_prompt") or "").strip()[:1000],
                "aspect_ratio": ar,
                "resolution": res,
                "tags": normalize_labels(data.get("tags"), max_items=8),
            }
        )

    def delete_template(self, template_id: str) -> bool:
        return self.gov_store.delete_template(template_id)

    def render(self, template_id: str, user_prompt: str = "", *, record_use: bool = False) -> dict[str, Any]:
        tpl = self.gov_store.get_template(template_id)
        if tpl is None:
            raise KeyError(f"Prompt template not found: {template_id}")
        clean_user = str(user_prompt or "").strip()
        raw_tpl = tpl["prompt"]
        if "{prompt}" in raw_tpl:
            rendered = raw_tpl.replace("{prompt}", clean_user).strip(" ,，")
        elif clean_user:
            rendered = f"{raw_tpl}, {clean_user}"
        else:
            rendered = raw_tpl
        if record_use:
            self.gov_store.increment_template_use(template_id)
        return {
            "template_id": tpl["template_id"],
            "name": tpl["name"],
            "prompt": rendered,
            "negative_prompt": tpl["negative_prompt"],
            "aspect_ratio": tpl["aspect_ratio"],
            "resolution": tpl["resolution"],
        }


class QuotaLimitService:
    """Enforces per-group, per-user, and global generation quotas and rate limits."""

    def __init__(self, gov_store: GovernanceStore, config_getter: Any = None) -> None:
        self.gov_store = gov_store
        self._config_getter = config_getter

    def _cfg(self) -> dict[str, Any]:
        if callable(self._config_getter):
            val = self._config_getter()
            if isinstance(val, dict):
                return val
        return {}

    def list_state(self) -> dict[str, Any]:
        cfg = self._cfg()
        day_start = _utc_day_start_ts()
        win_start = time.time() - max(5, int(cfg.get("global_rate_limit_period_seconds", 60)))
        return {
            "group_limit_mode": str(cfg.get("group_limit_mode", "none")),
            "group_limit_list": list(cfg.get("group_limit_list") or []),
            "global_rate_limit": {
                "enabled": bool(cfg.get("global_rate_limit_enabled", False)),
                "period_seconds": int(cfg.get("global_rate_limit_period_seconds", 60)),
                "max_requests": int(cfg.get("global_rate_limit_max_requests", 5)),
            },
            "default_rate_limit": {
                "enabled": bool(cfg.get("default_rate_limit_enabled", False)),
                "period_seconds": int(cfg.get("default_rate_limit_period_seconds", 60)),
                "max_requests": int(cfg.get("default_rate_limit_max_requests", 5)),
            },
            "rules": self.gov_store.list_rules(),
            "usage": {
                "today_total": self.gov_store.count_usage(since_ts=day_start),
                "recent_window_total": self.gov_store.count_usage(since_ts=win_start),
                "today_by_scope": self.gov_store.usage_by_scope(since_ts=day_start),
            },
        }

    def upsert_rule(self, data: dict[str, Any]) -> dict[str, Any]:
        rid = str(data.get("rule_id") or "").strip() or f"rule_{uuid.uuid4().hex[:8]}"
        if not _TID_RE.fullmatch(rid):
            raise ValueError("rule_id must be 1-64 alphanumeric/underscore/hyphen characters.")
        stype = str(data.get("scope_type") or "group").strip()
        if stype not in _VALID_SCOPE_TYPES:
            raise ValueError(f"scope_type must be one of {sorted(_VALID_SCOPE_TYPES)}.")
        return self.gov_store.upsert_rule({**data, "rule_id": rid, "scope_type": stype})

    def delete_rule(self, rule_id: str) -> bool:
        return self.gov_store.delete_rule(rule_id)

    def reset_usage(self, *, scope_id: str = "") -> int:
        return self.gov_store.reset_usage(scope_id=scope_id)

    def check_allowed(self, *, group_id: str = "", user_id: str = "") -> tuple[bool, str]:
        """Check group allow/deny list, global/default rate limits, and custom quota rules."""
        cfg = self._cfg()
        now = time.time()
        day_start = _utc_day_start_ts()

        mode = str(cfg.get("group_limit_mode", "none"))
        glist = {str(g).strip() for g in (cfg.get("group_limit_list") or []) if str(g).strip()}
        if group_id and mode == "whitelist" and group_id not in glist:
            return False, f"group_not_whitelisted:{group_id}"
        if group_id and mode == "blacklist" and group_id in glist:
            return False, f"group_blacklisted:{group_id}"

        if bool(cfg.get("global_rate_limit_enabled", False)):
            period = max(5, int(cfg.get("global_rate_limit_period_seconds", 60)))
            limit = max(1, int(cfg.get("global_rate_limit_max_requests", 5)))
            if self.gov_store.count_usage(since_ts=now - period) >= limit:
                return False, f"global_rate_limit_exceeded:{limit}/{period}s"

        scope_id = group_id or user_id
        if scope_id and bool(cfg.get("default_rate_limit_enabled", False)):
            period = max(5, int(cfg.get("default_rate_limit_period_seconds", 60)))
            limit = max(1, int(cfg.get("default_rate_limit_max_requests", 5)))
            if self.gov_store.count_usage(scope_id=scope_id, since_ts=now - period) >= limit:
                return False, f"session_rate_limit_exceeded:{limit}/{period}s"

        for rule in self.gov_store.list_rules():
            if not rule["enabled"]:
                continue
            target = ""
            if rule["scope_type"] == "global":
                target = ""
            elif rule["scope_type"] == "group":
                if not group_id or (rule["scope_id"] and rule["scope_id"] != group_id):
                    continue
                target = group_id
            elif rule["scope_type"] == "user":
                if not user_id or (rule["scope_id"] and rule["scope_id"] != user_id):
                    continue
                target = user_id

            if rule["daily_limit"] > 0:
                used = self.gov_store.count_usage(
                    scope_type="" if rule["scope_type"] == "global" else rule["scope_type"],
                    scope_id=target,
                    since_ts=day_start,
                )
                if used >= rule["daily_limit"]:
                    return False, f"daily_quota_exceeded:{rule['rule_id']}({used}/{rule['daily_limit']})"
            if rule["max_requests"] > 0:
                used_win = self.gov_store.count_usage(
                    scope_type="" if rule["scope_type"] == "global" else rule["scope_type"],
                    scope_id=target,
                    since_ts=now - rule["period_seconds"],
                )
                if used_win >= rule["max_requests"]:
                    return False, f"rule_rate_limit_exceeded:{rule['rule_id']}"
        return True, ""

    def record_job(self, *, group_id: str = "", user_id: str = "", job_id: str = "") -> None:
        if group_id:
            self.gov_store.record_usage("group", group_id, job_id=job_id)
        elif user_id:
            self.gov_store.record_usage("user", user_id, job_id=job_id)
        else:
            self.gov_store.record_usage("global", "global", job_id=job_id)
