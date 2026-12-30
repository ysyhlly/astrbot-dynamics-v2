import test from "node:test";
import assert from "node:assert/strict";
import { deferred, flush, panel } from "./test_audit_panel_harness.ts";

const apiPrefix = "/api/dynamics/core";
const decider = "chat.decider", horizon = "world.horizon_source";
const slot = (slot_id: string, active: string | string[]) => ({
  slot_id, mode: Array.isArray(active) ? "multi" : "single", active, candidates: [],
});
const selections = { [decider]: "extension:pending", [horizon]: ["source:ok", "source:later"] };
const backup = {
  version: "2.0", exported_at: 1234, config: { debounce_seconds: 3 },
  group_profiles: { "qq:GroupMessage:2": { shadow_mode: true } }, slot_selections: selections,
};
const configPath = apiPrefix + "/config";
const writes = (p: ReturnType<typeof panel>) => p.calls.filter(c => c.method === "POST" && !c.path.endsWith("/audit"));

test("核心概览使用调度器实际容量，支持旧版和健康快照，缺失时不编造并发数", async () => {
  const p = panel();
  const { state: s } = p.setup("CoreOverviewView", { apiPrefix });
  const stats = () => [s.inFlightCount.value, s.maxConcurrency.value, s.budgetPct.value];
  assert.deepEqual(stats(), [undefined, undefined, undefined]);
  s.overview.value = { budget: { active: 1, capacity: 8, in_flight: 3, max_concurrency: 2 } };
  assert.deepEqual(stats(), [1, 8, 13]);
  s.overview.value = { budget: { in_flight: 0, max_concurrency: 4 } };
  assert.deepEqual(stats(), [0, 4, 0]);
  s.overview.value = { budget: { active: 3, limit: 6 } };
  assert.deepEqual(stats(), [3, 6, 50]);
  s.overview.value = { budget: { active: -1, capacity: 0 } };
  s.health.value = { budget: { active: 2, capacity: 10 } };
  assert.deepEqual(stats(), [2, 10, 20]);
  s.health.value = null;
  assert.deepEqual(stats(), [undefined, undefined, undefined]);
  p.dispose();
});

test("控制台保存并发上限并回读，概览重载后迟到的旧请求不能回滚容量", async () => {
  let capacity = 2;
  const old = deferred();
  let initial = true;
  const p = panel(({ path, method, data }) => {
    if (path === configPath) {
      if (method === "POST") capacity = data.config.max_concurrent_agents;
      return { config: { max_concurrent_agents: capacity } };
    }
    if (path.endsWith("/overview")) {
      if (!initial) return { budget: { active: 1, capacity } };
      initial = false;
      return old.promise;
    }
    return {};
  });
  const { state: core } = p.setup("CoreOverviewView", { apiPrefix });
  const previous = core.load();
  const { state: settings } = p.setup("ConfigConsoleView");
  await settings.loadPluginConfig("core");
  settings.unlocked.value = true;
  settings.states.core.draft.max_concurrent_agents = 8;
  const saving = settings.saveCurrentPlugin();
  await flush();
  p.resolveConfirm(true);
  await saving;
  assert.equal(settings.states.core.baseline.max_concurrent_agents, 8);
  await core.load();
  old.resolve({ budget: { active: 1, capacity: 2 } });
  await previous;
  assert.equal(core.maxConcurrency.value, 8);
  assert.equal(core.budgetPct.value, 13);
  p.dispose();
});

test("离线模拟与实际概览使用相同预算字段，保存容量后重进概览即可读到", async () => {
  const p = panel(undefined, true);
  await p.load("api/client").apiPost(configPath, { config: { max_concurrent_agents: 5 } });
  const { state: s } = p.setup("CoreOverviewView", { apiPrefix });
  await s.load();
  assert.deepEqual(s.overview.value.budget, { active: 1, capacity: 5 });
  assert.equal(s.budgetPct.value, 20);
  p.dispose();
});

test("F03 全局控制台识别完整备份并走核心导入协议，只覆盖同名草稿", async () => {
  let imported = false;
  const p = panel(({ path, data }) => {
    if (path.endsWith("/slots")) return { slots: [slot(decider, imported ? "extension:pending" : "builtin"), slot(horizon, [])] };
    if (path.endsWith("/import")) {
      imported = true;
      return { ok: true, ...data };
    }
    return { config: { debounce_seconds: imported ? 3 : 1, enable: true } };
  });
  const { state: s } = p.setup("ConfigConsoleView");
  await s.loadPluginConfig("core");
  s.unlocked.value = true;
  s.states.core.draft.enable = false;
  s.importJsonText.value = JSON.stringify(backup);
  const task = s.submitImportJson();
  await flush();
  assert.match(p.confirmState.message, /chat\.decider.*extension:pending/);
  assert.equal(p.confirmState.highDanger, true);
  p.resolveConfirm(true);
  await task;
  assert.deepEqual(writes(p), [{ method: "POST", path: configPath + "/import", data: {
    config: backup.config, group_profiles: backup.group_profiles, slot_selections: selections,
  } }]);
  assert.equal(s.states.core.baseline.debounce_seconds, 3);
  assert.equal(s.states.core.draft.enable, false);
  assert.equal(s.unlocked.value, true);
  assert.match(s.slotReport.value.join(" "), /当前生效 extension:pending/);
  assert.match(s.slotReport.value.join(" "), /等待加载 source:ok、source:later/);
});

test("F06 全局控制台普通配置导入也需明确正式发言风险，取消不提交", async () => {
  const p = panel(({ path }) => path === configPath ? { config: { enable: true, shadow_mode: true } } : {});
  const { state: s } = p.setup("ConfigConsoleView");
  await s.loadPluginConfig("core");
  s.importJsonText.value = JSON.stringify({ plugin: "core", config: { shadow_mode: false } });
  const task = s.submitImportJson();
  await flush();
  assert.match(p.confirmState.message, /真实发送/);
  assert.equal(p.confirmState.highDanger, true);
  p.resolveConfirm(false);
  await task;
  assert.equal(writes(p).length, 0);
  assert.equal(s.states.core.baseline.shadow_mode, true);
});

test("F03 备份原样往返，确认前展示变化，区分保存值、实际生效与等待注册的提供方", async () => {
  let imported = false;
  const p = panel(({ path, data }) => {
    if (path.endsWith("/export")) return backup;
    if (path.endsWith("/slots")) return { slots: [slot(decider, "builtin"), slot(horizon, imported ? ["source:ok"] : [])] };
    if (path.endsWith("/import")) {
      imported = true;
      return { ok: true, ...data };
    }
    return path === configPath ? { config: backup.config } : {};
  });
  const { state: s } = p.setup("core/CoreConfigTab", { apiPrefix });
  await s.exportConfigJson();
  assert.deepEqual(JSON.parse(p.downloads[0]), backup);
  s.importJsonText.value = p.downloads[0];
  s.importModalOpen.value = true;
  const importing = s.submitImportJson();
  await flush();
  assert.equal(p.confirmState.highDanger, true);
  const text = [p.confirmState.message, p.confirmState.target, p.confirmState.warning].join(" ");
  for (const value of [decider, horizon, "builtin", "extension:pending", "source:later"]) assert.ok(text.includes(value), value);
  assert.equal(writes(p).length, 0);
  p.resolveConfirm(true);
  await importing;
  assert.deepEqual(writes(p), [{ method: "POST", path: configPath + "/import", data: {
    config: backup.config, group_profiles: backup.group_profiles, slot_selections: selections,
  } }]);
  assert.equal(s.importModalOpen.value, false);
  assert.equal(p.calls.filter(c => c.path.endsWith("/slots")).length, 2);
  assert.deepEqual(p.dynamics.slots.value[1].active, ["source:ok"]);
  const report = s.slotReport.value.join(" ");
  assert.match(report, /chat\.decider.*已保存.*extension:pending.*生效.*builtin.*等待加载.*extension:pending/);
  assert.match(report, /world\.horizon_source.*生效.*source:ok.*等待加载.*source:later/);
  assert.doesNotMatch(report, /等待加载[^。]*source:ok/);
  assert.equal(s.config.debounce_seconds, 3);
});

test("F03/F11 仅用面板离线数据导出再导入，保存与生效选择可回查且无宿主写入", async () => {
  const p = panel(undefined, true);
  const { state: s } = p.setup("core/CoreConfigTab", { apiPrefix });
  const provider = "sample_ext:custom_decider";
  await p.dynamics.updateSlot(decider, provider);
  await s.exportConfigJson();
  const copy = JSON.parse(p.downloads[0]);
  assert.equal(copy.slot_selections[decider], provider);
  await p.dynamics.updateSlot(decider, "builtin");
  s.importJsonText.value = p.downloads[0];
  const task = s.submitImportJson();
  await flush();
  p.resolveConfirm(true);
  await task;
  assert.equal(p.dynamics.slots.value.find((r: any) => r.slot_id === decider).active, provider);
  assert.equal(s.slotVerified.value, true);
  await s.exportConfigJson();
  assert.deepEqual(JSON.parse(p.downloads[1]).slot_selections, copy.slot_selections);
  assert.equal(p.calls.length, 0);
});

test("F03 独立槽位包与空多选按后端协议传递，取消不提交，普通配置仍可导入", async () => {
  const p = panel(({ path, data, method }) => {
    if (path.endsWith("/slots")) return { slots: [slot(horizon, [])] };
    if (method === "POST") return { ok: true, ...data };
    return { config: {} };
  });
  const { state: s } = p.setup("core/CoreConfigTab", { apiPrefix });
  const importValue = async (input: any, accept: boolean) => {
    s.importJsonText.value = JSON.stringify(input);
    const request = s.submitImportJson();
    await flush();
    assert.equal(p.confirmState.open, true);
    p.resolveConfirm(accept);
    await request;
  };
  const onlySlots = { slot_selections: { [horizon]: [] } };
  await importValue(onlySlots, false);
  assert.equal(writes(p).length, 0);
  await importValue(onlySlots, true);
  await importValue({ debounce_seconds: 1 }, true);
  assert.deepEqual(writes(p).map(c => c.data), [onlySlots, { config: { debounce_seconds: 1 } }]);
});

test("F03 非法选择、未知槽、错误模块与错误包结构不确认、不写入", async () => {
  const p = panel(() => ({ slots: [slot(decider, "builtin"), slot(horizon, [])] }));
  const { state: s } = p.setup("core/CoreConfigTab", { apiPrefix });
  const invalid = [
    { plugin: "memory", config: {} }, { config: [] }, { group_profiles: [] },
    ...[[], "bad", { unknown: "x" }, { [decider]: " " }, { [decider]: [] }, { [horizon]: "x" },
      { [horizon]: ["ok", 123] }].map(slot_selections => ({ config: {}, slot_selections })),
  ];
  for (const input of invalid) {
    s.importJsonText.value = JSON.stringify(input);
    const request = s.submitImportJson();
    await flush();
    assert.equal(p.confirmState.open, false, s.importJsonText.value);
    await request;
    assert.equal(s.importing.value, false);
  }
  assert.equal(writes(p).length, 0);
});

test("F03 槽位回读失败或保存值不符时保留待核实提示，不能把提交当作生效", async () => {
  let imported = false;
  const p = panel(({ path }) => {
    if (path.endsWith("/import")) {
      imported = true;
      return { ok: true, slot_selections: { [decider]: "different" } };
    }
    if (path.endsWith("/slots")) {
      if (imported) throw Error("not reachable");
      return { slots: [slot(decider, "builtin")] };
    }
    return { config: {} };
  });
  const { state: s } = p.setup("core/CoreConfigTab", { apiPrefix });
  s.importJsonText.value = JSON.stringify({ slot_selections: { [decider]: "desired" } });
  const task = s.submitImportJson();
  await flush();
  p.resolveConfirm(true);
  await task;
  assert.equal(writes(p).length, 1);
  assert.match(s.slotReport.value.join(" "), /待核实/);
  assert.equal(p.dynamics.toasts.value.some((t: any) => t.kind === "success"), false);
});

test("F04 写入已成功但回读失败时明确待核实并禁止重复保存，重新读取恢复正常", async () => {
  let saved = false, fail = true;
  const p = panel(({ method, path }) => {
    if (path !== configPath) return {};
    if (method === "POST") saved = true;
    else if (saved && fail) throw Error("offline");
    return { config: { debounce_seconds: saved ? 4 : 1 } };
  });
  const { state: s } = p.setup("core/CoreConfigTab", { apiPrefix });
  await s.load();
  s.unlocked.value = true;
  s.config.debounce_seconds = 4;
  await s.saveConfig();
  assert.equal(s.unlocked.value, false);
  assert.equal(s.diffs.value.length, 0);
  assert.equal(s.verificationPending.value, true);
  assert.equal(s.baseline.value.debounce_seconds, 4);
  assert.equal(p.dynamics.toasts.value.some((t: any) => t.kind === "success"), false);
  assert.match(p.dynamics.toasts.value.at(-1).message, /已保存.*待核实/);
  await s.saveConfig();
  assert.equal(writes(p).length, 1);
  fail = false;
  await s.load(false);
  assert.equal(s.verificationPending.value, false);
  assert.deepEqual(p.events, [["saved"]]);
});

test("F04 写入失败保留未保存草稿，重试成功后才重新锁定，回读采用实际规范化值", async () => {
  let fail = true;
  const p = panel(({ method, path }) => {
    if (path !== configPath) return {};
    if (method === "POST" && fail) throw Error("not saved");
    return { config: { debounce_seconds: fail ? 2 : 15 } };
  });
  const { state: s } = p.setup("core/CoreConfigTab", { apiPrefix });
  await s.load();
  s.unlocked.value = true;
  s.config.debounce_seconds = 20;
  await s.saveConfig();
  assert.equal(s.unlocked.value, true);
  assert.equal(s.diffs.value.length, 1);
  assert.equal(s.baseline.value.debounce_seconds, 2);
  assert.deepEqual(p.events, []);
  fail = false;
  await s.saveConfig();
  assert.equal(s.config.debounce_seconds, 15);
  assert.equal(s.unlocked.value, false);
  assert.deepEqual(p.events, [["saved"]]);
  assert.match(p.dynamics.toasts.value.at(-1).message, /重新锁定/);
});

for (const view of ["core/CoreConfigTab", "ConfigConsoleView"]) {
  test("F06 " + view + " 关闭影子模式时提示真实发言、排除群和单群覆盖，取消不保存", async () => {
    const groups = ["qq:GroupMessage:42", "qq:GroupMessage:43", "qq:GroupMessage:44"];
    const config = { enable: true, shadow_mode: true, takeover_all: true, takeover_groups: [], exclude_groups: ["44"] };
    const profiles = { [groups[1]]: { shadow_mode: true }, "qq:GroupMessage:45": { shadow_mode: false } };
    const gate = deferred();
    const p = panel(({ path, method }) => {
      if (path.endsWith("/matrix")) return { items: [
        ...groups.map((umo, i) => ({ umo, scope_key: umo, scope_chain: [umo, String(42+i)], group_id: String(42+i), takeover_enabled: i < 2 })),
        { umo: "private-id", is_private: true, takeover_enabled: true },
      ] };
      if (path.endsWith("/group_profiles")) return { profiles };
      if (method === "POST" && path === configPath) return gate.promise;
      return { config, group_profiles: profiles };
    });
    const { state: s } = p.setup(view, { apiPrefix, trackedGroups: groups });
    const consoleView = view === "ConfigConsoleView";
    if (consoleView) await s.loadPluginConfig("core");
    else await s.load();
    const draft = consoleView ? s.activeState.value.draft : s.config;
    const save = consoleView ? s.saveCurrentPlugin : s.saveConfig;
    s.unlocked.value = true;
    draft.shadow_mode = false;
    const task = save();
    await flush();
    assert.equal(p.confirmState.highDanger, true);
    const text = [p.confirmState.title, p.confirmState.message, p.confirmState.target, p.confirmState.warning].join(" ");
    assert.match(text, /真实发言|真实发送|实际发言/);
    assert.match(text, /42/);
    assert.match(text, /强制影子.*43/);
    assert.match(text, /排除.*44/);
    assert.match(text, /强制正式.*45/);
    assert.doesNotMatch(text, /private-id/);
    p.resolveConfirm(false);
    await task;
    assert.equal(writes(p).length, 0);
    assert.equal(s.unlocked.value, true);
    assert.equal(s.diffs.value.length, 1);
    const approved = save();
    await flush();
    draft.enable = false;
    p.resolveConfirm(true);
    await flush();
    assert.deepEqual(writes(p)[0].data.config, { shadow_mode: false });
    gate.resolve({ config: { ...config, shadow_mode: false } });
    await approved;
  });
}
