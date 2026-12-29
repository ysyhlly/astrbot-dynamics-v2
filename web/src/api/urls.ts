/**
 * Pure URL & AstrBot Plugin Page descriptor resolution helpers.
 * Kept framework-agnostic so both the SPA and Node unit tests import the exact same code.
 */

export interface PluginPageDescriptor {
  plugin: string;
  page: string;
  file?: string;
}

export interface ParsedPluginPage {
  plugin: string;
  page: string;
  file: string;
}

const SAFE_SEGMENT = /^[a-zA-Z0-9_-]+$/;
const HOST_PLUGIN_MARKER = /^(.*\/)astrbot_plugin_chat_dynamics\/[^/]+(?:\/.*)?$/;

/**
 * Parses a neutral `plugin-page://<plugin>/<page>[/<file>]` URI or `{ plugin, page, file? }`
 * descriptor into validated segments. Returns `null` if the input is not a plugin-page descriptor.
 */
export function parsePluginPageDescriptor(
  input: string | PluginPageDescriptor | null | undefined,
): ParsedPluginPage | null {
  if (!input) return null;
  let plugin = "";
  let page = "";
  let file = "index.html";

  if (typeof input === "object") {
    plugin = (input.plugin || "").trim();
    page = (input.page || "").trim();
    file = (input.file || "index.html").trim() || "index.html";
  } else {
    const trimmed = input.trim();
    if (!trimmed.startsWith("plugin-page://")) return null;
    const rest = trimmed.slice("plugin-page://".length);
    const [p = "", pg = "", ...tail] = rest.split("/");
    plugin = p.trim();
    page = pg.trim();
    file = tail.join("/").trim() || "index.html";
  }

  if (!SAFE_SEGMENT.test(plugin) || !SAFE_SEGMENT.test(page)) {
    throw new Error(`Invalid plugin-page descriptor segments: ${plugin}/${page}`);
  }
  const cleanFile = file.replace(/^\/+/, "") || "index.html";
  if (cleanFile.includes("..") || cleanFile.includes("\\")) {
    throw new Error(`Invalid plugin-page subpath: ${file}`);
  }
  return { plugin, page, file: cleanFile };
}

/**
 * Deeply strips Vue 3 reactive `Proxy` wrappers (and non-serializable values) so
 * objects can safely cross `window.postMessage` / `AstrBotPluginPage` boundaries
 * without throwing `DataCloneError: [object Object] could not be cloned`.
 */
export function toPlainCloneable<T>(value: T): T {
  if (value === null || value === undefined || typeof value !== "object") {
    return value;
  }
  if (typeof FormData !== "undefined" && value instanceof FormData) {
    return value;
  }
  return JSON.parse(JSON.stringify(value)) as T;
}

/**
 * Unwraps World API `{ ok: true, data: T }` envelopes safely in BOTH modes:
 * - Standalone / direct fetch (outer `{ ok, data }` envelope is intact), AND
 * - AstrBot PluginViewPage host bridge (which already unwraps `response.data?.data ?? response.data`).
 * Preserves inner payloads that happen to contain a `data` key without `ok` (e.g. SillyTavern V2 cards).
 */
export function unwrapWorld<T = Record<string, unknown>>(res: unknown): T {
  if (res && typeof res === "object" && "ok" in res && "data" in res) {
    const inner = (res as { data?: unknown }).data;
    if (inner !== undefined && inner !== null) {
      return inner as T;
    }
  }
  return (res ?? {}) as T;
}

export interface ConfigDiffEntry {
  key: string;
  label: string;
  before: string;
  after: string;
  isSecret?: boolean;
}

export const SECRET_MASK = "••••••••";

const CONFIG_META_KEYS = new Set([
  "schema",
  "ok",
  "status",
  "warnings",
  "defaults",
  "options",
  "groups",
  "version",
  "modified_keys",
  "total_keys",
  "secret_keys",
  "_diff_version",
  "config_revision",
  "expected_revision",
  "expected_field_revisions",
  "expected_custom_wikis_json",
]);

export function assertApiPayloadOk(payload: unknown): void {
  if (payload && typeof payload === "object") {
    const rec = payload as Record<string, unknown>;
    if (rec.status === "error" || rec.ok === false) {
      throw new Error(String(rec.error || rec.message || "插件接口请求失败"));
    }
  }
}

/**
 * Resolves out-of-range pagination offsets after deleting/archiving/mutating items on the last page.
 * Returns the clamped offset and whether the caller should reload once to display the previous valid page.
 */
export function resolveClampedPageOffset(
  offset: number,
  itemsLength: number,
  total: number,
  pageSize: number,
): { nextOffset: number; shouldReload: boolean } {
  const safeSize = Math.max(1, Math.floor(pageSize));
  const curOffset = Math.max(0, Math.floor(offset));
  const safeTotal = Math.max(0, Math.floor(total));
  if (curOffset <= 0) {
    return { nextOffset: 0, shouldReload: false };
  }
  if (safeTotal <= 0) {
    return { nextOffset: 0, shouldReload: false };
  }
  if (curOffset >= safeTotal || itemsLength === 0) {
    const lastValidOffset = Math.floor((safeTotal - 1) / safeSize) * safeSize;
    if (lastValidOffset < curOffset) {
      return { nextOffset: Math.max(0, lastValidOffset), shouldReload: true };
    }
  }
  return { nextOffset: curOffset, shouldReload: false };
}

export function isSecretKey(key: string, secretKeys?: ReadonlySet<string>): boolean {
  const baseKey = key.endsWith("__clear") ? key.slice(0, -7) : key;
  if (secretKeys?.has(baseKey)) return true;
  const low = baseKey.toLowerCase();
  return (
    low.endsWith("_api_key") ||
    low.endsWith("_token") ||
    low.endsWith("_secret") ||
    low.endsWith("_cookie")
  );
}

export function isMaskedPlaceholder(value: unknown): boolean {
  if (typeof value !== "string") return false;
  const trimmed = value.trim();
  if (!trimmed) return false;
  if (trimmed === SECRET_MASK) return true;
  return /^[•*]+$/.test(trimmed);
}

export function parseListText(text: string): string[] {
  return String(text ?? "")
    .split(/[,，\n]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export function formatListText(value: unknown): string {
  return Array.isArray(value) ? value.map((x) => String(x)).join(", ") : String(value ?? "");
}

export interface StrippedConfigResult {
  config: Record<string, unknown>;
  secretSetFlags: Record<string, boolean>;
  secretMaskedMap: Record<string, string>;
}

/**
 * Strips synthetic API metadata (`*_set`, `*_masked`, envelope keys) and resets
 * secret fields (which arrive as `"••••••••"` masks from ConfigSchemaManager) to `""`
 * so password inputs never pre-fill literal mask characters or export dirty keys.
 */
export function stripConfigMetaKeys(
  rawCfg: Record<string, unknown>,
  secretKeys?: ReadonlySet<string>,
): StrippedConfigResult {
  const config: Record<string, unknown> = {};
  const secretSetFlags: Record<string, boolean> = {};
  const secretMaskedMap: Record<string, string> = {};

  for (const [k, v] of Object.entries(rawCfg || {})) {
    if (CONFIG_META_KEYS.has(k)) continue;
    if (k.endsWith("_set") && typeof v === "boolean") {
      secretSetFlags[k.slice(0, -4)] = v;
      continue;
    }
    if (k.endsWith("_masked") && typeof v === "string") {
      secretMaskedMap[k.slice(0, -7)] = v;
      continue;
    }
    if (isSecretKey(k, secretKeys)) {
      if (v && !secretSetFlags[k]) {
        secretSetFlags[k] = true;
      }
      config[k] = "";
      continue;
    }
    config[k] = v;
  }

  return { config, secretSetFlags, secretMaskedMap };
}

function formatDiffVal(v: unknown): string {
  if (v === undefined || v === null) return "空";
  if (typeof v === "boolean") return v ? "开启" : "关闭";
  if (Array.isArray(v)) return v.length ? v.join(", ") : "[]";
  if (typeof v === "object") {
    try {
      return JSON.stringify(v);
    } catch {
      return String(v);
    }
  }
  const s = String(v);
  return s === "" ? "（空）" : s.length > 80 ? `${s.slice(0, 80)}…` : s;
}

function stableEquals(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (typeof a === "number" && typeof b === "number" && Number.isNaN(a) && Number.isNaN(b)) {
    return true;
  }
  try {
    return JSON.stringify(a) === JSON.stringify(b);
  } catch {
    return String(a) === String(b);
  }
}

export function computeConfigDiff(
  baseline: Record<string, unknown>,
  draft: Record<string, unknown>,
  labels: Record<string, string> = {},
  secretKeys?: ReadonlySet<string>,
): ConfigDiffEntry[] {
  const keys = Array.from(new Set([...Object.keys(baseline), ...Object.keys(draft)]));
  const diffs: ConfigDiffEntry[] = [];
  for (const key of keys) {
    if (key.endsWith("__clear")) {
      if (draft[key] === true) {
        const baseKey = key.slice(0, -7);
        diffs.push({
          key,
          label: labels[baseKey] || baseKey,
          before: "已配置密钥",
          after: "（将清空密钥）",
          isSecret: true,
        });
      }
      continue;
    }
    if (!stableEquals(baseline[key], draft[key])) {
      const secret = isSecretKey(key, secretKeys);
      if (secret) {
        const afterStr = String(draft[key] ?? "").trim();
        if (!afterStr || isMaskedPlaceholder(afterStr)) continue;
        diffs.push({
          key,
          label: labels[key] || key,
          before: baseline[key] ? "已配置密钥" : "保持原密钥 / 未配置",
          after: "（已更新密钥 · 已脱敏）",
          isSecret: true,
        });
      } else {
        diffs.push({
          key,
          label: labels[key] || key,
          before: formatDiffVal(baseline[key]),
          after: formatDiffVal(draft[key]),
        });
      }
    }
  }
  return diffs;
}

export function formatAuditDiffSummary(
  diffs: ConfigDiffEntry[],
  secretKeys?: ReadonlySet<string>,
): string[] {
  return diffs.map((d) => {
    if (d.isSecret || isSecretKey(d.key, secretKeys)) {
      return d.key.endsWith("__clear")
        ? `${d.key.slice(0, -7)}: [密钥已清空]`
        : `${d.key}: [密钥已更新 · 已脱敏]`;
    }
    return `${d.key}: ${d.before} -> ${d.after}`;
  });
}

export function isSameOriginUrl(url: string, baseHref?: string): boolean {
  try {
    const base =
      baseHref ?? (typeof window !== "undefined" ? window.location.href : "http://localhost/");
    const resolved = new URL(url, base);
    const origin = new URL(base).origin;
    return resolved.origin === origin;
  } catch {
    return false;
  }
}

/**
 * Converts a canonical Dynamics API path (e.g. "/api/dynamics/capabilities") into
 * the plugin-relative route expected by `window.AstrBotPluginPage.apiGet/apiPost`
 * (e.g. "dynamics/capabilities").
 */
export function toBridgeEndpoint(path: string): string {
  const clean = (path || "").trim().split("?")[0];
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(clean) || clean.startsWith("//") || clean.includes("..")) {
    throw new Error(`Invalid bridge endpoint: ${path}`);
  }
  if (clean.startsWith("/api/plug/")) {
    const parts = clean.slice("/api/plug/".length).split("/");
    return parts.slice(1).join("/").replace(/^\/+/, "");
  }
  if (clean.startsWith("/api/")) {
    return clean.slice("/api/".length);
  }
  return clean.replace(/^\/+/, "");
}

function resolvePluginPageDescriptor(
  plugin: string,
  page: string,
  subpath: string,
  currentPathname: string,
): string {
  if (!SAFE_SEGMENT.test(plugin) || !SAFE_SEGMENT.test(page)) {
    throw new Error(`Invalid plugin-page descriptor segments: ${plugin}/${page}`);
  }
  const cleanSub = (subpath || "index.html").replace(/^\/+/, "");
  if (cleanSub.includes("..") || cleanSub.includes("\\")) {
    throw new Error(`Invalid plugin-page subpath: ${subpath}`);
  }

  // Derive sibling Plugin Page URL dynamically from the SPA's own mounted pathname
  // e.g. ".../astrbot_plugin_chat_dynamics/dynamics/index.html"
  //   -> ".../<plugin>/<page>/<subpath>"
  const match = HOST_PLUGIN_MARKER.exec(currentPathname || "");
  if (match) {
    return `${match[1]}${plugin}/${page}/${cleanSub}`;
  }

  // Standalone / Vite dev fallback when not hosted under an AstrBot Plugin Page URL
  const shortPlugin = plugin.replace(/^astrbot_plugin_/, "");
  return `/static/dynamics/${shortPlugin}/${page}/${cleanSub}`;
}

function extractStaticMountPrefix(apiBase?: string): string {
  const raw = (apiBase || "").trim().replace(/\/+$/, "");
  if (!raw || !raw.startsWith("/") || raw.startsWith("//")) return "";
  if (raw === "/api/dynamics") return "";
  if (raw.endsWith("/api/dynamics")) {
    return raw.slice(0, -"/api/dynamics".length);
  }
  return raw;
}

/**
 * Resolves a static mount or iframe URL returned by `/api/dynamics/capabilities`:
 * - Neutral `plugin-page://<plugin_pkg>/<page>[/<subpath>]` URIs
 * - Neutral `{ plugin, page, file? }` descriptors
 * - Relative (`./`, `../`) or root-relative (`/static/dynamics/...`) same-origin paths
 * Strictly rejects absolute external schemes (`http:`, `https:`, `javascript:`, `//`).
 */
export function resolveStaticUrl(
  input: string | PluginPageDescriptor | null | undefined,
  currentPathname?: string,
  apiBase?: string,
): string {
  if (!input) return "";
  const pathname =
    currentPathname ?? (typeof window !== "undefined" ? window.location.pathname : "/");
  const staticPrefix = extractStaticMountPrefix(apiBase);

  if (typeof input === "object") {
    const resolved = resolvePluginPageDescriptor(
      (input.plugin || "").trim(),
      (input.page || "").trim(),
      (input.file || "index.html").trim(),
      pathname,
    );
    if (staticPrefix && resolved.startsWith("/static/dynamics/") && !resolved.startsWith(`${staticPrefix}/`)) {
      return `${staticPrefix}${resolved}`;
    }
    return resolved;
  }

  const trimmed = input.trim();
  if (!trimmed) return "";

  if (trimmed.startsWith("plugin-page://")) {
    const rest = trimmed.slice("plugin-page://".length);
    const [plugin = "", page = "", ...tail] = rest.split("/");
    const resolved = resolvePluginPageDescriptor(plugin, page, tail.join("/") || "index.html", pathname);
    if (staticPrefix && resolved.startsWith("/static/dynamics/") && !resolved.startsWith(`${staticPrefix}/`)) {
      return `${staticPrefix}${resolved}`;
    }
    return resolved;
  }

  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(trimmed) || trimmed.startsWith("//")) {
    throw new Error(`Cross-origin or absolute static URL is not allowed: ${trimmed}`);
  }
  if (trimmed.startsWith("./") || trimmed.startsWith("../")) {
    return trimmed;
  }
  const normalized = trimmed.startsWith("/") ? trimmed : `/${trimmed}`;
  if (staticPrefix && normalized.startsWith("/static/dynamics/") && !normalized.startsWith(`${staticPrefix}/`)) {
    return `${staticPrefix}${normalized}`;
  }
  return normalized;
}
