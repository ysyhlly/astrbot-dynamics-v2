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
): ConfigDiffEntry[] {
  const keys = Array.from(new Set([...Object.keys(baseline), ...Object.keys(draft)]));
  const diffs: ConfigDiffEntry[] = [];
  for (const key of keys) {
    if (!stableEquals(baseline[key], draft[key])) {
      diffs.push({
        key,
        label: labels[key] || key,
        before: formatDiffVal(baseline[key]),
        after: formatDiffVal(draft[key]),
      });
    }
  }
  return diffs;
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
): string {
  if (!input) return "";
  const pathname =
    currentPathname ?? (typeof window !== "undefined" ? window.location.pathname : "/");

  if (typeof input === "object") {
    return resolvePluginPageDescriptor(
      (input.plugin || "").trim(),
      (input.page || "").trim(),
      (input.file || "index.html").trim(),
      pathname,
    );
  }

  const trimmed = input.trim();
  if (!trimmed) return "";

  if (trimmed.startsWith("plugin-page://")) {
    const rest = trimmed.slice("plugin-page://".length);
    const [plugin = "", page = "", ...tail] = rest.split("/");
    return resolvePluginPageDescriptor(plugin, page, tail.join("/") || "index.html", pathname);
  }

  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(trimmed) || trimmed.startsWith("//")) {
    throw new Error(`Cross-origin or absolute static URL is not allowed: ${trimmed}`);
  }
  if (trimmed.startsWith("./") || trimmed.startsWith("../")) {
    return trimmed;
  }
  return trimmed.startsWith("/") ? trimmed : `/${trimmed}`;
}
