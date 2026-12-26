import { ref, shallowRef } from "vue";
import { confirmDiscardDirty } from "./useSafety";

export const sections = {
  core: ["sessions", "models", "decisions", "xray", "tokens", "group-work", "launch", "backup"],
  memory: ["records", "learning", "chronicle"],
  world: ["schedule", "works", "community", "life", "lore", "horizons"],
  visual: ["stickers", "splitter", "characters", "studio", "governance"],
  steam: ["bindings", "sessions", "achievements"],
  autonomy: ["overview", "growth", "records", "rooms", "reading"],
  game_wiki: [""], __extensions__: [""],
  __config_console__: ["core", "memory", "world", "visual", "steam", "game_wiki"],
};
export const learningSections = ["reviews", "traits", "members", "relations", "feedback", "redlines"] as const;
export type LearningSection = typeof learningSections[number];
export interface ReviewPosition {
  status: string;
  domain: string;
  quarantined: boolean;
  offset: number;
}
interface Position {
  tab: string;
  sub: string;
  section: LearningSection;
  room: string;
  expired: boolean;
  review: ReviewPosition;
  focus: number;
  list: { page: number; status: string; cards: boolean };
}
export interface Destination { tab: string; sub?: string; section?: LearningSection; room?: string }
const safeInt = (n: number, fallback = 0) => Number.isSafeInteger(n) && n >= 0 ? n : fallback;
const pick = <T extends string>(items: readonly T[], value?: string): T =>
  items.find(v => value === v) ?? items[0]!;
function subpages(tab: string) {
  return Object.prototype.hasOwnProperty.call(sections, tab) ? sections[tab as keyof typeof sections] : [""];
}

// Only these fields may survive a reload. Never serialize a component, form or API response.
function normalize(tab: string, p: Partial<Position> = {}): Position {
  // Keep old bookmarks and restored history entries pointing to the one settings editor.
  if (p.sub === "config" && ["core", "memory", "world", "steam"].includes(tab)) {
    p = { ...p, sub: tab };
    tab = "__config_console__";
  }
  const review = p.review, list = p.list;
  return {
    tab, sub: pick(subpages(tab), p.sub), section: pick(learningSections, p.section),
    room: typeof p.room === "string" && p.room.length <= 512 ? p.room : "",
    expired: p.expired === true,
    focus: safeInt(p.focus ?? 0),
    review: {
      status: pick(["pending", "approved", "rejected", "rolled_back", "archived", "all"], review?.status),
      domain: pick(["", "memory", "learning", "chronicle"], review?.domain),
      quarantined: review?.quarantined === true, offset: safeInt(review?.offset ?? 0),
    },
    list: {
      page: Math.max(1, safeInt(list?.page ?? 1)),
      status: pick(["all", "managed", "paused", "cool", "profile", "shadow"], list?.status),
      cards: list?.cards === true,
    },
  };
}

export const activeTabId = ref("core");
export const position = shallowRef(normalize("core"));
export const navigationEpoch = ref(0);
interface Entry { id: string; index: number; mock: boolean; position: Position }
const storageKey = "dynamics.navigation.session.v2";
let entries: Entry[] = [];
let current: Entry | undefined;
let host: Window | undefined;
let allowed: (id: string) => boolean = () => true;
let mock = false;
let navigating = false;
let restoring = "";
let serial = 0;

export function openSettings(module: typeof sections.__config_console__[number]) {
  return navigate({ tab: "__config_console__", sub: module });
}

export function routeHash(p: Destination) {
  if (!Object.prototype.hasOwnProperty.call(sections, p.tab)) return "";
  const sub = pick(subpages(p.tab), p.sub);
  const inner = p.tab === "memory" && sub === "learning" ? pick(learningSections, p.section) : "";
  return "#dynamics/" + [p.tab, sub, inner].filter(Boolean).join("/");
}
function fromAddress(fallback: string) {
  const match = /^#dynamics\/([a-z_]+)(?:\/([a-z_-]+))?(?:\/([a-z]+))?$/.exec(host?.location.hash ?? "");
  if (!match || !Object.prototype.hasOwnProperty.call(sections, match[1]!) || !allowed(match[1]!)) return normalize(fallback);
  return normalize(match[1]!, { sub: match[2], section: pick(learningSections, match[3]) });
}
function save() {
  try { host?.sessionStorage.setItem(storageKey, JSON.stringify(entries)); } catch { /* memory only */ }
}
function lookup(id: string) {
  return entries.find(e => e?.id === id && e.mock === mock && e.position && allowed(e.position.tab));
}
function write(next: Position, push: boolean) {
  position.value = normalize(next.tab, next);
  activeTabId.value = position.value.tab;
  if (!host) return;
  const index = (current?.index ?? 0) + Number(push);
  const id = !push && current ? current.id : Date.now().toString(36) + "-" + (++serial);
  current = { id, index, mock, position: position.value };
  entries = [...entries.filter(e => e.index < index).slice(-63), current,
    ...(!push ? entries.filter(e => e.index > index) : [])];
  save();
  try {
    const { history, location } = host;
    const state = { ...history.state, dynamicsId: id, dynamicsIndex: index };
    const path = location.pathname + (mock ? "?mock=1" : "") + routeHash(position.value);
    if (push) history.pushState(state, "", path);
    else history.replaceState(state, "", path);
  } catch { /* Some embedded hosts prohibit changing history. */ }
}

export function remember(patch: Partial<Position>, push = false) {
  if (!navigating) write({ ...position.value, ...patch }, push);
}
export function setRoom(room: string, expired = false) {
  if (room === position.value.room && expired === position.value.expired) return;
  remember({ room, expired, focus: 0, review: { ...position.value.review, offset: 0 } }, !expired);
}

export async function navigate(to: Destination, guard = () => confirmDiscardDirty("切换页面")) {
  if (navigating || !allowed(to.tab)) return false;
  const prev = position.value;
  if (to.tab === prev.tab && !to.sub && to.room === undefined) return true;
  const next = normalize(to.tab, { ...prev, sub: to.sub, section: to.section ?? prev.section });
  if (to.room !== undefined && to.room !== prev.room) {
    next.room = to.room;
    next.expired = false;
    next.review.offset = next.focus = 0;
  }
  if (to.section === "reviews") next.focus = 0;
  if (JSON.stringify(prev) === JSON.stringify(next)) return true;
  navigating = true;
  try {
    if (!await guard() || prev !== position.value || !allowed(to.tab)) return false;
    write(next, true);
    navigationEpoch.value++;
    return true;
  } finally { navigating = false; }
}

async function onPop(event: PopStateEvent) {
  if (!host || !current) return;
  const id = event.state?.dynamicsId;
  if (restoring && id === restoring) { restoring = ""; return; }
  const entry = lookup(id);
  const step = current.index - (entry?.index ?? safeInt(event.state?.dynamicsIndex, current.index));
  const previous = current;
  const ok = !navigating && await confirmDiscardDirty("返回或前进");
  if (current !== previous) return;
  if (!ok) {
    if (step) {
      restoring = current.id;
      host.history.go(step);
    } else write(current.position, false);
    return;
  }
  const target = entry?.position ?? { ...fromAddress(activeTabId.value), expired: true };
  current = entry;
  write(target, false);
  navigationEpoch.value++;
}

export function resetNavigation(demo = mock) {
  mock = demo;
  entries = [];
  current = undefined;
  restoring = "";
  write({ ...normalize(activeTabId.value, { sub: position.value.sub, section: position.value.section }), expired: true }, false);
  navigationEpoch.value++;
}

export function startNavigation(win: Window, valid: (tab: string) => boolean, demo: boolean) {
  host = win;
  allowed = valid;
  mock = demo;
  let id: string | undefined;
  try {
    id = win.history.state?.dynamicsId;
    const raw = JSON.parse(win.sessionStorage.getItem(storageKey) ?? "[]");
    entries = Array.isArray(raw) ? raw.slice(-64).filter(e => e?.mock === mock && Number.isSafeInteger(e.index)) : [];
  } catch { entries = []; }
  current = id ? lookup(id) : undefined;
  const initial = fromAddress(activeTabId.value);
  if (current && routeHash(current.position) === win.location.hash) write(current.position, false);
  else write({ ...initial, expired: !!id }, false);
  navigationEpoch.value++;
  win.addEventListener("popstate", onPop);
  return () => {
    win.removeEventListener("popstate", onPop);
    host = undefined;
    entries = [];
    current = undefined;
  };
}



