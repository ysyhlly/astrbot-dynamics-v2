export interface Limit { tokens: number; cost: number }
interface Price { provider_id: string; model: string; input: number; output: number; cached?: number }
export interface Settings {
  global: Limit;
  per_umo: Limit;
  overrides: Record<string, Limit>;
  near_ratio: number;
  cooldown_seconds: number;
  prices: Price[];
}
export const states = { unlimited: "不限", normal: "正常", near: "接近限额，已限频", paused: "达到限额，已暂停" };
export interface Budget extends Limit {
  used_tokens: number;
  used_cost: number | null;
  unknown_cost_calls: number;
  ratio: number;
  state: keyof typeof states;
}
interface Totals {
  calls: number;
  total_tokens: number;
  estimated_cost: number | null;
  unknown_cost_calls: number;
}
interface Summary extends Totals {
  messages: number;
  message_coverage: "partial" | "tracked";
  tokens_per_1k_messages: number | null;
  cost_per_1k_messages: number | null;
  reported_tokens: number;
  estimated_tokens: number;
  unknown_usage_calls: number;
  cached_tokens: number;
  cache_known_calls: number;
  cache_hit_ratio: number | null;
}
interface Model extends Totals {
  provider_id: string;
  model: string;
  locality: "local" | "remote" | "unknown";
  background: boolean | null;
  call_type: string;
}
export interface Policy {
  revision: string;
  settings: Settings;
  report: {
    day: string;
    umo: string;
    summary: Summary;
    by_model: Model[];
    by_umo: (Summary & { umo: string; budget: Budget | null })[];
    budgets: { global: Budget; umo: Budget | null };
  };
}

export function makeDraft(settings: Settings) {
  return {
    ...settings,
    global: { ...settings.global },
    per_umo: { ...settings.per_umo },
    overrides: Object.entries(settings.overrides).map(([umo, limit]) => ({ umo, ...limit })),
    prices: settings.prices.map(p => ({ ...p, cached: p.cached ?? ("" as const) })),
  };
}
export type Draft = ReturnType<typeof makeDraft>;

function valid(value: number, integer = false) {
  return Number.isFinite(value) && value >= 0 && value <= 1e15 && (!integer || Number.isInteger(value));
}
function validKey(key: string) {
  return key.length > 0 && key.trim() === key && Array.from(key).length <= 512;
}

export function serialize(draft: Draft): Settings {
  const { overrides, prices, near_ratio, cooldown_seconds } = draft;
  if (!(near_ratio > 0 && near_ratio < 1) || !Number.isFinite(near_ratio))
    throw Error("限频阈值应大于 0 且小于 1。");
  if (!Number.isInteger(cooldown_seconds) || cooldown_seconds < 1 || cooldown_seconds > 86400)
    throw Error("限频间隔应为 1 到 86400 之间的整数秒。");
  for (const limit of [draft.global, draft.per_umo, ...overrides]) {
    if (!valid(limit.tokens, true) || !valid(limit.cost))
      throw Error("请填写非负日限额，Token 须为整数，最大值为 10¹⁵。");
  }
  const rooms = new Set<string>();
  for (const { umo } of overrides) {
    if (!validKey(umo) || rooms.has(umo)) throw Error("请填写唯一的会话 UMO，首尾不能有空格。");
    rooms.add(umo);
  }
  const pairs = new Set<string>();
  const rates = prices.map(({ cached, ...p }, index) => {
    const pair = JSON.stringify([p.provider_id, p.model]);
    if (!validKey(p.provider_id) || !validKey(p.model) || pairs.has(pair))
      throw Error("价目表第 " + (index + 1) + " 行需填写唯一的提供方和模型组合，首尾不能有空格。");
    pairs.add(pair);
    if (!valid(p.input) || !valid(p.output) || (cached !== "" && !valid(cached)))
      throw Error("请填写非负单价，最大值为 10¹⁵。只有缓存价可以留空。");
    return cached === "" ? p : { ...p, cached };
  });
  return {
    ...draft, prices: rates,
    overrides: Object.fromEntries(overrides.map(({ umo, tokens, cost }) => [umo, { tokens, cost }])),
  };
}

export function numberText(n?: number | null) {
  return n == null ? "—" : n.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}
export function money(n?: number | null) {
  if (n == null) return "未知";
  if (n > 0 && n < 0.000001) return "< ¥0.000001";
  return "¥" + n.toLocaleString("zh-CN", { maximumFractionDigits: 6 });
}
export const place = { local: "本地", remote: "远端 / 云端", unknown: "端点未知" };
export const lane = (bg?: boolean | null) => bg == null ? "未分类" : bg ? "后台" : "前台";
export function channels(rows: Model[]) {
  return [false, true, null].map(background => {
    const group = rows.filter(row => row.background === background);
    const costs = group.flatMap(row => row.estimated_cost == null ? [] : [row.estimated_cost]);
    return {
      name: lane(background),
      calls: group.reduce((sum, row) => sum + row.calls, 0),
      total_tokens: group.reduce((sum, row) => sum + row.total_tokens, 0),
      unknown_cost_calls: group.reduce((sum, row) => sum + row.unknown_cost_calls, 0),
      estimated_cost: costs.length ? costs.reduce((sum, n) => sum + n, 0) : null,
    };
  }).filter(row => row.calls);
}
