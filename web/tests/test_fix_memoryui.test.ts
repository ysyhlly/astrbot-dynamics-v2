import assert from "node:assert/strict";
import test from "node:test";
import { deferred, flush, panel } from "./test_audit_panel_harness.ts";

const A = "one:GroupMessage:42", B = "two:GroupMessage:42";
const propsFor = (umo: string) => ({ apiPrefix: "/api/dynamics/memory", umo, availableUmos: [A, B] });
const learn = "memory/MemoryLearningTab", chronicle = "memory/MemoryChronicleTab";
function traitsTab(p: ReturnType<typeof panel>, umo: string) {
  const { position } = p.load("composables/consoleNavigation");
  position.value = { ...position.value, tab: "memory", sub: "learning", section: "traits" };
  return p.setup(learn, propsFor(umo));
}
const empty = { items: [], total: 0 };
const row = (umo: string, id = umo === A ? 11 : 22, revision = 2) => ({
  id, umo, revision, value: { text: "text" }, trait_key: "key" + id, category: "slang", status: "active",
});
const page = (umo: string, id?: number) => ({ items: [row(umo, id)], total: 1 });
const history = (umo: string, id: number) => ({
  trait: row(umo, id), revisions: [{ id: 1, revision: 1, trait_id: id }, { id: 2, revision: 2, trait_id: id }],
});
const privacy = "/chronicle/privacy";
const list = (umo: string, revision = 4) => ({ umo, privacy_revision: revision, items: [] });
const draft = { target_id: "member-9", note: "测试备注" };
const confirm = async (p: ReturnType<typeof panel>, pending: Promise<unknown>, accepted = true) => {
  await flush();
  assert.equal(p.confirmState.open, true);
  p.resolveConfirm(accepted);
  await pending;
  await flush();
};

test("U01 全部会话、私聊和跨实例行只读，切换后丢弃旧目标与确认", async () => {
  const p = panel(({ path, data }) => path.endsWith(privacy) ? list(data.umo) : empty);
  const { props, state: s } = p.setup(chronicle, propsFor(""));
  await s.loadPrivacy();
  Object.assign(s.privacyForm, draft, { umo: A });
  await s.submitManualPrivacy();
  await s.setPrivacyHidden(A, "member", draft.target_id, false);
  assert.equal(p.confirmState.open, false);
  props.umo = A;
  await flush();
  assert.equal(s.privacyForm.target_id, "");
  Object.assign(s.privacyForm, draft);
  const pending = s.submitManualPrivacy();
  await flush();
  assert.equal(p.confirmState.open, true);
  props.umo = B;
  assert.equal(p.confirmState.open, false);
  assert.equal(p.confirmState.target, "");
  assert.equal(s.privacyForm.note, "");
  p.resolveConfirm(true);
  await pending;
  await flush();
  await s.setPrivacyHidden(A, "event", "1", true);
  await s.setPrivacyHidden(A, "culture", "2", true);
  await s.setPrivacyHidden(A, "member", "3", false);
  props.availableUmos = ["one:FriendMessage:42"];
  props.umo = "one:FriendMessage:42";
  await flush();
  assert.equal(s.canWritePrivacy.value, false);
  assert.equal(p.calls.filter(c => c.method === "POST").length, 0);
  p.dispose();
});

test("U01 显示实例、群、成员编号和备注，取消、断网、响应不匹配均保留原稿，成功才清空", async () => {
  let mode = "offline";
  const p = panel(({ method, path, data }) => {
    if (!path.endsWith(privacy)) return empty;
    if (method === "GET") return list(data.umo);
    if (mode === "offline") throw Error("offline");
    if (mode === "wrong") return { ...data, umo: A };
    return { ...data, privacy_revision: 5 };
  });
  const { state: s } = p.setup(chronicle, propsFor(B));
  await s.loadPrivacy();
  Object.assign(s.privacyForm, draft);
  const pending = s.submitManualPrivacy();
  await flush();
  for (const label of [B, "成员", draft.target_id, draft.note]) assert.ok(p.confirmState.target.includes(label));
  assert.match(p.confirmState.message, /实例 two · 群 42/);
  await confirm(p, pending, false);
  assert.equal(p.calls.filter(c => c.method === "POST").length, 0);
  for (mode of ["offline", "wrong", "saved"]) {
    assert.equal(s.privacyForm.target_id, draft.target_id);
    assert.equal(s.privacyForm.note, draft.note);
    await confirm(p, s.submitManualPrivacy());
    const body = p.calls.filter(c => c.method === "POST" && c.path.endsWith(privacy)).at(-1)!.data;
    assert.deepEqual(body, { ...draft, umo: B, expected_umo: B, expected_revision: 4,
      target_type: "member", hidden: true, actor: "admin" });
  }
  assert.equal(s.privacyForm.target_id, "");
  assert.equal(s.privacyForm.note, "");
  assert.deepEqual(p.events, [["changed"]]);
  await confirm(p, s.setPrivacyHidden(B, "member", "member-9", false, "备注"));
  assert.equal(p.calls.filter(c => c.method === "POST" && c.path.endsWith(privacy)).at(-1)!.data.hidden, false);
  p.dispose();
});

test("U01 旧名单、旧版本及旧写入完成后不能影响新群草稿", async () => {
  const stale = deferred(), writing = deferred();
  let delay = false;
  const p = panel(({ method, path, data }) => {
    if (!path.endsWith(privacy)) return empty;
    if (method === "POST") return writing.promise;
    return data.umo === B ? list(B, 7) : delay ? stale.promise : list(A);
  });
  const { props, state: s } = p.setup(chronicle, propsFor(A));
  await s.loadPrivacy();
  Object.assign(s.privacyForm, draft);
  const pending = s.submitManualPrivacy();
  p.resolveConfirm(true);
  await flush();
  delay = true;
  const old = s.loadPrivacy();
  props.umo = B;
  Object.assign(s.privacyForm, { target_id: "new", note: "new-note" });
  await flush();
  stale.resolve({ ...list(A), items: [{ umo: A, target_id: "old" }] });
  writing.resolve({ ...draft, target_type: "member", umo: A, hidden: true });
  await Promise.all([old, pending]);
  assert.equal(s.privacyRevision.value, 7);
  assert.deepEqual(s.privacyItems.value, []);
  assert.equal(s.privacyForm.target_id, "new");
  assert.equal(s.privacyForm.note, "new-note");
  assert.deepEqual(p.events, []);
  p.dispose();
});

test("U02 A 慢 B 快和同群请求乱序，旧响应不能改动列表和页码", async () => {
  const slow = deferred(), older = deferred();
  const p = panel(({ path, data }) => !path.endsWith("/traits") ? empty :
    data.umo === A ? slow.promise : data.offset === "100" ? older.promise : page(B));
  const { props, state: s } = traitsTab(p, A);
  const pending = s.loadTraits();
  props.umo = B;
  await flush();
  assert.equal(s.traits.value[0].umo, B);
  s.traitsOffset.value = 100;
  const same = s.loadTraits();
  assert.equal(s.traitsLoading.value, true);
  assert.deepEqual(s.traits.value, []);
  await s.loadTraits(true);
  older.resolve({ items: [row(B, 888)], total: 101 });
  slow.resolve(page(A));
  await Promise.all([pending, same]);
  assert.deepEqual(s.traits.value, [row(B)]);
  assert.equal(s.traitsOffset.value, 0);
  assert.equal(s.traitsTotal.value, 1);
  const del = s.deleteTrait(s.traits.value[0]);
  assert.ok(p.confirmState.target.includes(B));
  assert.ok(p.confirmState.target.includes("v2"));
  await confirm(p, del);
  assert.deepEqual(p.calls.find(c => c.path.endsWith("/traits/delete"))!.data,
    { trait_id: 22, umo: B, expected_umo: B, expected_revision: 2, expected_status: "active" });
  p.dispose();
});

test("U02 B 失败时清空旧行、抽屉、编辑器及删除确认，旧动作全部失效", async () => {
  const next = deferred(), revisions = deferred();
  const p = panel(({ path, data }) => path.endsWith("/traits/revisions") ? revisions.promise :
    path.endsWith("/traits") ? data.umo === A ? page(A) : next.promise : empty);
  const { props, state: s } = traitsTab(p, A);
  await s.loadTraits();
  const old = s.traits.value[0];
  s.openEditTrait(old);
  const drawer = s.openTraitRevisions(old);
  const deletion = s.deleteTrait(old);
  assert.equal(p.confirmState.open, true);
  props.umo = B;
  assert.equal(s.traitsLoading.value, true);
  assert.equal(s.traitModalOpen.value, false);
  assert.equal(s.traitForm.valueText, "");
  assert.equal(s.revDrawerOpen.value, false);
  assert.equal(p.confirmState.open, false);
  assert.equal(s.traitsTotal.value, 0);
  assert.deepEqual(s.traits.value, []);
  next.reject(Error("offline"));
  revisions.resolve(history(A, old.id));
  p.resolveConfirm(true);
  await Promise.all([drawer, deletion]);
  await flush();
  assert.equal(s.traitsReady.value, false);
  assert.equal(s.traitsLoading.value, false);
  assert.equal(s.revDrawerTrait.value, null);
  assert.deepEqual(s.revDrawerList.value, []);
  s.openEditTrait(old);
  s.openCreateTrait();
  await Promise.all([s.saveTrait(), s.deleteTrait(old), s.rollbackTraitTo(old.id, 1), s.openTraitRevisions(old)]);
  assert.equal(s.traitModalOpen.value, false);
  assert.equal(p.calls.filter(c => c.method === "POST").length, 0);
  p.dispose();
});

test("U02 全部会话逐行绑定原始版本，版本抽屉支持乱序，回滚确认切群即失效", async () => {
  const first = deferred();
  const p = panel(({ path, data }) => path.endsWith("/traits") ? { items: [row(A), row(B)], total: 2 } :
    path.endsWith("/traits/revisions") ? data.umo === A ? first.promise : history(B, 22) :
    path.endsWith("/traits/rollback") ? history(B, 22) : empty);
  const { state: s, props } = traitsTab(p, "");
  await s.loadTraits();
  s.openEditTrait(s.traits.value[1]);
  s.traitForm.umo = A;
  await s.saveTrait();
  assert.ok(!p.calls.some(c => c.method === "POST"));
  s.traitForm.umo = B;
  await s.saveTrait();
  const old = s.openTraitRevisions(s.traits.value[0]);
  await s.openTraitRevisions(s.traits.value[1]);
  first.resolve(history(A, 11));
  await old;
  assert.equal(s.revDrawerTrait.value.id, 22);
  await s.rollbackTraitTo(11, 1);
  await s.rollbackTraitTo(22, 9);
  assert.equal(p.confirmState.open, false);
  const rollback = s.rollbackTraitTo(22, 1);
  assert.ok(p.confirmState.target.includes(B));
  await confirm(p, rollback);
  const writes = p.calls.filter(c => c.method === "POST" && c.path.includes("/traits/"));
  assert.deepEqual(writes.map(c => [c.data.trait_id, c.data.umo, c.data.expected_umo, c.data.expected_revision]),
    [[22, B, B, 2], [22, B, B, 2]]);
  assert.equal(writes[1].data.target_revision, 1);
  const pending = s.rollbackTraitTo(22, 1);
  assert.equal(p.confirmState.open, true);
  props.umo = A;
  props.umo = "";
  p.resolveConfirm(true);
  await pending;
  assert.equal(p.calls.filter(c => c.path.endsWith("/traits/rollback")).length, 1);
  p.dispose();
});

test("U02 已发出的旧群保存请求不能关闭新群编辑框或干扰保存状态", async () => {
  const old = deferred(), next = deferred();
  const p = panel(({ path, data }) => path.endsWith("/traits") ? page(data.umo)
    : path.endsWith("/traits/update") ? data.umo === A ? old.promise : next.promise : empty);
  const { props, state: s } = traitsTab(p, A);
  await s.loadTraits();
  s.openEditTrait(s.traits.value[0]);
  const pending = s.saveTrait();
  props.umo = B;
  await flush();
  s.openEditTrait(s.traits.value[0]);
  const current = s.saveTrait();
  old.resolve({ trait: row(A) });
  await pending;
  assert.equal(s.traitSaving.value, true);
  assert.equal(s.traitModalOpen.value, true);
  assert.equal(s.traitForm.umo, B);
  assert.deepEqual(p.events, []);
  next.reject(Error("版本冲突"));
  await current;
  assert.equal(s.traitSaving.value, false);
  assert.equal(s.traitModalOpen.value, true);
  assert.match(p.dynamics.toasts.value.at(-1).message, /版本冲突/);
  p.dispose();
});
