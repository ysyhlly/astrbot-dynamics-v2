import type { Profile, Provider } from "./launch";

export const roles = ["main", "background", "vision", "decision", "embedding", "rerank"] as const;
export type Role = typeof roles[number];
export type Action = "switch" | "release" | "undo";
export type ModelForm = Record<Role, string> & { links: Record<string, string>; local_text: boolean };
export interface Model extends Provider {
  registered: boolean;
  text?: boolean;
  vision: boolean;
  candidate: Profile | null;
  structured: boolean | null;
  tools: boolean | null;
  images: boolean | null;
}
export interface Task {
  key: string; module: string; group: string; field: string; label: string; role: Role;
  native: string; before: string; after: string; managed: boolean; was_managed?: boolean;
}
export interface Template { id: string; title: string; form: ModelForm; missing: string[] }
export interface Snapshot {
  title: string; active: boolean; roles: Record<Role, string>; form: ModelForm; suggested: ModelForm;
  templates: Template[]; presets: Record<string, ModelForm>; warnings: string[]; tasks: Task[];
  options: Record<string, { indexed: boolean; allow_same_provider_for_review: boolean }>;
  previous: string; revision: string; repeated: number; protected: boolean;
  pools: Record<"chat" | "decision" | "embedding" | "rerank", Model[]>;
  participation: string; routing: string;
}
export interface Preview {
  changes: Task[]; notes: string[]; blocked: string[]; ticket: string; action: Action; title: string;
  embedding_change: boolean; local_text: boolean;
}
export const primary = "chat_dynamics.reply_provider";
export const blank = "沿用插件原设置";

export function copyForm(form: ModelForm): ModelForm {
  return { ...form, links: { ...form.links } };
}
export function sameForm(a: ModelForm, b: ModelForm) {
  return roles.every(key => a[key] === b[key]) && a.local_text === b.local_text &&
    Object.keys({ ...a.links, ...b.links }).every(k => (a.links[k] ?? "native") === (b.links[k] ?? "native"));
}
export function isText(role: Role) {
  return role === "main" || role === "background";
}
export function choices(info: Snapshot, key: Role): Model[] {
  if (key === "main") return info.pools.chat.filter(m => m.text !== false);
  if (key === "background") return info.pools.chat.filter(m => m.text !== false && m.structured !== false);
  if (key === "vision") return info.pools.chat.filter(m => m.vision);
  return info.pools[key];
}
export function selected(task: Task, form: ModelForm) {
  const mode = task.key === primary ? "main" : form.links[task.key] ?? "native";
  const role = mode === "follow" ? task.role : mode;
  if (mode === "native") return task.native;
  if (mode.startsWith("fixed:")) return mode.slice(6);
  const model = form[role as Role];
  return model || (role === "background" ? form.main : "") || task.native;
}
export function countLinked(tasks: Task[], form: ModelForm) {
  return tasks.filter(t => isText(t.role) && (t.key === primary || ["follow", "main", "background"].includes(form.links[t.key] ?? ""))).length;
}
export function modelLabel(info: Snapshot, value: string, fallback = "插件默认") {
  for (const pool of Object.values(info.pools)) {
    const model = pool.find(m => m.id === value);
    if (model) return model.model;
  }
  return value || fallback;
}
export function approach(model: Model) {
  return model.registered ? "已登记本地" : model.local ? "本机地址" : "宿主服务";
}
export function providerLabel(model: Model) {
  return model.model === model.id || model.id.endsWith("/"+model.model) ? model.id : model.model + " · " + model.id;
}
export const hints: Record<Role, string> = {
  main: "群聊和跟随主模型的任务", background: "记忆、学习和见闻等后台任务",
  vision: "仅列出通过本地视觉检查的模型", decision: "保留当前接话策略", embedding: "已有索引时保护原向量空间",
  rerank: "讨论归属和记忆召回",
};
export const templates: Record<string, string> = {
  quality: "前后台共用主模型", economy: "分析任务使用本机模型", local: "文本固定到本机，禁用远端兜底",
};
