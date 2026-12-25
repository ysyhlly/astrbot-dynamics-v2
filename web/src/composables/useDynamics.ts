import { computed, nextTick, ref } from "vue";
import { apiPost, authError, getPluginPageBridge, lastConnectionError, offlineMockMode, readPanelEndpoint, switchingMode } from "@/api/client";
import { confirmDiscardDirty } from "@/composables/useSafety";
import { resolveConfirm } from "@/composables/useConfirm";
import { activeTabId } from "./consoleNavigation";
import { isOfficialPluginTab } from "@/composables/tabClassify";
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

const requestedCoreSubtab = ref<string>("");
const requestedWorldSubtab = ref<string>("");
const viewRefreshKey = ref(0);
const toasts = ref<ToastItem[]>([]);
let toastSeq = 1;
let refreshVersion = 0;
let slotVersion = 0;
let togglePending = false;

async function readSlots(mock: boolean) {
  const data = await readPanelEndpoint<SlotsPayload>("/api/dynamics/slots", mock);
  if (!Array.isArray(data?.slots) || data.slots.some(slot => !slot?.slot_id || !Array.isArray(slot.candidates))) {
    throw Error("策略槽位列表格式异常");
  }
  return data.slots;
}

async function readSnapshot(mock: boolean) {
  const cap = await readPanelEndpoint<CapabilitiesPayload>("/api/dynamics/capabilities", mock);
  if (!Array.isArray(cap?.tabs) || !Array.isArray(cap.plugins) || cap.tabs.some(tab => !tab?.tab_id)) {
    throw Error("能力列表格式异常");
  }
  return { cap, version: slotVersion, slots: await readSlots(mock), mock };
}

function applySnapshot(snapshot: Awaited<ReturnType<typeof readSnapshot>>, bumpView: boolean) {
  const { cap, mock } = snapshot;
  const changed = mock !== offlineMockMode.value;
  if (changed) resolveConfirm(false);
  capabilities.value = cap;
  if (changed || snapshot.version === slotVersion) {
    ++slotVersion;
    slots.value = snapshot.slots;
  }
  const validIds = new Set([...cap.tabs.map(t => t.tab_id), "__extensions__", "__config_console__"]);
  if (!validIds.has(activeTabId.value)) activeTabId.value = cap.tabs[0]?.tab_id ?? "__extensions__";
  backendError.value = "";
  if (!mock) {
    lastConnectionError.value = "";
    authError.value = "";
  }
  offlineMockMode.value = mock;
  if (bumpView || changed) viewRefreshKey.value++;
}

export function pushToast(message: string, kind: ToastItem["kind"] = "info") {
  const id = toastSeq++;
  toasts.value = toasts.value.filter(t => t.kind !== kind || t.message !== message).slice(-2);
  toasts.value.push({ id, kind, message });
  window.setTimeout(() => {
    toasts.value = toasts.value.filter((t) => t.id !== id);
  }, 4000);
}

export function useDynamics() {
  const tabs = computed<TabSpec[]>(() => capabilities.value?.tabs ?? []);
  const plugins = computed(() => capabilities.value?.plugins ?? []);
  const officialTabs = computed(() => tabs.value.filter((t) => isOfficialPluginTab(t, plugins.value)));
  const extensionTabs = computed(() => tabs.value.filter((t) => !isOfficialPluginTab(t, plugins.value)));

  const trippedSlotsCount = computed(() =>
    slots.value.reduce(
      (acc, slot) => acc + slot.candidates.filter((c) => c.circuit_open || c.error_count > 0).length,
      0,
    ),
  );

  const activeTab = computed<TabSpec | null>(
    () => tabs.value.find((t) => t.tab_id === activeTabId.value) ?? null,
  );

  async function refreshAll(allowFallback = true, bumpView = false) {
    if (switchingMode.value) return false;
    const version = ++refreshVersion;
    const mock = offlineMockMode.value;
    loading.value = true;
    try {
      let snapshot;
      try {
        snapshot = await readSnapshot(mock);
      } catch (err) {
        // Standalone startup only. Never combine live capabilities with demo slots.
        if (version !== refreshVersion || mock || !allowFallback || getPluginPageBridge() || !(err instanceof TypeError)) throw err;
        snapshot = await readSnapshot(true);
        if (version === refreshVersion) lastConnectionError.value = "无法连接到后端服务，已自动切换为离线模拟预览。";
      }
      if (version !== refreshVersion) return false;
      applySnapshot(snapshot, bumpView);
      return true;
    } catch (err) {
      if (version !== refreshVersion) return false;
      const msg = err instanceof Error ? err.message : String(err);
      backendError.value = msg;
      pushToast(`加载能力列表失败：${msg}`, "error");
      return false;
    } finally {
      if (version === refreshVersion) loading.value = false;
    }
  }

  async function refreshSlots() {
    const version = ++slotVersion;
    const mock = offlineMockMode.value;
    const result = await readSlots(mock);
    if (version !== slotVersion || mock !== offlineMockMode.value) throw Error("策略槽位已刷新，请重新核对");
    slots.value = result;
    return result;
  }

  async function updateSlot(slotId: string, active: string | string[]) {
    const mock = offlineMockMode.value;
    const res = await apiPost<SlotUpdateResponse>("/api/dynamics/slots", {
      slot_id: slotId,
      active,
    });
    if (mock !== offlineMockMode.value) throw Error("连接已切换，请重新核对策略槽位");
    ++slotVersion;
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
    if (togglePending || switchingMode.value) return;
    togglePending = true;
    const target = !offlineMockMode.value;
    try {
      const ok = await confirmDiscardDirty(target ? "切换离线演示模式" : "切回线上核心");
      if (!ok || target === offlineMockMode.value) return;
      ++refreshVersion;
      switchingMode.value = true;
      loading.value = true;
      try {
        const snapshot = await readSnapshot(target);
        lastConnectionError.value = "";
        applySnapshot(snapshot, true);
        await nextTick(); // Keep writes blocked until the previous keyed view is gone.
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        const detail = target ? `无法进入离线演示：${msg}` : `重连失败，仍在离线演示模式：${msg}`;
        if (!target) lastConnectionError.value = detail;
        pushToast(detail, "error");
      } finally {
        switchingMode.value = false;
        loading.value = false;
      }
    } finally {
      togglePending = false;
    }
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
    viewRefreshKey,
    activeTab,
    trippedSlotsCount,
    switchingMode,
    offlineMockMode,
    lastConnectionError,
    toasts,
    pushToast,
    refreshAll,
    refreshSlots,
    updateSlot,
    toggleMockMode,
  };
}
