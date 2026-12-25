import test from "node:test";
import assert from "node:assert/strict";
import { deferred, flush, panel } from "./test_audit_panel_harness.ts";

const apiPrefix = "/api/dynamics/core";
const usage = (range: string, calls: number) => ({
  range, summary: { total_calls: calls, total_tokens: calls * 10 },
  series: [{ label: range, calls }], by_plugin: [], by_model: [], by_umo: [], recent: [],
});

test("F01 旧范围或相同范围旧插件请求的结果和错误不覆盖最新图表", async () => {
  const requests = [deferred(), deferred(), deferred(), deferred()];
  let index = 0;
  const p = panel(() => requests[index++].promise);
  const { state: s } = p.setup("core/CoreTokensTab", { apiPrefix });
  const day = s.loadTokens();
  s.range.value = "7d";
  const week = s.loadTokens();
  s.pluginFilter.value = "memory";
  const memory = s.loadTokens();
  s.pluginFilter.value = "";
  const latest = s.loadTokens();
  requests[1].reject(Error("old error"));
  await week;
  assert.equal(s.loading.value, true);
  requests[3].resolve(usage("7d", 72));
  await latest;
  assert.equal(s.loading.value, false);
  requests[0].resolve(usage("24h", 24));
  requests[2].resolve(usage("7d", 4));
  await Promise.all([day, memory]);
  assert.equal(s.summary.value.total_calls, 72);
  assert.equal(s.chartGeom.value.bars[0].label, "7d");
  assert.equal(s.chartGeom.value.bars[0].calls, 72);
  assert.deepEqual(p.dynamics.toasts.value, []);
});

test("F02 预览清空时单独读取全部插件和全部时间，取消无写入，确认使用全量审计", async () => {
  const p = panel(({ path, data }) => path.endsWith("/reset") ? { deleted: 201 }
    : usage(data.range, data.range === "all" ? 200 : 4));
  const { state: s } = p.setup("core/CoreTokensTab", { apiPrefix });
  s.pluginFilter.value = "memory";
  await s.loadTokens();
  const first = s.resetTokens();
  await flush();
  assert.deepEqual(p.calls.at(-1)?.data, { range: "all" });
  assert.match(p.confirmState.target, /200/);
  assert.match(p.confirmState.warning, /所有会话.*冷却/);
  assert.equal(s.summary.value.total_calls, 4);
  p.resolveConfirm(false);
  await first;
  assert.equal(p.calls.some(c => c.method === "POST"), false);
  const second = s.resetTokens();
  await flush();
  p.resolveConfirm(true);
  await second;
  const writes = p.calls.filter(c => c.method === "POST");
  assert.deepEqual(writes[0], { method: "POST", path: apiPrefix + "/tokens/reset", data: {} });
  const detail = JSON.parse(writes.find(c => c.path.endsWith("/audit"))!.data.detail);
  assert.equal(detail.previous_calls, 200);
  assert.equal(detail.deleted, 201);
  assert.equal(s.resetVersion.value, 1);
});

test("F02 全量读取失败时不替换为当前筛选数量，也不并发弹出重复确认", async () => {
  const p = panel(() => { throw Error("unavailable"); });
  const { state: s } = p.setup("core/CoreTokensTab", { apiPrefix });
  s.data.value = usage("24h", 4);
  const a = s.resetTokens(), b = s.resetTokens();
  await flush();
  assert.doesNotMatch(p.confirmState.target, /4/);
  assert.match(p.confirmState.target, /全部.*(未知|未能|无法|不可用)/);
  p.resolveConfirm(false);
  await Promise.all([a, b]);
  assert.equal(p.calls.length, 1);
  assert.equal(s.resetting.value, false);
});

test("F09 旧矩阵不能盖过接管提交后的回读，旧请求不结束最新加载", async () => {
  const first = deferred(), second = deferred(), final = deferred();
  const row = { umo: "qq:group:1", group_id: "1", takeover_enabled: true };
  const queue = [first, second, final];
  const p = panel(({ method }) => method === "POST" ? { enabled: false } : queue.shift()!.promise);
  const { state: s } = p.setup("core/CoreSessionsTab", { apiPrefix, sessions: [], health: null, shadowMode: false });
  const old = s.loadMatrix(), olderError = s.loadMatrix();
  const toggle = s.toggleSession(row, false);
  await flush();
  p.resolveConfirm(true);
  await flush();
  second.reject(Error("late"));
  await olderError;
  assert.equal(s.matrixLoading.value, true);
  final.resolve({ items: [{ ...row, takeover_enabled: false }] });
  await toggle;
  await flush();
  first.resolve({ items: [row] });
  await old;
  assert.equal(s.matrixRows.value[0].takeover_enabled, false);
  assert.equal(s.matrixError.value, false);
  assert.equal(s.matrixLoading.value, false);
  assert.equal(p.calls.filter(c => c.path.endsWith("/matrix")).length, 3);
});

test("F09 取消、接口失败或重复点击不提前翻转接管开关，回读失败仍保留已确认值", async () => {
  const row = { umo: "qq:GroupMessage:5", group_id: "5", takeover_enabled: true };
  let fail = true;
  const p = panel(({ method }) => {
    if (fail || method === "GET") throw Error("unreachable");
    return { enabled: false };
  });
  const { state: s } = p.setup("core/CoreSessionsTab", { apiPrefix, sessions: [], health: null, shadowMode: false });
  s.matrixRows.value = [row];
  const input = { checked: false };
  const cancel = s.onToggleChange(row, { target: input });
  assert.equal(input.checked, true);
  p.resolveConfirm(false);
  await cancel;
  assert.equal(p.calls.length, 0);
  input.checked = false;
  const rejected = s.onToggleChange(row, { target: input });
  p.resolveConfirm(true);
  await rejected;
  assert.equal(input.checked, true);
  assert.equal(s.matrixRows.value[0].takeover_enabled, true);
  fail = false;
  const save = s.toggleSession(row, false);
  const duplicate = s.toggleSession(row, false);
  p.resolveConfirm(true);
  await Promise.all([save, duplicate]);
  await flush();
  assert.equal(s.matrixRows.value[0].takeover_enabled, false);
  assert.equal(s.matrixError.value, true);
  assert.equal(p.calls.filter(c => c.method === "POST").length, 2);
});

test("F10 在群、共享规则间切换分别保留 4.5 秒与继承设置，失败仍在原范围", async () => {
  const group = "qq:GroupMessage:42", shared = "42", other = "qq:GroupMessage:*";
  const p = panel(({ method, path }) => {
    if (method === "POST" || path.endsWith("/matrix")) return {};
    if (p.calls.length > 1) throw Error("offline");
    return { profiles: { [shared]: { debounce_seconds: 2, shadow_mode: false } } };
  });
  const { state: s } = p.setup("core/CoreSessionsTab", { apiPrefix, sessions: [], health: null, shadowMode: false });
  const select = (value: string) => s.selectProfileScope({ target: { value } });
  s.openGroupProfile({ umo: group, scope_chain: [group, shared, other], profile_override: { debounce_seconds: 1 } });
  s.profileForm.debounce_seconds = 4.5;
  await select(shared);
  assert.equal(s.profileForm.shadow_mode, "false");
  s.profileForm.debounce_seconds = "";
  s.profileForm.shadow_mode = "inherit";
  await select(group);
  assert.equal(s.editingGroupId.value, group);
  assert.equal(s.profileForm.debounce_seconds, 4.5);
  await select(shared);
  assert.equal(s.profileForm.debounce_seconds, "");
  assert.equal(s.profileForm.shadow_mode, "inherit");
  await select(other);
  assert.equal(s.editingGroupId.value, shared);
  assert.equal(s.profileForm.debounce_seconds, "");
  const save = s.saveGroupProfile();
  await flush();
  assert.match(p.confirmState.title, /共享/);
  p.resolveConfirm(true);
  await save;
  assert.deepEqual(p.calls.find(c => c.method === "POST")?.data, { group_id: shared, clear: true });
  assert.equal(s.profileDrawerOpen.value, true);
  await select(group);
  assert.equal(s.profileForm.debounce_seconds, 4.5);
  await s.saveGroupProfile();
  assert.equal(p.calls.filter(c => c.method === "POST").at(-1)?.data.debounce_seconds, 4.5);
  assert.equal(s.profileDrawerOpen.value, false);
});

test("F12 两次强刷后旧目录、错误和 finally 不影响最新请求，普通读取复用进行中的请求", async () => {
  const queue = [deferred(), deferred(), deferred(), deferred()];
  let i = 0;
  const p = panel(() => queue[i++].promise);
  const s = p.load("composables/useProviders").useProviders();
  const a = s.loadProviders(true), b = s.loadProviders(true);
  queue[1].resolve({ chat: [{ id: "new" }, { id: "new" }] });
  await b;
  queue[0].resolve({ chat: [{ id: "old" }] });
  await a;
  assert.deepEqual(s.catalog.all.map((x: any) => x.id), ["new"]);
  const c = s.loadProviders(true), d = s.loadProviders(true);
  queue[2].reject(Error("stale"));
  await c;
  assert.equal(s.providersLoading.value, true);
  assert.equal(s.providersError.value, "");
  let reused = false;
  const again = s.loadProviders().then(() => { reused = true; });
  await flush();
  assert.equal(reused, false);
  queue[3].reject(Error("latest"));
  await Promise.all([d, again]);
  assert.equal(s.providersLoading.value, false);
  assert.equal(s.providersError.value, "latest");
  assert.equal(s.catalog.chat[0].id, "new");
  assert.equal(i, 4);
});

test("F13 最新群和周期统一决定榜单、标题和分页，旧页不触发回退", async () => {
  const week = deferred(), month = deferred(), newGroup = deferred();
  const queue = [week, month, newGroup];
  const p = panel(({ path }) => path.endsWith("/sessions") ? queue.shift()!.promise : {});
  const { state: s } = p.setup("SteamView", { apiPrefix: "/api/dynamics/steam" });
  s.sessionOffset.value = 60;
  const old = s.loadSessions();
  s.selectPeriod("month");
  s.selectGroup("42");
  await flush();
  const result = (label: string) => ({
    period_label: label, date_label: label, items: [{ id: label }], total: 64,
    leaderboard: [{ steam_id: label }], top_games: [{ game_id: label }],
  });
  newGroup.resolve(result("月榜"));
  await flush();
  s.sessionOffset.value = 30;
  month.resolve(result("其他群"));
  week.resolve({ ...result("周榜"), items: [], total: 1 });
  await old;
  await flush();
  assert.equal(s.sessionPeriod.value, "month");
  assert.equal(s.periodLabel.value, "月榜");
  assert.equal(s.dateLabel.value, "月榜");
  assert.equal(s.sessions.value[0].id, "月榜");
  assert.equal(s.sessionsTotal.value, 64);
  assert.equal(s.leaderboard.value[0].steam_id, "月榜");
  assert.equal(s.topGames.value[0].game_id, "月榜");
  assert.equal(s.sessionOffset.value, 30);
  assert.equal(p.calls.filter(c => c.path.endsWith("/sessions")).length, 3);
});

test("F13 同周期连续刷新仅接收最后请求，有效空页仍回退一次", async () => {
  const first = deferred(), second = deferred();
  let i = 0;
  const p = panel(() => [first.promise, second.promise, { total: 31, items: [{ id: "valid" }] }][i++]);
  const { state: s } = p.setup("SteamView", { apiPrefix: "/api/dynamics/steam" });
  s.sessionOffset.value = 60;
  const a = s.loadSessions(), b = s.loadSessions();
  first.resolve({ total: 1, items: [] });
  await a;
  assert.equal(i, 2);
  second.resolve({ total: 31, items: [] });
  await b;
  assert.equal(i, 3);
  assert.equal(s.sessionOffset.value, 30);
  assert.equal(s.sessions.value[0].id, "valid");
});
