export interface LifeSettings {
  enabled: boolean;
  share: boolean;
  limited: boolean;
  limit: number;
  gap: number;
}

export interface LifeState {
  available: string[];
  blocked?: string;
  recent: {operation:string; summary:string; created_at:number; event_id:string; cause_event_id?:string}[];
  used?: number;
  left?: number;
  next_at?: number;
  home?: boolean;
  ecology?: boolean;
  weather?: string;
  satiety?: number;
  hydration?: number;
  sharing?: boolean;
}

const blocked: Record<string,string> = {
  disabled: "尚未开启", off: "自主模式已关闭", growth_only: "当前仅允许成长写入",
  actions_off: "自主行动已暂停", writes_off: "内部写入已关闭", sleep: "安静时段",
  busy: "正在忙", daily_limit: "本轮额度已用完", cooldown: "等待下次行动",
  world_disabled: "世界已停用", world_unavailable: "暂时读不到世界状态",
};

export function lifeStatus(s: LifeState, settings: LifeSettings, mode: string) {
  if (s.blocked && blocked[s.blocked]) {
    if (s.blocked === "daily_limit" && settings.limit === 0) return "生活额度为零";
    return blocked[s.blocked];
  }
  if (mode === "shadow") return "仅预演";
  return s.available?.length ? "可以行动" : "暂无合适的事";
}

export function lifePatch(base: LifeSettings, next: LifeSettings, expand: boolean) {
  if (!Number.isInteger(next.limit) || next.limit < 0 || next.limit > 20 ||
      !Number.isInteger(next.gap) || next.gap < 15 || next.gap > 1440) {
    throw new Error("次数请填 0 到 20 的整数，间隔请填 15 到 1440 的整数。");
  }
  const patch: Record<string, boolean|number> = {};
  if (next.enabled !== base.enabled) patch.autonomy_life_enabled = next.enabled;
  if (next.share !== base.share) patch.autonomy_life_sharing_enabled = next.share;
  if (next.limit !== base.limit) patch.autonomy_life_daily_limit = next.limit;
  if (next.gap !== base.gap) patch.autonomy_life_min_gap_minutes = next.gap;
  if (expand && next.enabled) {
    patch.autonomy_growth_writes_only = false;
    patch.autonomy_growth_life_writes_only = true;
  }
  return patch;
}
