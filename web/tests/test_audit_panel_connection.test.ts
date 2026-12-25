import test from "node:test";
import assert from "node:assert/strict";
import { deferred, flush, panel } from "./test_audit_panel_harness.ts";

const live = { tabs: [{ tab_id: "live" }], plugins: [], sdk_version: "2.0" };
const slots = { slots: [{ slot_id: "live-slot", active: "builtin", mode: "single", candidates: [] }] };
const cap = "/api/dynamics/capabilities";
const config = "/api/dynamics/core/config";

test("F11 独立页面首次读取槽位断线时整套转为演示，重连失败不把演示写在线上", async () => {
  let ready = false;
  const p = panel(({ path }) => {
    if (path === cap) return Response.json(live);
    if (!ready) throw new TypeError("unavailable");
    return Response.json(slots);
  }, false, true);
  const s = p.dynamics;
  await s.refreshAll(true);
  assert.equal(s.offlineMockMode.value, true);
  assert.notEqual(s.activeTabId.value, "live");
  assert.ok(s.slots.value.length > 1);
  const demo = s.capabilities.value;
  await s.toggleMockMode();
  assert.equal(s.offlineMockMode.value, true);
  assert.equal(s.capabilities.value, demo);
  assert.match(s.lastConnectionError.value, /演示/);
  await p.load("api/client").apiPost(config, { config: { shadow_mode: true } });
  assert.equal(p.calls.some(call => call.method === "POST"), false);
  ready = true;
  await s.toggleMockMode();
  assert.equal(s.offlineMockMode.value, false);
  assert.deepEqual(s.capabilities.value, live);
  assert.deepEqual(s.slots.value, slots.slots);
});

test("F11 独立页面收到 HTTP 错误不能自动改为演示，已打开的确认在成功切换后失效", async () => {
  const p = panel(() => Response.json({ error: "unavailable" }, { status: 503 }), false, true);
  const s = p.dynamics;
  await s.refreshAll(true);
  assert.equal(s.offlineMockMode.value, false);
  assert.equal(s.capabilities.value, null);
  assert.match(s.backendError.value, /503/);
  const stale = p.load("composables/useConfirm").confirmAction({ title: "test", message: "test" });
  await s.toggleMockMode();
  assert.equal(s.offlineMockMode.value, true);
  assert.equal(p.confirmState.open, false);
  assert.equal(await stale, false);
});

test("F11 旧线上响应不能清除切换失败的错误提示或污染演示槽位", async () => {
  const late = deferred(), write = deferred();
  const p = panel(({ method, path }) => {
    if (method === "POST") return write.promise;
    if (path === cap) throw Error("unreachable");
    return late.promise;
  });
  const s = p.dynamics;
  const old = p.load("api/client").apiGet(config);
  const oldWrite = s.updateSlot("chat.decider", "ignore");
  await flush();
  await s.toggleMockMode();
  await s.toggleMockMode();
  const error = s.lastConnectionError.value;
  assert.match(error, /演示/);
  late.resolve({});
  write.resolve({ slot: { slot_id: "chat.decider", active: "ignore" } });
  await old;
  await assert.rejects(oldWrite, /已切换/);
  assert.equal(s.lastConnectionError.value, error);
  assert.equal(s.slots.value.find((r: any) => r.slot_id === "chat.decider").active, "builtin");
});

for (const step of ["capabilities", "slots", "invalid"]) {
  test("F11 离开演示失败时保留整套演示状态且不向线上写入 " + step, async () => {
    const p = panel(({ path }) => {
      if (path.endsWith("/" + step)) throw Error("offline");
      return path === cap ? live : {};
    }, true);
    const s = p.dynamics;
    await s.refreshAll(false);
    const before = s.capabilities.value, demoSlots = s.slots.value;
    assert.ok(before.tabs.length > 1 && demoSlots.length);
    await s.toggleMockMode();
    assert.equal(s.offlineMockMode.value, true);
    assert.equal(s.capabilities.value, before);
    assert.equal(s.slots.value, demoSlots);
    assert.equal(s.viewRefreshKey.value, 0);
    assert.equal(s.loading.value, false);
    assert.equal(s.switchingMode.value, false);
    assert.match(s.lastConnectionError.value, /演示/);
    await p.load("api/client").apiPost(config, { config: { shadow_mode: true } });
    assert.equal(p.calls.some(c => c.method !== "GET"), false);
  });
}

test("F11 能力和槽位均就绪后只切换一次，过程中拦截写入、重复切换和刷新", async () => {
  const gate = deferred();
  const p = panel(({ method, path }) => method === "POST" ? {} : path === cap ? live : gate.promise, true);
  const s = p.dynamics, client = p.load("api/client");
  await s.refreshAll(false);
  const original = s.capabilities.value;
  const switching = s.toggleMockMode();
  await flush();
  assert.equal(s.offlineMockMode.value, true);
  assert.equal(s.switchingMode.value, true);
  assert.equal(s.capabilities.value, original);
  await assert.rejects(client.apiPost(config, {}), /切换|连接/);
  await assert.rejects(client.apiRequest(config, { method: "PATCH" }), /切换|连接/);
  await Promise.all([s.toggleMockMode(), s.refreshAll(false, true)]);
  assert.equal(p.calls.length, 2);
  gate.resolve(slots);
  await switching;
  assert.equal(s.viewRefreshKey.value, 1);
  assert.equal(s.offlineMockMode.value, false);
  assert.equal(s.switchingMode.value, false);
  assert.equal(s.activeTabId.value, "live");
  assert.deepEqual(s.capabilities.value, live);
  assert.deepEqual(s.slots.value, slots.slots);
  assert.equal(s.lastConnectionError.value, "");
  await client.apiPost(config, {});
  assert.equal(p.calls.filter(c => c.method === "POST").length, 1);
  await s.toggleMockMode();
  assert.equal(s.offlineMockMode.value, true);
  assert.equal(s.viewRefreshKey.value, 2);
  assert.equal(p.calls.length, 3);
});

test("F11 切换前取消放弃草稿，不读线上也不更改模式", async () => {
  const p = panel(undefined, true);
  const s = p.dynamics;
  await s.refreshAll(false);
  p.load("composables/useSafety").registerDirtyGuard("test", () => true);
  const task = s.toggleMockMode();
  await flush();
  assert.equal(p.confirmState.open, true);
  p.resolveConfirm(false);
  await task;
  assert.equal(s.offlineMockMode.value, true);
  assert.equal(s.viewRefreshKey.value, 0);
  assert.equal(p.calls.length, 0);
});

test("F11 线上刷新失败不会只替换能力列表，较早刷新也不能在新请求后提交", async () => {
  const first = deferred();
  let i = 0;
  const p = panel(({ path }) => {
    if (path === cap) return [first.promise, live, { ...live, tabs: [{ tab_id: "broken" }] }][i++];
    if (i === 3) throw Error("slots failed");
    return slots;
  });
  const s = p.dynamics;
  const old = s.refreshAll(false, true);
  await flush();
  await s.refreshAll(false, true);
  first.resolve({ ...live, tabs: [{ tab_id: "old" }] });
  await old;
  assert.equal(s.activeTabId.value, "live");
  assert.equal(s.viewRefreshKey.value, 1);
  await s.refreshAll(false, true);
  assert.deepEqual(s.capabilities.value, live);
  assert.equal(s.viewRefreshKey.value, 1);
  assert.equal(s.backendError.value, "slots failed");
});

test("F11/F12 切换模式清除共享目录，迟到的上一连接请求不可复原旧目录", async () => {
  const late = deferred();
  const p = panel(({ path }) => path.endsWith("/providers") ? late.promise : path === cap ? live : slots);
  const providers = p.load("composables/useProviders").useProviders();
  providers.catalog.chat = [{ id: "previous" }];
  const reading = providers.loadProviders(true);
  await p.dynamics.toggleMockMode();
  assert.deepEqual(providers.catalog.chat, []);
  late.resolve({ chat: [{ id: "stale" }] });
  await reading;
  assert.deepEqual(providers.catalog.chat, []);
  assert.equal(providers.providersLoading.value, false);
  assert.equal(providers.providersLoaded.value, false);
});
