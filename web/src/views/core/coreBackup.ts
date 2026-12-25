import type { SlotSnapshot } from "@/types/sdk";

type Config = Record<string, unknown>;
export type SlotSelections = Record<string, SlotSnapshot["active"]>;
export interface CoreBackup {
  config?: Config;
  group_profiles?: Config;
  slot_selections?: SlotSelections;
}

export function isRecord(value: unknown): value is Config {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

export function parseBackup(text: string): CoreBackup {
  let raw: unknown;
  try { raw = JSON.parse(text); } catch { throw Error("JSON 格式无效，请检查内容"); }
  if (!isRecord(raw)) throw Error("导入内容必须为 JSON 对象");
  if (typeof raw.plugin === "string" && raw.plugin.trim() && raw.plugin.trim() !== "core") {
    throw Error("该备份不属于群间核心模块");
  }
  if (!("config" in raw || "group_profiles" in raw || "slot_selections" in raw)) return { config: raw };
  const result: CoreBackup = {};
  if ("config" in raw) {
    if (!isRecord(raw.config)) throw Error("config 必须为 JSON 对象");
    result.config = raw.config;
  }
  if ("group_profiles" in raw) {
    if (!isRecord(raw.group_profiles)) throw Error("group_profiles 必须为 JSON 对象");
    for (const [key, profile] of Object.entries(raw.group_profiles)) {
      if (!key.trim() || !isRecord(profile)) throw Error("群覆盖必须包含有效的范围和策略对象");
    }
    result.group_profiles = raw.group_profiles;
  }
  if ("slot_selections" in raw) {
    if (!isRecord(raw.slot_selections)) throw Error("slot_selections 必须为 JSON 对象");
    // Match import_core_config: trim provider IDs, keep multi-select order and allow [].
    const selections: SlotSelections = Object.create(null);
    for (const [key, value] of Object.entries(raw.slot_selections)) {
      const id = key.trim();
      if (!id || id in selections) throw Error("策略槽位名为空或重复");
      if (typeof value === "string" && value.trim()) selections[id] = value.trim();
      else if (Array.isArray(value) && value.every(item => typeof item === "string" && item.trim())) {
        selections[id] = [...new Set(value.map(item => item.trim()))];
      } else throw Error(`槽位 ${id} 必须是非空提供方名称或名称列表`);
    }
    result.slot_selections = selections;
  }
  if (!Object.keys(result).length) throw Error("请提供核心配置、群覆盖或策略槽位选择");
  return result;
}

function display(active: SlotSnapshot["active"]) {
  return Array.isArray(active) ? active.join("、") || "无" : active;
}

export function describeBackup(backup: CoreBackup, slots: SlotSnapshot[]) {
  const lines: string[] = [];
  if (backup.config) lines.push(`更新备份中的 ${Object.keys(backup.config).length} 项核心配置。`);
  if (backup.group_profiles) {
    const count = Object.keys(backup.group_profiles).length;
    lines.push(count ? `替换全部群覆盖策略，导入后共 ${count} 个范围。` : "将清空全部群覆盖策略，各群改为继承全局配置。");
  }
  for (const [id, desired] of Object.entries(backup.slot_selections ?? {})) {
    const slot = slots.find(item => item.slot_id === id);
    if (!slot) throw Error(`未知策略槽位 ${id}，请核对核心版本`);
    if (slot.mode !== (Array.isArray(desired) ? "multi" : "single")) throw Error(`槽位 ${id} 的单选或多选格式不符`);
    lines.push(`${id} 当前生效 ${display(slot.active)} → 将保存 ${display(desired)}。`);
  }
  if (Object.keys(backup.slot_selections ?? {}).length) {
    lines.push("尚未加载的提供方会保留选择，注册后自动生效。未列出的槽位保持原设置。");
  } else if (backup.slot_selections) {
    lines.push("策略槽位列表为空，全部槽位保持原设置。");
  }
  return lines.join("\n") || "没有待更新的配置项。";
}

// The import response reads the persisted choices. /slots reports the active
// subset, which can legitimately differ until a provider registers.
export function describeSlotResults(requested: SlotSelections, saved: SlotSelections | undefined, slots: SlotSnapshot[]) {
  let verified = true;
  const lines = Object.entries(requested).map(([id, desired]) => {
    const slot = slots.find(item => item.slot_id === id);
    const stored = saved?.[id];
    const active = slot?.active;
    const mismatch = JSON.stringify(desired) !== JSON.stringify(stored);
    const line = `${id} 已保存 ${stored == null ? "未知" : display(stored)}，当前生效 ${active == null ? "未知" : display(active)}`;
    if (mismatch || !slot || active == null || Array.isArray(active) !== Array.isArray(desired)) {
      verified = false;
      return `${line}，导入目标 ${display(desired)}，结果待核实。`;
    }
    const selected = [desired].flat();
    const current = new Set([active].flat());
    const waiting = selected.filter(provider => !current.has(provider));
    const registered = new Set(slot.candidates.map(candidate => candidate.provider_id));
    const pending = waiting.filter(provider => !registered.has(provider) && !(slot.mode === "single" && provider === "builtin"));
    const expected = selected.filter(provider => !pending.includes(provider));
    const inconsistent = waiting.length !== pending.length || (Array.isArray(desired)
      ? JSON.stringify(active) !== JSON.stringify(expected)
      : active !== (pending.length ? "builtin" : desired));
    if (inconsistent) verified = false;
    return line + (pending.length ? `，等待加载 ${pending.join("、")}` : "") + (inconsistent ? "，生效结果待核实。" : "。");
  });
  return { lines, verified };
}
