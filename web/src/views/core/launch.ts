export type Mode = "light" | "standard" | "enhanced" | "local";
export interface Provider { id: string; model: string; local: boolean; candidate?: Profile | null }
export type Pool = "chat" | "decision" | "rerank" | "embedding" | "stt";
export interface Inputs { mode: Mode; group: string; chat: string; decision: string; rerank: string; shadow: boolean }
export interface Plan {
  title: string;
  revision: string;
  notes: string[];
  changes: {key: string; label: string; before: unknown; after: unknown}[];
}
export interface Profile {
  provider_id: string; port: number; provider_source_id: string; model: string;
  backend: "llama.cpp" | "strata"; capabilities: string[];
}
export interface LocalModels { revision: string; profiles: Profile[] }
export interface Launch {
  profiles: {id: Mode; title: string; hint: string; missing: string[]}[];
  recommended: Mode;
  pools: Record<Pool, Provider[]>;
  selected: Record<string, string | string[] | boolean>;
  previous: {title: string; revision: string; at: number} | null;
  warnings: {level: string; code: string; message: string}[];
  new_install: boolean;
  platforms: {id: string; name: string; label: string; status: string; running: boolean; verified: boolean;
    streaming?: boolean; proactive?: boolean; capabilities: Record<string,string>}[];
  tools?: {name:string; source:string; access:string; egress:string; active:boolean; cost:string; requires_authorization:boolean}[];
}

export function pick(items: Provider[], prev: unknown) {
  return items.find(p => p.id === prev)?.id || (items.length === 1 ? items[0]!.id : "");
}
export function initial(form: Launch, mode: Mode = form.recommended): Inputs {
  const chats = form.pools.chat.filter(p => mode !== "local" || p.local);
  return {
    mode, group: "", chat: pick(chats, form.selected.reply_provider),
    decision: pick(form.pools.decision, form.selected.decision_provider),
    rerank: pick(form.pools.rerank, form.selected.rerank_provider),
    shadow: form.new_install || form.selected.shadow_mode === true,
  };
}
export function pretty(v: unknown): string {
  if (typeof v === "boolean") return v ? "开启" : "关闭";
  if (Array.isArray(v)) return v.length ? v.join("、") : "未指定";
  if (!v) return "沿用默认";
  const labels: Record<string,string> = { sensible: "平衡", ghost: "仅点名", lively: "活跃", llm:"聊天模型", jev:"原生抉择", rerank:"重排" };
  return labels[String(v)] ?? String(v);
}
export function localDraft(): Profile {
  return {provider_id:"",model:"",port:8085,provider_source_id:"localhost",backend:"llama.cpp",capabilities:["text"]};
}
export function checkProfiles(rows: Profile[]) {
  const seen = new Set<string>();
  for (const row of rows) {
    if (![row.provider_id, row.provider_source_id, row.model].every(x => !!x.trim() && x.trim() === x && !x.includes("://")))
      throw Error("请填写有效的服务标识、来源和模型名称，不要输入地址或密钥。");
    if (!Number.isInteger(row.port) || row.port < 1 || row.port > 65535 || !row.capabilities.length)
      throw Error("端口须为 1 到 65535 之间的整数。请至少选择一项能力。");
    if (seen.has(row.provider_id)) throw Error("一个服务只需一份能力档案。");
    seen.add(row.provider_id);
  }
  return rows;
}
