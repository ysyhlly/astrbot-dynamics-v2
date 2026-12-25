import test from "node:test";
import assert from "node:assert/strict";
import { deferred, flush, panel } from "./test_audit_panel_harness.ts";

const core = "/api/dynamics/core/config";
const memory = "/api/dynamics/memory/config";
const defaults = { enable: true, shadow_mode: false, pause: 1, rules: { kind: "one" }, takeover_groups: ["one"], custom_auth: "", limit: 2 };
const groups = [
  { id: "first", title: "第一组", items: [
    {key: "pause", type: "float"}, {key: "rules", type: "object"}, {key: "takeover_groups", type: "list"},
    {key: "custom_auth", type: "string", secret: true},
  ] },
  { id: "second", title: "第二组", items: [{ key: "limit", type: "int" }] },
];
const response = (values: Record<string, unknown> = {}) => ({
  config: { ...defaults, custom_auth_set: true, ...values }, defaults, groups,
});
const writes = (p: ReturnType<typeof panel>) => p.calls.filter(c => c.method === "POST" && !c.path.endsWith("/audit"));

test("F05 写入只收到确认且回读失败时不猜测基线，重试仅回读并保留后续编辑", async () => {
  let sent = false, fail = true;
  const p = panel(({ method, path }) => {
    if (path !== core) return {};
    if (method === "POST") { sent = true; return { ok: true }; }
    if (sent && fail) throw Error("read failed");
    return sent ? response({ limit: 5, custom_auth_set: false }) : response();
  });
  const { state: s } = p.setup("ConfigConsoleView");
  await s.loadPluginConfig("core");
  s.unlocked.value = true;
  const st = s.states.core;
  st.draft.limit = 5;
  s.toggleClearSecret("custom_auth");
  await s.saveCurrentPlugin();
  assert.equal(st.baseline.limit, 2);
  assert.equal(st.draft.custom_auth__clear, undefined);
  assert.match(st.notice, /待核实/);
  st.draft.limit = 6;
  await s.saveCurrentPlugin();
  fail = false;
  await s.refreshActivePlugin();
  assert.equal(st.baseline.limit, 5);
  assert.equal(st.draft.limit, 6);
  assert.equal(st.secretSetFlags.custom_auth, false);
  assert.equal(st.unlocked, true);
  assert.equal(st.pending.length, 0);
  assert.equal(writes(p).length, 1);
});

test("F05/F07 世界模块包裹响应保留原有保存与分组重置协议", async () => {
  let limit = 9;
  const p = panel(({ method, data }) => {
    if (method === "POST" && data.config) limit = data.config.limit;
    if (data.action === "reset") limit = 2;
    return { ok: true, data: response({ limit }) };
  });
  const { state: s } = p.setup("ConfigConsoleView");
  await s.switchPlugin("world");
  s.unlocked.value = true;
  const st = s.states.world;
  st.draft.limit = 6;
  await s.saveCurrentPlugin();
  assert.equal(st.baseline.limit, 6);
  s.unlocked.value = true;
  st.draft.pause = 7;
  const task = s.resetGroup(st.groups[1]);
  await flush();
  p.resolveConfirm(true);
  await task;
  assert.deepEqual(writes(p).map(c => c.data), [
    { config: { limit: 6 }, limit: 6 }, { action: "reset", group_id: "second" },
  ]);
  assert.equal(st.baseline.limit, 2);
  assert.equal(st.draft.pause, 7);
  assert.equal(s.unlocked.value, true);
});

test("F05 保存后切换模块不能替记忆模块提交、清空缓冲区、清除密钥或上锁", async () => {
  const save = deferred();
  let accepted = false;
  const p = panel(({ method, path }) => {
    if (path === core && method === "POST") return save.promise;
    return response({ pause: path === memory ? 10 : accepted ? 4 : 1 });
  });
  const { state: s } = p.setup("ConfigConsoleView");
  await Promise.all([s.loadPluginConfig("core"), s.loadPluginConfig("memory")]);
  s.unlocked.value = true;
  s.activeState.value.draft.pause = 4;
  const pending = s.saveCurrentPlugin();
  await flush();
  const switching = s.switchPlugin("memory");
  await flush();
  if (p.confirmState.open) p.resolveConfirm(true);
  await switching;
  s.unlocked.value = true;
  s.activeState.value.draft.pause = 11;
  s.setListFromText("takeover_groups", "  x, y, ");
  s.setObjFromText("rules", "{");
  s.toggleClearSecret("custom_auth");
  accepted = true;
  save.resolve(response({ pause: 4 }));
  await pending;
  assert.equal(s.activePluginId.value, "memory");
  assert.equal(s.activeState.value.baseline.pause, 10);
  assert.equal(s.activeState.value.draft.pause, 11);
  assert.equal(s.activeState.value.draft.custom_auth__clear, true);
  assert.equal(s.activeState.value.secretSetFlags.custom_auth, true);
  assert.equal(s.unlocked.value, true);
  assert.equal(s.listAsText("takeover_groups"), "  x, y, ");
  assert.equal(s.objAsText("rules"), "{");
  assert.equal(s.invalidJsonCount.value, 1);
  assert.equal(s.states.core.baseline.pause, 4);
  assert.equal(s.states.core.draft.pause, 4);
  assert.deepEqual(writes(p), [{ method: "POST", path: core, data: { config: { pause: 4 }, pause: 4 } }]);
});

for (const readFails of [false, true]) {
  test("F05 在途编辑保留，规范化基线仅来自已确认字段，回读失败=" + readFails, async () => {
    const save = deferred(), read = deferred();
    let sent = false;
    const p = panel(({ method, path }) => {
      if (path !== core) return {};
      if (method === "POST") { sent = true; return save.promise; }
      return sent ? read.promise : response();
    });
    const { state: s } = p.setup("ConfigConsoleView");
    await s.loadPluginConfig("core");
    s.unlocked.value = true;
    const st = s.states.core;
    st.draft.pause = 20;
    s.setObjFromText("rules", '{"kind":"sent"}');
    s.toggleClearSecret("custom_auth");
    const pending = s.saveCurrentPlugin();
    await flush();
    st.draft.pause = 4.5;
    st.draft.rules.kind = "later";
    s.setObjFromText("rules", '{"kind":');
    s.setListFromText("takeover_groups", "x, y, z");
    s.onSecretInput("custom_auth", "later-input");
    const receipt = response({ pause: 15, rules: { kind: "sent" }, custom_auth_set: false });
    save.resolve(receipt);
    await flush();
    st.draft.limit = 6;
    if (readFails) read.reject(Error("reload failed"));
    else read.resolve(receipt);
    await pending;
    assert.deepEqual(writes(p)[0].data.config, { pause: 20, rules: { kind: "sent" }, custom_auth__clear: true });
    assert.equal(st.baseline.pause, 15);
    assert.equal(st.draft.pause, 4.5);
    assert.equal(st.baseline.limit, 2);
    assert.equal(st.draft.limit, 6);
    assert.deepEqual(st.baseline.rules, { kind: "sent" });
    assert.deepEqual(st.draft.rules, { kind: "later" });
    assert.equal(s.objAsText("rules"), '{"kind":');
    assert.equal(s.invalidJsonCount.value, 1);
    assert.equal(s.listAsText("takeover_groups"), "x, y, z");
    assert.equal(st.draft.custom_auth, "later-input");
    assert.equal(st.baseline.custom_auth, "");
    assert.equal(st.secretSetFlags.custom_auth, false);
    assert.equal(s.unlocked.value, true);
    assert.doesNotMatch(JSON.stringify(p.calls), /later-input/);
    assert.doesNotMatch(JSON.stringify(p.dynamics.toasts.value), /重新锁定/);
    if (readFails) assert.match(p.dynamics.toasts.value.at(-1).message, /回读失败/);
  });
}

test("F05 已提交密钥和清除标记都不能进入基线或重发，下一次只提交新差异", async () => {
  let stored = true;
  const p = panel(({ path, method, data }) => {
    if (path !== core) return {};
    if (method === "POST" && data.config.custom_auth__clear) stored = false;
    if (method === "POST" && data.config.custom_auth) stored = true;
    return response({ custom_auth_set: stored });
  });
  const { state: s } = p.setup("ConfigConsoleView");
  await s.loadPluginConfig("core");
  const st = s.states.core;
  s.unlocked.value = true;
  s.toggleClearSecret("custom_auth");
  await s.saveCurrentPlugin();
  assert.equal(st.secretSetFlags.custom_auth, false);
  assert.equal(st.draft.custom_auth__clear, undefined);
  assert.equal(s.diffs.value.length, 0);
  s.unlocked.value = true;
  s.onSecretInput("custom_auth", "test-input");
  await s.saveCurrentPlugin();
  assert.equal(st.secretSetFlags.custom_auth, true);
  assert.equal(st.baseline.custom_auth, "");
  assert.equal(st.draft.custom_auth, "");
  assert.equal(s.unlocked.value, false);
  s.unlocked.value = true;
  st.draft.limit = 4;
  await s.saveCurrentPlugin();
  assert.deepEqual(writes(p).map(c => c.data.config), [
    { custom_auth__clear: true }, { custom_auth: "test-input" }, { limit: 4 },
  ]);
  assert.doesNotMatch(JSON.stringify(p.calls.filter(c => c.path.endsWith("/audit"))), /test-input/);
});

test("F05 提交失败切回原模块仍有草稿，确认期间取消不会提交", async () => {
  const failed = deferred();
  const p = panel(({ method }) => method === "POST" ? failed.promise : response());
  const { state: s, mount } = p.setup("ConfigConsoleView");
  await mount();
  s.unlocked.value = true;
  s.states.core.draft.enable = false;
  const cancelled = s.saveCurrentPlugin();
  await flush();
  assert.equal(p.confirmState.highDanger, true);
  p.resolveConfirm(false);
  await cancelled;
  assert.equal(writes(p).length, 0);
  s.states.core.draft.enable = true;
  s.states.core.draft.limit = 9;
  const operation = s.saveCurrentPlugin();
  await flush();
  const switching = s.switchPlugin("memory");
  await flush();
  if (p.confirmState.open) p.resolveConfirm(true);
  await switching;
  failed.reject(Error("save failed"));
  await operation;
  assert.equal(p.load("composables/useSafety").hasAnyDirtyEdits(), true);
  await s.switchPlugin("core");
  assert.equal(s.states.core.draft.limit, 9);
  assert.equal(s.states.core.baseline.limit, 2);
  assert.equal(s.diffs.value.length, 1);
  assert.equal(s.unlocked.value, true);
});

test("F05 延迟加载的旧结果不覆盖新的模块配置与草稿", async () => {
  const late = deferred();
  let calls = 0;
  const p = panel(() => calls++ ? response({ pause: 3 }) : late.promise);
  const { state: s } = p.setup("ConfigConsoleView");
  const a = s.loadPluginConfig("core");
  await s.loadPluginConfig("core");
  s.unlocked.value = true;
  s.states.core.draft.pause = 5;
  late.resolve(response());
  await a;
  assert.equal(s.states.core.baseline.pause, 3);
  assert.equal(s.states.core.draft.pause, 5);
});

for (const readFails of [true, false]) {
  test("F07 重置乙组保留甲组差异、无效 JSON、列表文本、密钥和锁，回读失败=" + readFails, async () => {
    let reset = false;
    const p = panel(({ method, path }) => {
      if (method === "POST" && path.endsWith("/reset")) {
        reset = true;
        return response({ limit: 2, pause: 20 });
      }
      if (method === "GET" && reset && readFails) throw Error("read failed");
      return response({ limit: reset ? 2 : 9, pause: reset ? 20 : 1 });
    });
    const { state: s } = p.setup("ConfigConsoleView");
    await s.loadPluginConfig("core");
    s.unlocked.value = true;
    const st = s.states.core;
    st.draft.pause = 4;
    st.draft.limit = 10;
    s.setObjFromText("rules", "{");
    s.setListFromText("takeover_groups", "one, two, ");
    s.toggleClearSecret("custom_auth");
    const task = s.resetGroup(st.groups[1]);
    await flush();
    p.resolveConfirm(true);
    await task;
    assert.deepEqual(writes(p), [{ method: "POST", path: core + "/reset", data: { group_id: "second" } }]);
    assert.equal(st.baseline.limit, 2);
    assert.equal(st.draft.limit, 2);
    assert.equal(st.baseline.pause, 1);
    assert.equal(st.draft.pause, 4);
    assert.equal(st.draft.custom_auth__clear, true);
    assert.equal(s.objAsText("rules"), "{");
    assert.equal(s.invalidJsonCount.value, 1);
    assert.equal(s.listAsText("takeover_groups"), "one, two, ");
    assert.deepEqual(s.diffs.value.map((d: any) => d.key).sort(), ["custom_auth__clear", "pause", "takeover_groups"]);
    assert.equal(s.unlocked.value, true);
  });
}

test("F07 目标组重置后清理原有缓冲，确认后继续编辑的值仍待保存", async () => {
  const done = deferred();
  let reset = false;
  const p = panel(({ path }) => {
    if (path.endsWith("/reset")) { reset = true; return done.promise; }
    return reset ? response({ custom_auth_set: false }) : response({ pause: 6 });
  });
  const { state: s } = p.setup("ConfigConsoleView");
  await s.loadPluginConfig("core");
  s.unlocked.value = true;
  s.setObjFromText("rules", "invalid");
  s.setListFromText("takeover_groups", "a,b");
  s.onSecretInput("custom_auth", "unsaved");
  const task = s.resetGroup(s.states.core.groups[0]);
  await flush();
  p.resolveConfirm(true);
  await flush();
  s.states.core.draft.pause = 3;
  done.resolve(response());
  await task;
  assert.equal(s.states.core.baseline.pause, 1);
  assert.equal(s.states.core.draft.pause, 3);
  assert.equal(s.invalidJsonCount.value, 0);
  assert.deepEqual(JSON.parse(s.objAsText("rules")), { kind: "one" });
  assert.equal(s.listAsText("takeover_groups"), "one");
  assert.equal(s.states.core.draft.custom_auth, "");
  assert.equal(s.unlocked.value, true);
  assert.equal(s.diffs.value.length, 1);
});
