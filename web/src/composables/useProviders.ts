import { reactive, ref } from "vue";
import { apiGet } from "@/api/client";
import {
  buildProviderGroups,
  detectProviderPool,
  formatProviderOptionText,
  type ProviderCatalog,
  type ProviderOptGroup,
  type ProviderOption,
  type ProviderPool,
} from "./providerMatch";

export {
  buildProviderGroups,
  detectProviderPool,
  formatProviderOptionText,
  type ProviderCatalog,
  type ProviderOptGroup,
  type ProviderOption,
  type ProviderPool,
};

const catalog = reactive<ProviderCatalog>({
  chat: [],
  decision: [],
  rerank: [],
  embedding: [],
  stt: [],
  all: [],
});

const providersLoaded = ref(false);
const providersLoading = ref(false);
const providersError = ref("");
let inflightPromise: Promise<void> | null = null;

function normalizeList(list: unknown): ProviderOption[] {
  if (!Array.isArray(list)) return [];
  const seen = new Set<string>();
  const out: ProviderOption[] = [];
  for (const raw of list) {
    if (!raw || typeof raw !== "object") continue;
    const obj = raw as Record<string, unknown>;
    const id = String(obj.id ?? "").trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const model = obj.model != null ? String(obj.model).trim() : "";
    const type = obj.type != null ? String(obj.type).trim() : "";
    const label = obj.label != null ? String(obj.label).trim() : "";
    out.push({ id, model, type, label });
  }
  return out;
}

export async function loadProviders(force = false): Promise<void> {
  if (providersLoaded.value && !force) return;
  if (inflightPromise && !force) return inflightPromise;

  providersLoading.value = true;
  inflightPromise = (async () => {
    try {
      const res = await apiGet<Partial<Record<keyof ProviderCatalog, unknown>>>("/api/dynamics/core/providers");
      catalog.chat = normalizeList(res?.chat);
      catalog.decision = normalizeList(res?.decision);
      catalog.rerank = normalizeList(res?.rerank);
      catalog.embedding = normalizeList(res?.embedding);
      catalog.stt = normalizeList(res?.stt);
      const explicitAll = normalizeList(res?.all);
      catalog.all = explicitAll.length
        ? explicitAll
        : normalizeList([
            ...catalog.chat,
            ...catalog.decision,
            ...catalog.rerank,
            ...catalog.embedding,
            ...catalog.stt,
          ]);
      providersLoaded.value = true;
      providersError.value = "";
    } catch (err) {
      // Keep previous list if offline/error; surface error hint so user can retry or switch to manual mode
      providersError.value = err instanceof Error ? err.message : String(err || "加载提供商列表失败");
    } finally {
      providersLoading.value = false;
      inflightPromise = null;
    }
  })();

  return inflightPromise;
}

export function useProviders() {
  return {
    catalog,
    providersLoaded,
    providersLoading,
    providersError,
    loadProviders,
    detectProviderPool,
    buildProviderGroups,
  };
}
