import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";
import * as vue from "vue";
import { compileScript, parse } from "vue/compiler-sfc";

// Run the components' real setup functions without mounting a DOM or contacting a host.
function setup(name: string, umo = "", get = async (_path: string, _params: any) => ({ items: [] } as any)) {
  const filename = name + ".vue";
  const source = readFileSync(new URL("../src/views/memory/" + filename, import.meta.url), "utf8");
  const { descriptor, errors } = parse(source, { filename });
  assert.deepEqual(errors, []);
  const compiled = compileScript(descriptor, { id: name });
  const { outputText } = ts.transpileModule(compiled.content, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const posts: Array<{ path: string; body: any }> = [];
  const messages: string[] = [];
  const modules: Record<string, unknown> = {
    vue: { ...vue, onMounted() {} },
    "@/api/client": {
      apiGet: get,
      apiPost: async (path: string, body: any) => { posts.push({ path, body }); },
      resolveClampedPageOffset: () => ({ nextOffset: 0 }),
    },
    "@/composables/useSafety": { logAudit() {} },
    "@/composables/useDynamics": { pushToast: (s: string) => messages.push(s) },
    "@/composables/useConfirm": {},
  };
  const exports: any = {};
  const localRequire = (id: string) => {
    if (id.endsWith(".vue")) return { default: {} };
    assert.ok(id in modules, "Unhandled dependency " + id);
    return modules[id];
  };
  new Function("exports", "require", outputText)(exports, localRequire);
  const props = vue.reactive({ apiPrefix: "/mem", umo, availableUmos: ["A", "B"] });
  const editor = exports.default.setup(props, { emit() {}, expose() {} });
  return { editor, posts, messages, props };
}

const edge = {
  source: "a", target: "b", score: 30, hits: 5, reasons: "汇总", umo: "B",
};
const row = {
  umo: "B", member_a: "a", member_b: "b", score: 20, hits: 3, reasons: "单群",
  friendly_score: 0, hostile_score: 1, reply_hits: 2, directed_hits: 2, at_hits: 0, active_days: 2,
};

test("M05 全部会话中的合计边只读，旧接口给出任意会话也不能保存", async () => {
  const { editor, posts, messages } = setup("MemoryRelationsPanel");
  editor.relations.value = [row];
  for (const item of [edge, { ...edge, umo: "", aggregated: true, read_only: true }]) {
    await editor.openEditEdgeDrawer(item);
    assert.equal(editor.drawerOpen.value, false);
    await editor.saveRelation();
    assert.equal(posts.length, 0);
    assert.match(messages.at(-1)!, /只读/);
  }
});

test("M05 单群编辑重载精确关系，只传递修改字段，支持清空备注", async () => {
  const { editor, posts } = setup("MemoryRelationsPanel", "B", async (path, params) => {
    assert.equal(path, "/mem/relations");
    if (params.member_a) assert.deepEqual(params, { umo: "B", member_a: "a", member_b: "b", limit: 1 });
    return { items: [row], partial_update: true };
  });
  for (const reasons of ["新备注", ""]) {
    await editor.openEditEdgeDrawer(edge);
    assert.equal(editor.drawerOpen.value, true);
    assert.equal(editor.form.score, 20);
    assert.equal(editor.form.hits, 3);
    editor.form.reasons = reasons;
    await editor.saveRelation();
    assert.deepEqual(posts.at(-1), {
      path: "/mem/relations/upsert", body: { umo: "B", member_a: "a", member_b: "b", reasons, update_only: true },
    });
  }
});

test("M05 切群期间的过期加载、成员不符及跨群返回都不能打开编辑", async () => {
  const { editor, props, posts } = setup("MemoryRelationsPanel", "B", async () => ({ items: [row] }));
  const request = editor.openEditEdgeDrawer(edge);
  props.umo = "A";
  await request;
  await vue.nextTick();
  assert.equal(editor.drawerOpen.value, false);
  await editor.openEditEdgeDrawer({ ...edge, umo: "A" });
  assert.equal(editor.drawerOpen.value, false);
  props.umo = "B";
  await vue.nextTick();
  await editor.openEditEdgeDrawer({ ...edge, target: "c" });
  await editor.saveRelation();
  assert.equal(posts.length, 0);
});

test("M05 旧接口不支持局部更新时只回传该群完整记录", async () => {
  const { editor, posts } = setup("MemoryRelationsPanel", "B", async () => ({ items: [row] }));
  await editor.openEditEdgeDrawer(edge);
  editor.form.reasons = "新备注";
  await editor.saveRelation();
  assert.deepEqual(posts[0].body, { ...row, update_only: true, reasons: "新备注" });
});

test("P02 目标文风冲突不提交，切到空闲文风时携带原始行和版本", async () => {
  const { editor, posts, messages } = setup("MemoryChronicleTab");
  const source = {
    id: 4, member_id: "a", member_name: "甲", tier: "小记", style: "official",
    umo: "A", content: "正史原文", privacy_revision: 0, updated_at: 18,
  };
  const target = { ...source, id: 5, style: "gossip", content: "八卦原文" };
  editor.biographies.value = [source, target, { ...target, id: 6, style: "classical", umo: "B" }];
  editor.openBioEditor(source);
  editor.bioEditForm.content = "修订稿";
  editor.bioEditForm.style = "gossip";
  assert.equal(editor.bioStyleConflict.value, true);
  await editor.saveBioEdit();
  assert.equal(posts.length, 0);
  assert.match(messages.at(-1)!, /文风/);
  assert.equal(editor.bioEditorOpen.value, true);
  assert.equal(target.content, "八卦原文");
  editor.bioEditForm.style = "classical";
  await editor.saveBioEdit();
  assert.deepEqual(posts[0], {
    path: "/mem/chronicle/biographies/update",
    body: {
      biography_id: 4, original_style: "official", updated_at: 18, privacy_revision: 0, umo: "A",
      member_id: "a", member_name: "甲", tier: "小记", style: "classical", content: "修订稿",
    },
  });
});

test("P09 事件编辑保存显式 false 和 true，重开表单保持一致", async () => {
  let current = {
    id: 8, umo: "A", corroborated: true, title: "活动", detail: "详情", kind: "activity",
    positive: true, importance: 1, risk: false, status: "admitted",
  };
  const { editor, posts } = setup("MemoryChronicleTab", "A", async () => ({ items: [current] }));
  for (const value of [false, true]) {
    editor.openEditEvent(current);
    editor.eventForm.corroborated = value;
    await editor.saveEvent();
    const { path, body } = posts.at(-1)!;
    assert.equal(path, "/mem/chronicle/events/update");
    assert.equal(body.event_id, current.id);
    assert.equal(body.corroborated, value);
    current = { ...current, ...body };
    await editor.loadEvents();
    editor.openEditEvent(editor.events.value[0]);
    assert.equal(editor.eventForm.corroborated, value);
  }
});
