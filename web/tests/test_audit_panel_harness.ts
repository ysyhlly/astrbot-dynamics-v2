import { readFileSync } from "node:fs";
import { dirname, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { setImmediate } from "node:timers/promises";
import ts from "typescript";
import * as Vue from "vue";
import { compileScript, parse } from "vue/compiler-sfc";

export const flush = async () => { await setImmediate(); await Vue.nextTick(); };
export const deferred = <T = any>() => Promise.withResolvers<T>();

const root = fileURLToPath(new URL("../src/", import.meta.url));
const compiled = new Map<string, Function>();

// Exercise the actual SFC setup and Vue reactivity in Node. Only child views,
// lifecycle timing and the host bridge are substituted. No browser or server.
function compile(filename: string) {
  if (!filename.startsWith(root)) throw Error("Unexpected module " + filename);
  if (!compiled.has(filename)) {
    let source = readFileSync(filename, "utf8");
    if (filename.endsWith(".vue")) {
      const { descriptor } = parse(source, { filename });
      source = compileScript(descriptor, { id: "panel-test" }).content;
    }
    const { outputText } = ts.transpileModule(source, {
      compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
    });
    compiled.set(filename, new Function("exports", "require", "window", "fetch", "localStorage", outputText));
  }
  return compiled.get(filename)!;
}

type Request = { method: string; path: string; data: any };
export function panel(handle: (request: Request) => unknown = () => ({}), mock = false, standalone = false) {
  const calls: Request[] = [];
  const events: any[][] = [];
  const downloads: string[] = [];
  const mountHooks: Function[] = [];
  const unmountHooks: Function[] = [];
  const modules = new Map<string, any>();
  const scope = Vue.effectScope();
  const request = async (method: string, path: string, data: any) => {
    const call = { method, path: "/api/" + path.replace(/^\/+/, ""), data };
    calls.push(call);
    return handle(call);
  };
  const win = {
    location: { search: mock ? "?mock=1" : "", href: "https://example.invalid/" },
    setTimeout: () => 0, addEventListener() {}, removeEventListener() {},
    AstrBotPluginPage: standalone ? undefined : {
      apiGet: (path: string, query: any) => request("GET", path, query),
      apiPost: (path: string, body: any) => request("POST", path, body),
    },
  };
  const vue = {
    ...Vue,
    onMounted: (fn: Function) => mountHooks.push(fn),
    onUnmounted: (fn: Function) => unmountHooks.push(fn),
    onBeforeUnmount: (fn: Function) => unmountHooks.push(fn),
  };

  function load(name: string, from = root): any {
    if (name === "vue") return vue;
    const path = name.startsWith("@/") ? resolve(root, name.slice(2)) : resolve(from, name);
    const filename = /\.(vue|ts)$/.test(path) ? path : path + ".ts";
    if (modules.has(filename)) return modules.get(filename);
    const exports: any = {};
    modules.set(filename, exports);
    const require = (id: string) => id.endsWith(".vue") ? {} : load(id, dirname(filename));
    const fakeFetch = async (path: string, init: { method: string; body?: string }) => {
      if (!standalone) throw Error("Unexpected fetch in bridge test");
      return request(init.method, path.slice("/api/".length), init.body && JSON.parse(init.body));
    };
    compile(filename)(exports, require, win, fakeFetch, {});
    if (filename.endsWith(sep + "useSafety.ts")) {
      exports.downloadTextFile = (_name: string, text: string) => downloads.push(text);
    }
    return exports;
  }

  function setup(view: string, initial: Record<string, unknown> = {}) {
    const props = Vue.reactive(initial);
    const component = load("views/" + view + ".vue").default;
    const state = scope.run(() => component.setup(props, {
      emit: (...args: any[]) => events.push(args), expose() {},
    }));
    return { props, state, mount: () => Promise.all(mountHooks.map(fn => fn())) };
  }
  function dispose() {
    scope.stop();
    unmountHooks.forEach(fn => fn());
  }
  const { confirmState, resolveConfirm } = load("composables/useConfirm");
  const dynamics = load("composables/useDynamics").useDynamics();
  return { setup, load, calls, events, downloads, confirmState, resolveConfirm, dynamics, dispose };
}
