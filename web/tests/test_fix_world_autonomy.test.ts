import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";
import * as vue from "vue";
import { useLatestRequest } from "../src/composables/useLatestRequest.ts";
import { compileScript, parse } from "vue/compiler-sfc";

function setup(file: string, modules: Record<string, unknown> = {}) {
  const source = readFileSync(new URL("../src/views/" + file, import.meta.url), "utf8");
  const descriptor = parse(source, { filename: file }).descriptor;
  const { outputText } = ts.transpileModule(compileScript(descriptor, { id: "world" }).content, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  });
  const exports: any = {};
  const imports: Record<string, unknown> = {
    vue: { ...vue, onMounted() {}, onUnmounted() {} },
    "@/composables/useLatestRequest": { useLatestRequest },
    ...modules,
  };
  new Function("require", "exports", outputText)((id: string) => imports[id] ?? {}, exports);
  return vue.effectScope().run(() => exports.default.setup({ apiPrefix: "/demo", personaId: "a" }, { expose() {} }));
}

test("no activity, unanswered windows and explicit refusal have distinct labels and rates", () => {
  const tab = setup("AutonomyView.vue");
  assert.equal(tab.responseRate(0, 0), "暂无有效样本");
  assert.equal(tab.responseRate(0, 1), "0%");
  assert.equal(tab.responseRate(2, 5), "40%");
  assert.equal(tab.responseRate(1, undefined), "—");
  assert.equal(tab.feedbackLabel({ outcome: "ignored", signal: "no_activity" }), "群内无活动");
  assert.equal(tab.feedbackLabel({ outcome: "ignored", signal: "no_direct_response" }), "有活动，未接话");
  assert.equal(tab.feedbackLabel({ outcome: "negative", signal: "quoted_id" }), "明确拒绝");
});

test("live confirmation and reported postscripts refer to the selected persona's rooms", async () => {
  const requests: any[] = [], confirms: any[] = [], messages: string[] = [];
  const room = "demo:GroupMessage:101";
  const overview = { mode: "live", personas: [
    { persona_id: "a", rooms: [room] }, { persona_id: "b", rooms: ["demo:GroupMessage:102"] },
  ] };
  const tab = setup("AutonomyView.vue", {
    "@/composables/useConfirm": { confirmAction: async (q: any) => { confirms.push(q); return true; } },
    "@/composables/useDynamics": { pushToast: (text: string) => messages.push(text) },
    "./autonomy/format": { shortRoom: (umo: string) => umo, selectWindow: () => [] },
    "@/api/client": {
      async apiPost(path: string, body: unknown) {
        requests.push({ path, body });
        return { result: { postscripts: [{ umo: room, reason: "postscript" }] }, latest_cycle: { reason: "busy" } };
      },
      async apiGet(path: string) { return path.endsWith("overview") ? overview : { items: [] }; },
      unwrapWorld: (v: unknown) => v,
    },
  });
  tab.overview.value = overview;
  await tab.runNow();
  assert.equal(confirms.length, 1);
  assert.match(confirms[0].message, /101/);
  assert.doesNotMatch(confirms[0].message, /102/);
  assert.deepEqual(requests, [{ path: "/demo/autonomy/run_now", body: { persona_id: "a", mode: "live", rooms: [room] } }]);
  assert.match(messages[0], /101.*补充.*本轮结果/);
});

test("the reading panel shows chapter, fragment, subtitle and frame scope conservatively", () => {
  const { readingScope } = setup("world/WorldHorizonsTab.vue");
  assert.match(readingScope({ watch_mode: "book_chapter", chapter_number: 1, chapter_total: 5 }), /第 1 章，共 5 章/);
  assert.equal(readingScope({ watch_mode: "book_excerpt" }), "正文节选");
  assert.equal(readingScope({ watch_mode: "subtitle_only" }), "仅字幕");
  assert.equal(readingScope({ watch_mode: "keyframes_only" }), "关键帧索引");
  assert.equal(readingScope({ watch_mode: "full_video" }), "完整视频");
  assert.equal(readingScope({}), "仅标题或简介");
});
