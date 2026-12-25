import { apiGet } from "@/api/client";
import { parseListText } from "@/api/urls";
import { confirmAction, type ConfirmOptions } from "@/composables/useConfirm";

type Config = Record<string, unknown>;
interface GroupRow {
  umo: string;
  group_id?: string;
  scope_key?: string;
  scope_chain?: string[];
  is_private?: boolean;
  takeover_enabled?: boolean;
  shadow_mode?: boolean;
  sources?: { shadow_mode?: string };
}
interface Change {
  prefix: string;
  before: Config;
  patch: Config;
  action?: ConfirmOptions;
  trackedGroups?: string[];
  profiles?: Config;
  signal?: AbortSignal;
}

function groupKeys(value: unknown): string[] {
  return Array.isArray(value) ? value.map(String) : parseListText(String(value ?? ""));
}

function enabled(value: unknown) {
  return typeof value === "number" ? !!value : ["true", "on", "yes", "1"].includes(String(value).trim().toLowerCase());
}

async function describeLiveScope(change: Change, next: Config) {
  const { prefix, trackedGroups = [] } = change;
  const [matrix, profiles] = await Promise.all([
    apiGet<{ items: GroupRow[] }>(`${prefix}/matrix`).catch(() => null),
    change.profiles ?? apiGet<{ profiles: Config }>(`${prefix}/group_profiles`).then(res => res.profiles).catch(() => null),
  ]);
  const include = groupKeys(next.takeover_groups);
  const exclude = groupKeys(next.exclude_groups);
  const all = enabled(next.takeover_all);
  const scopeChanged = ["enable", "takeover_groups", "takeover_all", "exclude_groups"].some(
    key => key in change.patch && JSON.stringify(change.before[key]) !== JSON.stringify(change.patch[key]),
  );
  const overrides = new Map<string, boolean>();
  for (const [key, profile] of Object.entries(profiles ?? {})) {
    if (profile && typeof profile === "object" && "shadow_mode" in profile && profile.shadow_mode != null) {
      overrides.set(key, enabled(profile.shadow_mode));
    }
  }
  const live: string[] = [];
  for (const row of matrix?.items ?? []) {
    if (row.is_private) continue;
    const key = row.scope_key || row.umo;
    const chain = row.scope_chain?.length ? row.scope_chain : [key, row.group_id || ""];
    if (chain.some(k => exclude.includes(k))) continue;
    const managed = !scopeChanged && typeof row.takeover_enabled === "boolean"
      ? row.takeover_enabled : all || chain.some(k => include.includes(k));
    if (!managed) continue;
    // The backend lists scopes from most specific to least specific.
    const override = chain.find(k => overrides.has(k));
    if (override && overrides.get(override)) continue;
    if (!profiles && row.sources?.shadow_mode && row.sources.shadow_mode !== "全局" && row.shadow_mode) continue;
    live.push(key);
  }
  const describeOverrides = (shadow: boolean) => [...overrides]
    .filter(([, value]) => value === shadow).map(([key]) => key).join("、") || (profiles ? "无" : "未能读取");
  const lines = [
    `接管范围为${all ? "全部未排除群" : (include.join("、") || "空白名单")}。排除群为${exclude.join("、") || "无"}。`,
    matrix?.items ? `继承全局设置或强制正式的已知接管群为${live.join("、") || "无"}。`
      : `当前矩阵未能读取。${trackedGroups.length ? "已跟踪会话有" + trackedGroups.join("、") + "。" : ""}`,
    `单群及共享覆盖中，强制影子为${describeOverrides(true)}，强制正式为${describeOverrides(false)}。`,
  ];
  if (enabled(next.private_chat_enabled)) lines.push("已开启私聊调度，私聊也会受影响。");
  return lines.join("\n");
}

/** A single high-risk confirmation also covers imports, presets and resets. */
export async function confirmCoreChange(change: Change): Promise<boolean> {
  const { before, patch, action, signal } = change;
  const next = { ...before, ...patch };
  const stop = enabled(before.enable) && !enabled(next.enable);
  const live = enabled(before.shadow_mode) && !enabled(next.shadow_mode);
  if (!stop && !live) return action ? confirmAction(action, signal) : true;

  const lines = action ? [action.message] : [];
  if (stop) lines.push("关闭总开关后，所有已接管群聊将停止主动参与和碎发聚合调度。");
  if (live) {
    lines.push(next.enable != null && !enabled(next.enable)
      ? "同时关闭影子模式。总开关重新启用后，Bot 可向已接管群聊真实发送回复。"
      : "关闭影子模式后，Bot 可向已接管且未强制影子的群聊真实发送回复。");
    lines.push(await describeLiveScope(change, next));
  }
  return confirmAction({
    title: action?.title ?? (stop ? "关闭群间调度总开关" : "关闭影子模式并正式发言"),
    target: action?.target ?? (live ? "全局影子模式由开启改为关闭" : "chat_dynamics 全局调度"),
    message: lines.join("\n"),
    warning: action?.warning ?? "请核对本次变更的影响范围。",
    confirmLabel: action?.confirmLabel ?? (stop ? "确认关闭总开关" : "确认保存并上线"),
    danger: true,
    highDanger: true,
  }, signal);
}
