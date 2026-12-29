import test from "node:test";
import { handleMockRequest } from "../src/api/mock.ts";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { setImmediate } from "node:timers/promises";
import { compileScript, parse } from "vue/compiler-sfc";
import * as Vue from "vue";
import { useLatestRequest } from "../src/composables/useLatestRequest.ts";
import ts from "typescript";
import { resolveClampedPageOffset } from "../src/api/urls.ts";

// Execute the real Vue setup and watchers without a browser or any transport.
const source = readFileSync(new URL("../src/views/SteamView.vue", import.meta.url), "utf8");
const script = compileScript(parse(source, { filename: "SteamView.vue" }).descriptor, { id: "steam-test" });
const { outputText } = ts.transpileModule(script.content, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});

function setup() {
  const groups = new Map([["bot1:42", ["Alpha"]], ["bot1:99", ["Beta"]]]);
  const errors: string[] = [];
  const previews: unknown[] = [];
  let delay: Promise<void> | undefined;
  let fail = false;
  const api = {
    resolveClampedPageOffset,
    async apiGet(url: string, params: { group_id?: string } = {}) {
      if (url.endsWith("/overview")) return { groups: [...groups.keys()].map(group_id => ({ group_id })) };
      const items = (groups.get(params.group_id ?? "") ?? []).map(steam_id => ({ steam_id }));
      if (delay) await delay;
      if (fail && !url.endsWith("/bindings")) throw new Error("fixture unavailable");
      return { items, total: items.length, leaderboard: items, top_games: items };
    },
    async apiPost(url: string, body: { group_id: string; action: string; steam_input: string }) {
      if (url === "/steam/poll") {
        previews.push(body);
        return { status: "ok", preview: true, polled: 1 };
      }
      assert.equal(url, "/steam/bindings");
      groups.set(body.group_id, body.action === "delete" ? [] : [body.steam_input]);
      return { status: "ok" };
    },
  };
  const modules: Record<string, unknown> = {
    vue: { ...Vue, onMounted: () => {} },
    "@/api/client": api,
    "@/composables/useLatestRequest": { useLatestRequest },
    "@/composables/useConfirm": { confirmAction: async () => true },
    "@/composables/useSafety": { logAudit: () => {}, confirmDiscardDirty: async () => true },
    "@/composables/useDynamics": { pushToast: (text: string, type: string) => { if (type === "error") errors.push(text); } },
  };
  const exports: Record<string, any> = {};
  new Function("require", "exports", outputText)((name: string) => modules[name] ?? {}, exports);
  const scope = Vue.effectScope();
  const view = scope.run(() => exports.default.setup({ apiPrefix: "/steam" }, { expose() {} }));
  return {
    view, errors, previews, stop: () => scope.stop(),
    delay: (value?: Promise<void>) => { delay = value; },
    fail: () => { fail = true; },
  };
}

function checkRecords(view: any, expected: string[]) {
  for (const key of ["bindings", "sessions", "leaderboard", "topGames", "achievements"]) {
    assert.deepEqual(view[key].value.map((item: { steam_id: string }) => item.steam_id), expected, key);
  }
  for (const key of ["bindingsTotal", "sessionsTotal", "achievementsTotal"]) {
    assert.equal(view[key].value, expected.length, key);
  }
}

test("P11 删除和重新绑定立即刷新本群记录与榜单，旧请求晚到不会恢复已解绑记录", async t => {
  const state = setup();
  t.after(state.stop);
  const { view } = state;
  view.selectGroup("bot1:42");
  await setImmediate();
  checkRecords(view, ["Alpha"]);
  let release!: () => void;
  state.delay(new Promise<void>(resolve => { release = resolve; }));
  const old = view.refreshAll();
  state.delay();
  view.sessionOffset.value = 30;
  await view.deleteBinding(view.bindings.value[0]);
  release();
  await old;
  await view.selectSubtab("sessions");
  assert.equal(view.sessionOffset.value, 0);
  checkRecords(view, []);
  await view.selectSubtab("achievements");
  checkRecords(view, []);
  view.openAddBindingDrawer();
  view.bindForm.steam_input = "Gamma";
  await view.submitBinding();
  checkRecords(view, ["Gamma"]);
  view.selectGroup("bot1:99");
  await setImmediate();
  checkRecords(view, ["Beta"]);
  assert.deepEqual(state.errors, []);
});

test("P11 更新记录失败时保留错误提示并清除旧群资料", async t => {
  const state = setup();
  t.after(state.stop);
  state.view.selectGroup("bot1:42");
  await setImmediate();
  checkRecords(state.view, ["Alpha"]);
  state.fail();
  await state.view.deleteBinding(state.view.bindings.value[0]);
  checkRecords(state.view, []);
  assert.equal(state.errors.length, 2);
});

test("Steam 预览只查询人数，退避到时自动结束等待", async t => {
  const state = setup();
  t.after(state.stop);
  await state.view.pollNow();
  assert.deepEqual(state.previews, []);
  state.view.overview.value = { supports_poll_preview: true };
  await state.view.pollNow();
  assert.deepEqual(state.previews, [{ notify: false, preview: true }]);
  state.view.overview.value = { retry_at: (Date.now() + 50) / 1000 };
  await Vue.nextTick();
  assert.equal(state.view.waitingForRetry.value, true);
  await new Promise(resolve => setTimeout(resolve, 100));
  assert.equal(state.view.waitingForRetry.value, false);
  assert.deepEqual(state.errors, []);
});

test("离线演示复用 Steam 预览和群监控的返回字段", () => {
  const overview = () => handleMockRequest("GET", "/api/dynamics/steam/overview") as any;
  const preview = () => handleMockRequest("POST", "/api/dynamics/steam/poll", { preview: true }) as any;
  const toggle = (enabled: boolean) => handleMockRequest("POST", "/api/dynamics/steam/bindings", {
    action: "toggle_group", group_id: "10086", monitor_enabled: enabled,
  });
  const before = overview();
  assert.equal(before.supports_poll_preview, true);
  assert.equal(preview().polled, 2);
  assert.equal(preview().playing_count, 1);
  assert.deepEqual(overview(), before);
  try {
    toggle(false);
    assert.equal(preview().polled, 0);
    assert.equal(overview().playing_count, 0);
  } finally {
    toggle(true);
  }
});
