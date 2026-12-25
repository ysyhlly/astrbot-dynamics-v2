import { ref, shallowRef } from "vue";
import { apiGet } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { useLatestRequest } from "@/composables/useLatestRequest";

type ScopedRow = { id: number; umo: string };
type Filters = Record<string, string | undefined>;

export function useRecordPage<T extends ScopedRow>(
  scope: { apiPrefix: string; umo: string },
  path: "memories" | "evidence",
  pagination: {
    limit: number;
    clamp: (offset: number, length: number, total: number) => { nextOffset: number; shouldReload: boolean };
  },
  filters: () => Filters,
) {
  const { limit, clamp } = pagination;
  const begin = useLatestRequest();
  const rows = shallowRef<T[]>([]);
  const total = ref(0);
  const sourceCounts = ref<Record<string, number>>({});
  const offset = ref(0);
  const loading = ref(false);

  function contains(row: ScopedRow) {
    const room = scope.umo.trim();
    return !!row.umo && (!room || row.umo === room)
      && rows.value.some(item => item.id === row.id && item.umo === row.umo);
  }

  async function load(resetOffset = false, allowClampRetry = true): Promise<void> {
    const latest = begin();
    const prefix = scope.apiPrefix;
    const room = scope.umo.trim();
    if (resetOffset) offset.value = 0;
    const start = offset.value;
    const current = () => latest() && prefix === scope.apiPrefix && room === scope.umo.trim() && start === offset.value;
    loading.value = true;
    try {
      const res = await apiGet<{ items?: T[]; total?: number; source_counts?: Record<string, number> }>(`${prefix}/${path}`, {
        umo: room || undefined, ...filters(), limit, offset: start,
      });
      if (!current()) return;
      const items = res?.items ?? [];
      const visible = room ? items.filter(row => row.umo === room) : items;
      const count = visible.length === items.length ? res?.total ?? visible.length : visible.length;
      const clamped = clamp(start, visible.length, count);
      offset.value = clamped.nextOffset;
      if (clamped.shouldReload && allowClampRetry) return await load(false, false);
      rows.value = visible;
      sourceCounts.value = visible.length === items.length ? res?.source_counts ?? {} : {};
      total.value = count;
    } catch (err) {
      if (!current()) return;
      const label = path === "memories" ? "记忆条目" : "对话证据";
      pushToast(`加载${label}失败：${err instanceof Error ? err.message : String(err)}`, "error");
    } finally {
      if (latest()) loading.value = false;
    }
  }

  function page(delta: number) {
    const next = Math.max(0, offset.value + delta * limit);
    if (next >= total.value && delta > 0) return;
    offset.value = next;
    void load();
  }

  function changeScope() {
    rows.value = [];
    sourceCounts.value = {};
    total.value = 0;
    void load(true);
  }

  return { rows, total, sourceCounts, offset, loading, load, page, changeScope, contains };
}
