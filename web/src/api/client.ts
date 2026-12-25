import { ref } from "vue";
import { handleMockRequest } from "./mock";
import {
  assertApiPayloadOk,
  isSameOriginUrl,
  parsePluginPageDescriptor,
  resolveClampedPageOffset,
  resolveStaticUrl as resolveStaticUrlRaw,
  toBridgeEndpoint,
  toPlainCloneable,
  unwrapWorld,
  type PluginPageDescriptor,
} from "./urls";

export {
  assertApiPayloadOk,
  isSameOriginUrl,
  parsePluginPageDescriptor,
  resolveClampedPageOffset,
  toBridgeEndpoint,
  toPlainCloneable,
  unwrapWorld,
};
export type { ParsedPluginPage, PluginPageDescriptor } from "./urls";

export function resolveStaticUrl(
  input: string | PluginPageDescriptor | null | undefined,
  currentPathname?: string,
): string {
  return resolveStaticUrlRaw(input, currentPathname, getDynamicsBase());
}

export interface AstrBotPluginPageBridge {
  ready?: () => Promise<void> | void;
  apiGet?: (endpoint: string, params?: Record<string, unknown>) => Promise<unknown>;
  apiPost?: (endpoint: string, body?: unknown) => Promise<unknown>;
  apiRequest?: (method: string, endpoint: string, body?: unknown) => Promise<unknown>;
  navigateToPlugin?: (plugin: string, page?: string, params?: Record<string, unknown>) => Promise<unknown> | void;
  getContext?: () => Record<string, unknown>;
}

function detectInitialMockFlag(): boolean {
  try {
    const params = new URLSearchParams(window.location.search);
    return params.get("mock") === "1" || params.get("mock") === "true";
  } catch {
    return false;
  }
}

export const offlineMockMode = ref(detectInitialMockFlag());
export const switchingMode = ref(false);
export const lastConnectionError = ref("");
export const authError = ref("");

const TOKEN_STORAGE_KEY = "astrbot_dynamics_v2_token";
const BRIDGE_READY_TIMEOUT_MS = 5000;
let bridgeReadyPromise: Promise<void> | null = null;

export function getPluginPageBridge(): AstrBotPluginPageBridge | null {
  try {
    const win = window as unknown as {
      AstrBotPluginPage?: AstrBotPluginPageBridge;
      AstrBotPluginView?: AstrBotPluginPageBridge;
    };
    const candidate = win.AstrBotPluginPage || win.AstrBotPluginView || null;
    if (candidate && (typeof candidate.apiGet === "function" || typeof candidate.apiPost === "function")) {
      return candidate;
    }
  } catch {
    // ignore
  }
  return null;
}

async function ensureBridgeReady(bridge: AstrBotPluginPageBridge): Promise<void> {
  if (typeof bridge.ready !== "function") return;
  if (!bridgeReadyPromise) {
    bridgeReadyPromise = new Promise<void>((resolve) => {
      const timer = window.setTimeout(resolve, BRIDGE_READY_TIMEOUT_MS);
      Promise.resolve(bridge.ready?.())
        .catch(() => undefined)
        .finally(() => {
          window.clearTimeout(timer);
          resolve();
        });
    });
  }
  await bridgeReadyPromise;
}

export async function navigateToPluginPage(plugin: string, page: string): Promise<boolean> {
  const bridge = getPluginPageBridge();
  if (!bridge || typeof bridge.navigateToPlugin !== "function") {
    return false;
  }
  await ensureBridgeReady(bridge);
  await Promise.resolve(bridge.navigateToPlugin(plugin, page));
  return true;
}

export function setAuthToken(token: string): void {
  try {
    const clean = token.trim();
    if (clean) {
      localStorage.setItem(TOKEN_STORAGE_KEY, clean);
      authError.value = "";
    } else {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch {
    // ignore
  }
}

export function clearAuthToken(): void {
  setAuthToken("");
}

export function getAuthToken(): string {
  try {
    const params = new URLSearchParams(window.location.search);
    const fromQuery = params.get("token");
    if (fromQuery) {
      localStorage.setItem(TOKEN_STORAGE_KEY, fromQuery);
      // Scrub ?token= from the address bar to avoid leaking credentials in history/screenshots/Referer
      params.delete("token");
      const nextSearch = params.toString();
      const nextUrl = `${window.location.pathname}${nextSearch ? `?${nextSearch}` : ""}${window.location.hash}`;
      try {
        window.history.replaceState(null, "", nextUrl);
      } catch {
        // ignore restricted history API
      }
      return fromQuery;
    }
    return localStorage.getItem(TOKEN_STORAGE_KEY) || "";
  } catch {
    return "";
  }
}

export function getDynamicsBase(): string {
  try {
    const win = window as unknown as { __DYNAMICS_API_BASE__?: string };
    if (
      typeof win.__DYNAMICS_API_BASE__ === "string" &&
      win.__DYNAMICS_API_BASE__.startsWith("/") &&
      !win.__DYNAMICS_API_BASE__.startsWith("//")
    ) {
      return win.__DYNAMICS_API_BASE__.replace(/\/+$/, "");
    }
    const params = new URLSearchParams(window.location.search);
    const fromQuery = params.get("api_base");
    if (fromQuery && fromQuery.startsWith("/") && !fromQuery.startsWith("//")) {
      return fromQuery.replace(/\/+$/, "");
    }
  } catch {
    // ignore
  }
  return "";
}

/**
 * Resolves a standalone/dev fetch API URL (used when `window.AstrBotPluginPage` is absent).
 */
export function resolveApiUrl(path: string): string {
  const trimmed = (path || "").trim();
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(trimmed) || trimmed.startsWith("//")) {
    throw new Error(`Cross-origin or absolute URL is not allowed: ${trimmed}`);
  }
  const clean = trimmed.startsWith("/") ? trimmed : `/${trimmed}`;
  const base = getDynamicsBase();
  if (!base) return clean;
  if (clean === "/api/dynamics" || clean.startsWith("/api/dynamics/")) {
    return `${base}${clean.slice("/api/dynamics".length)}`;
  }
  return `${base}${clean}`;
}

function parseQueryParams(
  path: string,
  extra?: Record<string, string | number | boolean | undefined>,
): Record<string, string> {
  const out: Record<string, string> = {};
  const qIndex = path.indexOf("?");
  if (qIndex >= 0) {
    const sp = new URLSearchParams(path.slice(qIndex + 1));
    sp.forEach((v, k) => {
      out[k] = v;
    });
  }
  if (extra) {
    for (const [k, v] of Object.entries(extra)) {
      if (v !== undefined && v !== "") out[k] = String(v);
    }
  }
  return out;
}

export interface RequestOptions {
  method?: string;
  body?: unknown;
  query?: Record<string, string | number | boolean | undefined>;
  allowMockFallback?: boolean;
}

export async function apiRequest<T = unknown>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  return requestForMode<T>(path, options, offlineMockMode.value);
}

// Only the two bootstrap reads may target a connection before it becomes active.
export function readPanelEndpoint<T>(
  path: "/api/dynamics/capabilities" | "/api/dynamics/slots",
  mock: boolean,
): Promise<T> {
  return requestForMode<T>(path, {}, mock);
}

async function requestForMode<T>(path: string, options: RequestOptions, mock: boolean): Promise<T> {
  const method = (options.method || "GET").toUpperCase();
  function checkWriteMode() {
    if (method !== "GET" && (switchingMode.value || mock !== offlineMockMode.value)) {
      throw new Error("正在切换连接，已取消本次修改。请在连接完成后重新核对。");
    }
  }
  checkWriteMode();
  const trimmedPath = (path || "").trim();
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(trimmedPath) || trimmedPath.startsWith("//")) {
    throw new Error(`Cross-origin or absolute URL is not allowed: ${trimmedPath}`);
  }
  const normalizedPath = trimmedPath.startsWith("/") ? trimmedPath : `/${trimmedPath}`;

  if (mock) {
    const query = new URLSearchParams(parseQueryParams(normalizedPath, options.query)).toString();
    const mockPath = query ? normalizedPath.split("?")[0] + "?" + query : normalizedPath;
    return handleMockRequest(method, mockPath, options.body) as T;
  }

  // 1. AstrBot Plugin Page host bridge (handles JWT auth & /api/plug/<plugin>/ prefix automatically)
  const bridge = getPluginPageBridge();
  if (bridge) {
    await ensureBridgeReady(bridge);
    checkWriteMode();
    const endpoint = toBridgeEndpoint(normalizedPath);
    const params = toPlainCloneable(parseQueryParams(normalizedPath, options.query));
    const plainBody = toPlainCloneable(options.body ?? {});
    const qsForMutate = new URLSearchParams(params).toString();
    const endpointWithQuery = qsForMutate ? `${endpoint}?${qsForMutate}` : endpoint;
    let payload: unknown;
    if (method === "GET" && typeof bridge.apiGet === "function") {
      payload = await bridge.apiGet(endpoint, params);
    } else if (method === "POST" && typeof bridge.apiPost === "function") {
      payload = await bridge.apiPost(endpointWithQuery, plainBody);
    } else if (typeof bridge.apiRequest === "function") {
      payload = await bridge.apiRequest(
        method,
        method === "GET" ? endpoint : endpointWithQuery,
        method === "GET" ? params : plainBody,
      );
    } else {
      throw new Error(`AstrBotPluginPage bridge does not support HTTP method ${method}`);
    }

    assertApiPayloadOk(payload);
    if (!offlineMockMode.value && !switchingMode.value) lastConnectionError.value = "";
    return payload as T;
  }

  // 2. Standalone / Vite dev same-origin fetch fallback
  let fullPath = resolveApiUrl(normalizedPath);
  const queryParams = parseQueryParams("", options.query);
  const qs = new URLSearchParams(queryParams).toString();
  if (qs) fullPath += (fullPath.includes("?") ? "&" : "?") + qs;

  if (!isSameOriginUrl(fullPath)) {
    throw new Error(`Blocked non-same-origin API request: ${fullPath}`);
  }

  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  const token = getAuthToken();
  if (token && isSameOriginUrl(fullPath)) {
    headers.Authorization = `Bearer ${token}`;
  }

  let fetchBody: BodyInit | undefined;
  if (options.body instanceof FormData) {
    fetchBody = options.body;
  } else if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    fetchBody = JSON.stringify(options.body);
  }

  try {
    const res = await fetch(fullPath, {
      method,
      headers,
      body: fetchBody,
    });

    const contentType = res.headers.get("content-type") || "";
    const isJson = contentType.includes("application/json");

    if (!res.ok) {
      const errBody = isJson ? await res.json().catch(() => null) : await res.text().catch(() => "");
      const detail =
        (errBody && typeof errBody === "object" && ("detail" in errBody || "error" in errBody || "message" in errBody)
          ? String(
              (errBody as Record<string, unknown>).detail ||
                (errBody as Record<string, unknown>).error ||
                (errBody as Record<string, unknown>).message,
            )
          : typeof errBody === "string" && errBody
            ? errBody.slice(0, 160)
            : `HTTP ${res.status}`);
      if (res.status === 401 || res.status === 403) {
        if (res.status === 401) clearAuthToken();
        authError.value =
          res.status === 401
            ? "管理员鉴权令牌无效或已过期（HTTP 401），请重新输入访问 Token 或从 AstrBot 管理后台重新打开。"
            : `当前账号无权执行该操作（HTTP 403）：${detail}`;
      }
      throw new Error(`HTTP ${res.status}: ${detail}`);
    }

    if (!offlineMockMode.value && !switchingMode.value) {
      lastConnectionError.value = "";
      authError.value = "";
    }
    if (!isJson) {
      return (await res.text()) as unknown as T;
    }
    const jsonPayload = await res.json();
    assertApiPayloadOk(jsonPayload);
    return jsonPayload as T;
  } catch (err) {
    // ONLY fall back to offline mock on genuine network failure (TypeError: Failed to fetch),
    // NEVER on HTTP 404/500/502/503 responses from a running server.
    if (options.allowMockFallback && method === "GET" && !switchingMode.value && err instanceof TypeError) {
      offlineMockMode.value = true;
      lastConnectionError.value = `无法连接到后端服务（${err.message}），已自动切换为离线模拟预览。`;
      return handleMockRequest(method, normalizedPath, options.body) as T;
    }
    throw err;
  }
}

export function apiGet<T = unknown>(
  path: string,
  query?: Record<string, string | number | boolean | undefined>,
  allowMockFallback = false,
): Promise<T> {
  return apiRequest<T>(path, { method: "GET", query, allowMockFallback });
}

export function apiPost<T = unknown>(path: string, body?: unknown): Promise<T> {
  return apiRequest<T>(path, { method: "POST", body });
}
