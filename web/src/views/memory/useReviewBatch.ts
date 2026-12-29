import { ref, shallowRef } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { useLatestRequest } from "@/composables/useLatestRequest";
import type { ReviewItem } from "./MemoryLearningTab.vue";

type Action = "approve" | "reject";
type Failure = { review_id: number; umo: string; error: string };
type RawFailure = Partial<Failure> & { id?: number; reason?: string };
type BatchResponse = {
  failed?: RawFailure[];
  succeeded_count: number;
  failed_count: number;
  audit_recorded?: boolean;
};
type Audit = { domain?: string; action?: string; detail?: unknown };
const auditPath = "/api/dynamics/core/audit";

export function batchSummary(items: ReviewItem[]) {
  const rooms = new Map<string, { ids: number[]; risky: number; unknown: number }>();
  for (const item of items) {
    const group = rooms.get(item.umo) ?? { ids: [], risky: 0, unknown: 0 };
    group.ids.push(item.id);
    const risk = item.risk ?? item.payload?.risk;
    if (risk === true || risk === 1) group.risky++;
    else if (risk !== false && risk !== 0) group.unknown++;
    rooms.set(item.umo, group);
  }
  return [...rooms].map(([room, { ids, risky, unknown }]) =>
    `${room} · 共 ${ids.length} 条 · 风险 ${risky} 条 · 未标注 ${unknown} 条 · 普通 ${ids.length - risky - unknown} 条\n` +
    ids.map(id => `#${id}`).join(" ")
  ).join("\n");
}

function failure(row: RawFailure, room?: string): Failure | null {
  const id = row?.review_id ?? row?.id;
  const umo = room ?? row?.umo;
  if (!id || !Number.isSafeInteger(id) || id <= 0 || typeof umo !== "string" || !umo.trim()) return null;
  const error = row.error ?? row.reason;
  return { review_id: id, umo, error: typeof error === "string" && error.trim() ? error : "未返回失败原因" };
}

function auditFailures(entries: Audit[], room: string) {
  const seen = new Set<number>();
  const failed: Failure[] = [];
  // Core returns newest first. A later decision supersedes only its own IDs.
  for (const entry of entries) {
    if (entry.domain && entry.domain !== "memory") continue;
    try {
      const detail = typeof entry.detail === "string" ? JSON.parse(entry.detail) : entry.detail;
      if (!detail || typeof detail !== "object") continue;
      if (entry.action === "review_approve" || entry.action === "review_reject") {
        seen.add(detail.review_id);
        continue;
      }
      if (entry.action !== "review_batch_approve" && entry.action !== "review_batch_reject") continue;
      if (Array.isArray(detail.succeeded_ids)) for (const id of detail.succeeded_ids) seen.add(id);
      if (!Array.isArray(detail.failed)) continue;
      for (const row of detail.failed) {
        const item = failure(row);
        if (!item || seen.has(item.review_id)) continue;
        seen.add(item.review_id);
        if (!room || item.umo === room) failed.push(item);
      }
    } catch {
      // Older audit entries can be plain text or count-only.
    }
  }
  return failed;
}

export function useReviewBatch(props: { umo: string; apiPrefix: string }) {
  const failures = shallowRef<Failure[]>([]);
  const resultText = ref("");
  const auditWarning = ref("");
  const beginAudit = useLatestRequest();

  function reset() {
    beginAudit();
    failures.value = [];
    resultText.value = "";
    auditWarning.value = "";
  }

  async function restore() {
    const latest = beginAudit();
    const room = props.umo;
    try {
      const data = await apiGet<{ items?: Audit[]; logs?: Audit[] } | Audit[]>(auditPath, { domain: "memory", limit: 500 });
      if (!latest() || room !== props.umo) return;
      const entries = Array.isArray(data) ? data : data?.items ?? data?.logs ?? [];
      if (auditWarning.value && failures.value.length) return;
      failures.value = auditFailures(entries, room);
      auditWarning.value = "";
      resultText.value = failures.value.length ? "从近期审计恢复的失败记录，请复核当前状态" : "";
    } catch {
      if (latest()) auditWarning.value = "无法读取审核日志，刷新可重试。";
    }
  }

  function resolved(ids: number[]) {
    beginAudit();
    failures.value = failures.value.filter(item => !ids.includes(item.review_id));
    if (!failures.value.length) resultText.value = "";
  }

  async function submit(action: Action, items: ReviewItem[], signal: AbortSignal) {
    const ids = items.map(item => item.id);
    const rooms = Object.fromEntries(items.map(item => [item.id, item.umo]));
    const res = await apiPost<BatchResponse>(`${props.apiPrefix}/reviews/batch`, {
      review_ids: ids, umo: props.umo, expected_umos: rooms, action, actor: "admin",
    });
    const failed: Failure[] = [];
    const valid = Array.isArray(res?.failed ?? []) && (res.failed ?? []).every(row => {
      const item = failure(row, rooms[row?.review_id ?? row?.id ?? 0]);
      if (!item || !ids.includes(item.review_id) || failed.some(f => f.review_id === item.review_id)) return false;
      failed.push(item);
      return true;
    });
    if (!valid || res.failed_count !== failed.length || res.succeeded_count !== ids.length - failed.length) {
      throw Error("未收到完整的逐条结果，请刷新核对审核状态");
    }
    const failedIds = failed.map(item => item.review_id);
    const succeeded = ids.filter(id => !failedIds.includes(id));
    let recorded = res.audit_recorded;
    if (recorded === undefined) {
      // Older memory APIs delegate audit writes to the panel.
      try {
        const receipt = await apiPost<{ ok?: boolean }>(auditPath, {
          domain: "memory", action: `review_batch_${action}`, actor: "admin",
          detail: { count: ids.length, succeeded_count: succeeded.length, failed_count: failed.length,
            succeeded_ids: succeeded, failed },
        });
        recorded = receipt?.ok === true;
      } catch {
        recorded = false;
      }
    }
    if (!signal.aborted) {
      resolved(ids);
      failures.value = [...failed, ...failures.value];
      auditWarning.value = recorded ? "" : "本次审计未确认写入，刷新后可能无法恢复，请保留失败编号。";
      const label = action === "approve" ? "批量通过" : "批量驳回";
      const outcome = !failed.length ? "全部成功" : succeeded.length ? "部分成功" : "全部失败";
      resultText.value = `${label} · ${outcome} · 成功 ${succeeded.length} 条，失败 ${failed.length} 条`;
      pushToast(resultText.value, !failed.length ? "success" : succeeded.length ? "info" : "error");
    }
    return { failedIds, succeeded };
  }

  return { failures, resultText, auditWarning, reset, restore, resolved, submit };
}
