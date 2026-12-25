import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { Script } from "node:vm";
import ts from "typescript";
import * as vue from "vue";
import { compileScript, parse } from "vue/compiler-sfc";

// Run the real <script setup> handlers with a local API double, without mounting a browser.
function compileTab(name: string) {
  const file = "World" + name + "Tab.vue";
  const src = readFileSync(new URL("../src/views/world/" + file, import.meta.url), "utf8");
  const { descriptor, errors } = parse(src, { filename: file });
  assert.deepEqual(errors, []);
  const { content } = compileScript(descriptor, { id: name });
  const { outputText } = ts.transpileModule(content, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const script = new Script(outputText, { filename: file });
  return (post: (body: any) => unknown) => {
    const toasts: { message: string; kind: string }[] = [];
    const calls: any[] = [];
    const mocks: Record<string, unknown> = {
      vue: { ...vue, onMounted() {}, watch() {} },
      "@/api/client": {
        apiGet: async () => ({ data: { projects: [], items: [] } }),
        apiPost: async (_path: string, body: any) => {
          calls.push(body);
          return { data: await post(body) };
        },
        unwrapWorld: (response: any) => response.data,
        resolveClampedPageOffset: () => ({ nextOffset: 0 }),
      },
      "@/composables/useDynamics": {
        pushToast: (message: string, kind: string) => toasts.push({ message, kind }),
      },
      "@/composables/useSafety": { logAudit() {}, computeConfigDiff: () => [] },
      "@/composables/useConfirm": { confirmAction: async () => true },
    };
    const exports: Record<string, any> = {};
    script.runInNewContext({ exports, require: (key: string) => mocks[key] ?? {} });
    const tab = exports.default.setup({ apiPrefix: "/world", personaId: "p" }, { emit() {}, expose() {} });
    return { tab, calls, toasts };
  };
}

const fullText = "  " + "纸".repeat(996) + "🌂\n";
for (const page of ["Works", "Life"]) {
  const setup = compileTab(page);
  function editor(post: (body: any) => unknown) {
    const context = setup(post);
    const { tab } = context;
    const project = { project_id: "one", title: "纸船", parts: [{ text: "原稿" }], revision: 1 };
    (tab.activeWork ?? tab.activeProject).value = project;
    if (tab.chapterEditorOpen) tab.chapterEditorOpen.value = true;
    tab.chapterDraft.section = 1;
    return { ...context, submit: tab.submitChapter ?? tab.actProject, draft: tab.chapterDraft };
  }

  for (const action of ["write", "revise"]) {
    test("P03 " + page + " " + action + " 拒绝超长及空白输入，保留原文", async () => {
      const { calls, submit, draft, toasts } = editor(() => ({}));
      for (const value of ["章".repeat(1500), fullText + "字", "\t\n　", ""]) {
        draft.text = value;
        await submit(action);
        assert.equal(calls.length, 0);
        assert.equal(toasts.at(-1)?.kind, "error");
        assert.match(toasts.at(-1)!.message, value.trim() ? /1000/ : /不能为空/);
        assert.equal(draft.text, value);
      }
    });

    test("P03 " + page + " " + action + " 以 Unicode 码点计数并核对保存位置", async () => {
      const { submit, draft, calls, toasts } = editor(({ text }) => ({
        project_id: "one",
        parts: action === "write" ? [{ text: "原稿" }, { text }] : [{ text }, { text: "第二节" }],
      }));
      draft.text = fullText;
      await submit(action);
      assert.equal(calls.length, 1);
      assert.equal(calls[0].text, fullText);
      assert.equal(toasts.at(-1)?.kind, "success");
      assert.equal(draft.text, "");
    });

    test("P03 " + page + " " + action + " 保存失败或回执截断时不清草稿", async () => {
      for (const post of [
        () => ({ project_id: "one", parts: [{ text: fullText.slice(0, 900) }] }),
        () => ({ project_id: "other", parts: [{ text: fullText }] }),
        () => { throw new Error("保存失败"); },
      ]) {
        const { tab, submit, draft, toasts } = editor(post);
        draft.text = fullText;
        await submit(action);
        assert.equal(draft.text, fullText);
        assert.equal(tab.chapterEditorOpen?.value ?? true, true);
        assert.equal(toasts.at(-1)?.kind, "error");
        assert.ok(!toasts.some(t => t.kind === "success"));
      }
    });
  }

  test("P03 " + page + " 已发起的保存不能清除后续输入", async () => {
    const { submit, draft } = editor(({ text }) => ({ project_id: "one", parts: [{ text }] }));
    draft.text = "正在保存的内容";
    const pending = submit("write");
    draft.text = "继续输入的内容";
    await pending;
    assert.equal(draft.text, "继续输入的内容");
  });

  test("P03 " + page + " 变更项目状态时既不提交也不清空草稿", async () => {
    const { submit, draft, calls } = editor(() => ({ project_id: "one", parts: [{ text: "原稿" }] }));
    draft.text = "不准备提交的草稿";
    await submit(page === "Life" ? "pause" : "finish");
    assert.equal(calls.length, 1);
    assert.ok(!("text" in calls[0]));
    assert.equal(draft.text, "不准备提交的草稿");
  });
}

test("P07 跨日时仍按原日期和 ID 编辑，活动属性由服务端保留", async () => {
  const setup = compileTab("Schedule");
  const { tab, calls } = setup(() => ({}));
  const slot = {
    date: "2026-12-02", id: "plan_20261202_08", start_label: "15:45", end_label: "17:15",
    activity: "去蓝杯咖啡坐一会儿", fact_kind: "plan", location: "蓝杯咖啡", place_id: "cafe",
    is_outing: true, activity_code: "walking", mood: "轻快",
  };
  tab.openSlotDrawer(slot);
  tab.selectedDate.value = "2026-12-03";
  tab.slotForm.start = "15:35";
  await tab.saveSlot();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].date, slot.date);
  assert.deepEqual({ ...calls[0].item }, {
    id: slot.id, date: slot.date, start_label: "15:35", end_label: slot.end_label,
    activity: slot.activity, fact_kind: slot.fact_kind,
  });
  tab.openSlotDrawer();
  tab.slotForm.activity = "整理书架";
  await tab.saveSlot();
  assert.equal(calls[1].item.date, "2026-12-03");
  assert.equal(calls[1].item.id, undefined);
});
