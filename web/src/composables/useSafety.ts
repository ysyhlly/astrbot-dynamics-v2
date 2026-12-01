import { apiPost } from "@/api/client";
import { computeConfigDiff, type ConfigDiffEntry } from "@/api/urls";

export { computeConfigDiff };
export type { ConfigDiffEntry };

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
