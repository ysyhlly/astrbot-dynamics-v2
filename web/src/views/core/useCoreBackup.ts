import { ref } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { useDynamics } from "@/composables/useDynamics";
import { confirmCoreChange } from "./confirmCoreChange";
import { describeBackup, describeSlotResults, type CoreBackup, type SlotSelections } from "./coreBackup";

export function useCoreBackup(signal: AbortSignal) {
  const { refreshSlots } = useDynamics();
  const slotReport = ref<string[]>([]);
  const slotVerified = ref(true);
  let importedSlots: SlotSelections = {};

  async function importBackup(
    prefix: string, backup: CoreBackup, before: Record<string, unknown>, warning: string, trackedGroups?: string[],
  ) {
    const requested = backup.slot_selections ?? {};
    const slots = Object.keys(requested).length ? await refreshSlots() : [];
    if (signal.aborted) return;
    const ok = await confirmCoreChange({
      prefix, before, patch: backup.config ?? {}, profiles: backup.group_profiles, trackedGroups, signal,
      action: {
        title: "导入核心配置备份",
        target: "群间核心",
        message: describeBackup(backup, slots),
        warning: "导入后立即生效，建议先导出备份。" + warning,
        confirmLabel: "确认导入",
        danger: true,
        highDanger: true,
      },
    });
    if (!ok || signal.aborted) return;
    const result = await apiPost<CoreBackup>(`${prefix}/config/import`, backup);
    if (signal.aborted) return;
    importedSlots = requested;
    slotReport.value = [];
    slotVerified.value = true;
    return result ?? {};
  }

  async function checkImportedSlots(saved?: SlotSelections) {
    if (!Object.keys(importedSlots).length || signal.aborted) return;
    const actual = await refreshSlots().catch(() => []);
    if (signal.aborted) return;
    const report = describeSlotResults(importedSlots, saved, actual);
    slotReport.value = report.lines;
    slotVerified.value = report.verified;
  }

  async function reloadSlotReport(prefix: string) {
    if (!Object.keys(importedSlots).length || signal.aborted) return;
    const snapshot = await apiGet<CoreBackup>(`${prefix}/config/export`).catch(() => null);
    await checkImportedSlots(snapshot?.slot_selections);
  }

  return { slotReport, slotVerified, importBackup, checkImportedSlots, reloadSlotReport };
}
