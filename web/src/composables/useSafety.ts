import { apiPost } from "@/api/client";
import {
  computeConfigDiff,
  formatAuditDiffSummary,
  formatListText,
  isMaskedPlaceholder,
  isSecretKey,
  parseListText,
  SECRET_MASK,
  stripConfigMetaKeys,
  type ConfigDiffEntry,
  type StrippedConfigResult,
} from "@/api/urls";
import { confirmAction } from "./useConfirm";

export {
  computeConfigDiff,
  formatAuditDiffSummary,
  formatListText,
  isMaskedPlaceholder,
  isSecretKey,
  parseListText,
  SECRET_MASK,
  stripConfigMetaKeys,
};
export type { ConfigDiffEntry, StrippedConfigResult };

const dirtyLabels = new Map<string, () => string>();
const dirtyGuards = new Map<string, () => boolean>();
let beforeUnloadAttached = false;

function handleBeforeUnload(e: BeforeUnloadEvent) {
  if (!hasAnyDirtyEdits()) return;
  e.preventDefault();
  e.returnValue = "";
}

function syncBeforeUnload() {
  if (typeof window === "undefined") return;
  if (dirtyGuards.size > 0 && !beforeUnloadAttached) {
    window.addEventListener("beforeunload", handleBeforeUnload);
    beforeUnloadAttached = true;
  } else if (dirtyGuards.size === 0 && beforeUnloadAttached) {
    window.removeEventListener("beforeunload", handleBeforeUnload);
    beforeUnloadAttached = false;
  }
}

export function registerDirtyGuard(id: string, isDirty: () => boolean, describe?: () => string): void {
  dirtyGuards.set(id, isDirty);
  if (describe) dirtyLabels.set(id, describe);
  else dirtyLabels.delete(id);
  syncBeforeUnload();
}

export function unregisterDirtyGuard(id: string): void {
  dirtyGuards.delete(id);
  dirtyLabels.delete(id);
  syncBeforeUnload();
}

export function hasAnyDirtyEdits(): boolean {
  for (const fn of dirtyGuards.values()) {
    try {
      if (fn()) return true;
    } catch {
      // ignore
    }
  }
  return false;
}

export async function confirmDiscardDirty(actionLabel = "切换页面"): Promise<boolean> {
  if (!hasAnyDirtyEdits()) return true;
  const fields: string[] = [];
  for (const [id, describe] of dirtyLabels) {
    try { if (dirtyGuards.get(id)?.()) fields.push(describe()); } catch { /* still confirm */ }
  }
  return confirmAction({
    title: "有未保存的配置修改",
    target: actionLabel,
    message: "继续将丢弃当前未保存的草稿。" + fields.join("；"),
    confirmLabel: "丢弃草稿并继续",
    cancelLabel: "留在本页",
    danger: true,
  });
}

/**
 * Reliable clipboard copy helper that works on both HTTPS (Clipboard API) and
 * LAN HTTP deployments (`textarea` + `execCommand("copy")` fallback), returning
 * whether the copy actually succeeded.
 */
export async function copyText(text: string): Promise<boolean> {
  const value = String(text ?? "");
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch {
    // Fall through to execCommand fallback on insecure contexts or denied permissions
  }
  try {
    if (typeof document === "undefined") return false;
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, value.length);
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return Boolean(ok);
  } catch {
    return false;
  }
}

export async function logAudit(
  domain: string,
  action: string,
  detail: string | Record<string, unknown>,
  actor = "admin",
): Promise<void> {
  try {
    await apiPost("/api/dynamics/core/audit", {
      actor,
      domain,
      action,
      detail: typeof detail === "string" ? detail : JSON.stringify(detail),
    });
  } catch {
    // Audit logging is best-effort and must never interrupt admin flows.
  }
}

export function downloadTextFile(filename: string, content: string, mime = "text/markdown;charset=utf-8"): void {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
