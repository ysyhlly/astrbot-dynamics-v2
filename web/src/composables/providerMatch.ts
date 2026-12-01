export type ProviderPool = "chat" | "decision" | "rerank" | "embedding" | "stt";

export interface ProviderOption {
  id: string;
  model?: string;
  type?: string;
  label?: string;
}

export interface ProviderCatalog {
  chat: ProviderOption[];
  decision: ProviderOption[];
  rerank: ProviderOption[];
  embedding: ProviderOption[];
  stt: ProviderOption[];
  all: ProviderOption[];
}

export interface ProviderOptGroup {
  label: string;
  options: Array<{ id: string; text: string }>;
}

const POOL_GROUP_LABELS: Record<ProviderPool, string> = {
  chat: "对话模型 (Chat)",
  decision: "决策模型 (Decision / System One)",
  rerank: "重排模型 (Rerank)",
  embedding: "向量嵌入模型 (Embedding)",
  stt: "语音转写模型 (STT)",
};

export function formatProviderOptionText(p: ProviderOption): string {
  if (p.label) return p.label;
  if (p.model && p.model !== p.id) return `${p.id} · ${p.model}`;
  return p.id;
}

export function detectProviderPool(key: string, hasExplicitOptions = false): ProviderPool | null {
  if (hasExplicitOptions) return null;
  const k = String(key || "").trim().toLowerCase();
  if (!k) return null;
  const isProviderIdKey =
    k === "provider_id" ||
    k.endsWith("_provider") ||
    k.endsWith("_provider_id") ||
    k.endsWith("_llm_provider");
  if (!isProviderIdKey) return null;

  if (k === "decision_provider" || k === "decision_provider_id" || k.endsWith("_decision_provider")) {
    return "decision";
  }
  if (k.includes("rerank")) return "rerank";
  if (k.includes("embed")) return "embedding";
  if (k.includes("stt")) return "stt";
  return "chat";
}

export function buildProviderGroups(
  pool: ProviderPool,
  source: ProviderCatalog,
  currentValue: string
): { groups: ProviderOptGroup[]; hasCurrentInList: boolean } {
  const groups: ProviderOptGroup[] = [];
  const seenIds = new Set<string>();

  const pushGroup = (label: string, items: ProviderOption[]) => {
    const opts: Array<{ id: string; text: string }> = [];
    for (const p of items) {
      if (!p.id || seenIds.has(p.id)) continue;
      seenIds.add(p.id);
      opts.push({ id: p.id, text: formatProviderOptionText(p) });
    }
    if (opts.length) groups.push({ label, options: opts });
  };

  pushGroup(POOL_GROUP_LABELS[pool], source[pool] ?? []);

  if (pool === "decision") {
    pushGroup(
      (source.decision ?? []).length ? "对话模型（LLM 决策备选）" : "对话模型 (Chat)",
      source.chat ?? []
    );
  }

  if (!groups.length && (source.all ?? []).length) {
    pushGroup("宿主可用模型", source.all);
  }

  const trimmed = String(currentValue || "").trim();
  const hasCurrentInList = !trimmed || seenIds.has(trimmed);
  return { groups, hasCurrentInList };
}
