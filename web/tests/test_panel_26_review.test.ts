import assert from "node:assert/strict";
import test from "node:test";
import { deferred, flush, panel } from "./test_audit_panel_harness.ts";

const props = () => ({ apiPrefix: "/api/dynamics/world", personaId: "a" });
const posts = (p: ReturnType<typeof panel>) => p.calls.filter(c => c.method === "POST" && !c.path.endsWith("/audit"));

test("切换角色中断本地文件读取，丢弃旧表单和等待确认的删除", async t => {
  let aborted = 0;
  class Reader {
    onabort?: () => void;
    readAsDataURL() {}
    abort() { aborted++; this.onabort?.(); }
  }
  const old = Object.getOwnPropertyDescriptor(globalThis, "FileReader");
  Object.defineProperty(globalThis, "FileReader", { configurable: true, value: Reader });
  t.after(() => old ? Object.defineProperty(globalThis, "FileReader", old) : Reflect.deleteProperty(globalThis, "FileReader"));
  const p = panel();
  const tab = p.setup("world/WorldHorizonsTab", props());
  const s = tab.state;
  await tab.mount();
  const safety = p.load("composables/useSafety");
  assert.equal(safety.hasAnyDirtyEdits(), false);
  s.sourceForm.name = "source";
  s.clipForm.text = "draft";
  s.interestForm.topic = "topic";
  Object.assign(s.discussionForm, { group_id: "42", topic: "topic", question: "question" });
  assert.equal(safety.hasAnyDirtyEdits(), true);
  const upload = s.uploadBookFile({ target: { files: [{ name: "test.txt" }] } });
  const deletion = s.actNote("old", "delete");
  tab.props.personaId = "b";
  p.resolveConfirm(true);
  await Promise.all([upload, deletion]);
  await s.mutateDiscussion("create");
  assert.equal(aborted, 1);
  assert.equal(safety.hasAnyDirtyEdits(), false);
  assert.deepEqual(posts(p), []);
  p.dispose();
});

test("角色切换取消时下拉保持原值，旧角色总览迟到无效", async () => {
  const late = deferred();
  const p = panel(({ data }) => data.persona_id === "a" ? late.promise : { persona_id: "b" });
  const hero = p.setup("world/WorldStageHero", { ...props(), availablePersonas: ["a", "b"], characterName: "甲" });
  const target = { value: "b" };
  hero.state.requestPersona({ target });
  assert.equal(target.value, "a");
  assert.deepEqual(p.events[0], ["update:personaId", "b"]);
  const { state: s } = p.setup("WorldView", { tab: { api_prefix: props().apiPrefix } });
  s.personaId.value = "a";
  const old = s.loadOverview();
  p.load("composables/useSafety").registerDirtyGuard("draft", () => true);
  const cancelled = s.handlePersonaChange("b");
  p.resolveConfirm(false);
  await cancelled;
  assert.equal(s.personaId.value, "a");
  const change = s.handlePersonaChange("b");
  p.resolveConfirm(true);
  await change;
  late.resolve({ persona_id: "a" });
  await old;
  assert.equal(s.overview.value.persona_id, "b");
});

test("书架、分页和同书同章的迟到响应不会覆盖最近选择", async () => {
  const oldBook = deferred(), oldList = deferred(), oldChapter = deferred();
  let chapters = 0;
  const p = panel(({ path, data }) => {
    if (path.endsWith("/bookshelf")) return data.persona_id === "a" ? oldBook.promise : { items: [{ book_id: "b" }] };
    if (path.endsWith("/candidates")) return data.persona_id === "a" ? oldList.promise : { items: [{ title: data.status }] };
    if (path.endsWith("/chapters")) return { chapters_meta: [{ index: 0 }] };
    if (path.endsWith("/chapter")) return ++chapters === 1 ? oldChapter.promise : { text: "new" };
    return {};
  });
  const tab = p.setup("world/WorldHorizonsTab", props());
  const s = tab.state;
  const before = tab.mount();
  tab.props.personaId = "b";
  s.candidateStatus.value = "skipped";
  await s.loadCandidates(true);
  oldList.resolve({ items: [{ title: "old" }] });
  oldBook.resolve({ items: [{ book_id: "a" }] });
  await before;
  assert.equal(s.books.value[0].book_id, "b");
  assert.equal(s.candidates.value[0].title, "skipped");
  const opening = s.openBookReader({ book_id: "b" });
  await flush();
  await s.loadChapter(0);
  oldChapter.resolve({ text: "old" });
  await opening;
  assert.equal(s.readerText.value, "new");
  p.dispose();
});

test("音视频链接保存为条目，单源轮询呈现部分成功，审核与公开分开确认", async () => {
  const p = panel(({ data }) => data.action === "poll" ? { ok: true, data: {
    polled: 3, inserted: 2, updated: 1, duplicate: 4, failed: 1, backoff: 1, errors: ["503"],
  } } : {});
  const { state: s } = p.setup("world/WorldHorizonsTab", props());
  s.applySourceTemplate({ source_kind: "video_media", title: "视频", default_config: { items: [], mode: "clip" } });
  await s.addSource();
  assert.equal(posts(p).length, 0);
  s.sourceForm.url = " https://example.invalid/v ";
  await s.addSource();
  assert.deepEqual(posts(p)[0].data.config, { items: [{ title: "视频", url: "https://example.invalid/v" }], mode: "clip" });
  await s.mutateSource("s1", "poll");
  assert.equal(posts(p)[1].data.source_id, "s1");
  assert.match(p.dynamics.toasts.value.at(-1).message, /新增 2.*更新 1.*重复 4.*失败 1.*退避 1.*503/);
  await s.actNote("n1", "review", "approved");
  assert.equal(posts(p)[2].data.confirm_public, undefined);
  const cancel = s.actNote("n1", "publish");
  p.resolveConfirm(false);
  await cancel;
  assert.equal(posts(p).length, 3);
  const share = s.actNote("n1", "publish");
  p.resolveConfirm(true);
  await share;
  assert.equal(posts(p)[3].data.confirm_public, true);
  assert.equal(posts(p)[3].data.persona_id, "a");
});

test("记忆配置保存带版本，回读冲突保留草稿且不报告成功", async () => {
  const p = panel(({ method }) => ({ ok: true, data: {
    config: { enable: method === "GET", recall_top_k: 3 }, config_revision: method === "GET" ? 7 : 8,
    groups: [{ id: "test", items: [{ key: "enable", type: "bool" }] }],
  } }));
  const { state: s } = p.setup("ConfigConsoleView");
  await s.switchPlugin("memory");
  const st = s.states.memory;
  st.unlocked = true;
  st.draft.enable = false;
  await s.saveCurrentPlugin();
  assert.equal(posts(p)[0].data.expected_revision, 7);
  assert.equal(st.configRevision, 8);
  assert.equal(st.baseline.enable, true);
  assert.equal(st.draft.enable, false);
  assert.equal(st.unlocked, true);
  assert.match(st.notice, /enable/);
  assert.equal(p.dynamics.toasts.value.at(-1).kind, "error");
  st.draft.recall_top_k = 6;
  await s.saveCurrentPlugin();
  assert.equal(posts(p)[1].data.expected_revision, 8);
  assert.deepEqual(posts(p)[1].data.expected_field_revisions, { recall_top_k: 7 });
});

test("全局百科保存、导入与重置都附带已读取的游戏列表，拒绝过期覆盖时保留输入", async () => {
  for (const action of ["save", "import", "reset"]) {
    const original = '[{"name":"Alpha"}]', next = '[{"name":"Beta"}]';
    const p = panel(({ method }) => method === "GET" ? {
      config: { custom_wikis_json: original }, groups: [{ id: "games", items: [{ key: "custom_wikis_json", type: "string" }] }],
    } : { ok: false, error: "游戏列表已变更" });
    const { state: s } = p.setup("ConfigConsoleView");
    await s.switchPlugin("game_wiki");
    const st = s.states.game_wiki;
    st.unlocked = true;
    st.draft.custom_wikis_json = next;
    s.importJsonText.value = JSON.stringify({ config: { custom_wikis_json: next } });
    const task = action === "save" ? s.saveCurrentPlugin() : action === "reset" ? s.resetGroup() : s.submitImportJson();
    await flush();
    if (p.confirmState.open) p.resolveConfirm(true);
    await task;
    assert.equal(posts(p)[0].data.expected_custom_wikis_json, original);
    assert.equal(st.draft.custom_wikis_json, next);
    assert.match(p.dynamics.toasts.value.at(-1).message, /游戏列表已变更/);
  }
});

test("全本地文本退出恢复主模型，显式修改的草稿优先", () => {
  const p = panel();
  const { draftTemplates } = p.load("views/core/useModelCenter");
  const info = p.load("api/mockModelCenter").mockModelCenter("model-center", {});
  info.form = info.templates.find((item: any) => item.id === "local").form;
  for (const id of ["quality", "economy"]) {
    const preset = (draft: any) => draftTemplates(info, draft).find((item: any) => item.id === id).form;
    assert.equal(preset(info.form).main, "demo-chat");
    assert.equal(preset({ ...info.form, main: "explicit" }).main, "explicit");
  }
});
