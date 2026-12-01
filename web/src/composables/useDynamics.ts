import { computed, ref } from "vue";
import { apiGet, apiPost, lastConnectionError, offlineMockMode } from "@/api/client";
import type {
  CapabilitiesPayload,
  SlotSnapshot,
  SlotsPayload,
  SlotUpdateResponse,
  TabSpec,
} from "@/types/sdk";

export interface ToastItem {
  id: number;
  kind: "success" | "error" | "info";
  message: string;
}

const capabilities = ref<CapabilitiesPayload | null>(null);
const slots = ref<SlotSnapshot[]>([]);
const loading = ref(false);
const backendError = ref("");
const activeTabId = ref<string>("core");
const requestedCoreSubtab = ref<string>("");
const requestedWorldSubtab = ref<string>("");
const toasts = ref<ToastItem[]>([]);
let toastSeq = 1;

export function pushToast(message: string, kind: ToastItem["kind"] = "info") {
  const id = toastSeq++;
  toasts.value.push({ id, kind, message });
  window.setTimeout(() => {
    toasts.value = toasts.value.filter((t) => t.id !== id);
  }, 4000);
}

export function useDynamics() {
  const tabs = computed<TabSpec[]>(() => capabilities.value?.tabs ?? []);
  const plugins = computed(() => capabilities.value?.plugins ?? []);
  const officialTabs = computed(() => tabs.value.filter((t) => t.kind === "official"));
  const extensionTabs = computed(() => tabs.value.filter((t) => t.kind !== "official"));

  const trippedSlotsCount = computed(() =>
    slots.value.reduce(
      (acc, slot) => acc + slot.candidates.filter((c) => c.circuit_open || c.error_count > 0).length,
      0,
    ),
  );

  const activeTab = computed<TabSpec | null>(
    () => tabs.value.find((t) => t.tab_id === activeTabId.value) ?? null,
  );

  async function refreshAll(allowFallback = true) {
    loading.value = true;
    backendError.value = "";
    try {
      const cap = await apiGet<CapabilitiesPayload>(
        "/api/dynamics/capabilities",
        undefined,
        allowFallback,
      );
      capabilities.value = cap;

      const slotsRes = await apiGet<SlotsPayload>(
        "/api/dynamics/slots",
        undefined,
        allowFallback,
      );
      slots.value = slotsRes.slots ?? [];

      const validIds = new Set([...cap.tabs.map((t) => t.tab_id), "__extensions__", "__config_console__"]);
      if (!validIds.has(activeTabId.value)) {
        activeTabId.value = cap.tabs[0]?.tab_id ?? "__extensions__";
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      backendError.value = msg;
      pushToast(`加载能力列表失败：${msg}`, "error");
    } finally {
      loading.value = false;
    }
  }

  async function updateSlot(slotId: string, active: string | string[]) {
    const res = await apiPost<SlotUpdateResponse>("/api/dynamics/slots", {
      slot_id: slotId,
      active,
    });
    const idx = slots.value.findIndex((s) => s.slot_id === slotId);
    if (idx >= 0) {
      slots.value[idx] = res.slot;
    } else {
      slots.value.push(res.slot);
    }
    pushToast(`已更新策略槽位 ${slotId}`, "success");
    return res.slot;
  }

  async function toggleMockMode() {
    offlineMockMode.value = !offlineMockMode.value;
    if (!offlineMockMode.value) {
      lastConnectionError.value = "";
    }
    await refreshAll(false);
  }

  return {
    capabilities,
    plugins,
    tabs,
    officialTabs,
    extensionTabs,
    slots,
    loading,
    backendError,
    activeTabId,
    requestedCoreSubtab,
    requestedWorldSubtab,
    activeTab,
    trippedSlotsCount,
    offlineMockMode,
    lastConnectionError,
    toasts,
    pushToast,
    refreshAll,
    updateSlot,
    toggleMockMode,
  };
}
