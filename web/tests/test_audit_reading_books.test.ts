import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";
import * as vue from "vue";
import { useLatestRequest } from "../src/composables/useLatestRequest.ts";
import { compileScript, parse } from "vue/compiler-sfc";

// Exercise the real <script setup> with the panel client replaced by a local stub.
const filename = "WorldHorizonsTab.vue";
const source = readFileSync(new URL("../src/views/world/" + filename, import.meta.url), "utf8");
const script = compileScript(parse(source, { filename }).descriptor, { id: "test-reader" });
const { outputText } = ts.transpileModule(script.content, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
});

function setup(cursor: number, indexes = [0, 1]) {
  const requested: number[] = [];
  const saved: any[] = [];
  const client = {
    async apiGet(path: string, query: any) {
      if (path.endsWith("/chapters")) {
        return { chapter_index: cursor, chapters_meta: indexes.map(index => ({ index, label: String(index) })) };
      }
      if (path.endsWith("/chapter")) {
        requested.push(query.index);
        return { text: "正文" + query.index };
      }
      return { items: [] };
    },
    async apiPost(path: string, body: any) {
      saved.push(body);
      return {};
    },
    unwrapWorld: (data: any) => data,
    resolveClampedPageOffset: () => ({ nextOffset: 0 }),
  };
  const modules: Record<string, unknown> = {
    vue: { ...vue, onMounted() {} },
    "@/api/client": client,
    "@/composables/useLatestRequest": { useLatestRequest },
    "@/composables/useDynamics": { pushToast() {} },
  };
  const exports: any = {};
  new Function("require", "exports", outputText)((id: string) => modules[id] ?? {}, exports);
  const tab = vue.effectScope().run(() => exports.default.setup({ apiPrefix: "/world", personaId: "reader" }, { expose() {} }));
  return { tab, requested, saved };
}

test("P08: a finished book opens on its last real chapter, rewinding sends zero", async () => {
  const { tab, requested, saved } = setup(2);
  const book = { book_id: "a", chapter_index: 2, total_chapters: 2, status: "finished" };
  assert.equal(tab.bookProgressPct(book), 100);
  assert.match(tab.bookProgressLabel(book), /已读完/);
  await tab.openBookReader(book);
  assert.deepEqual(requested, [1]);
  assert.equal(tab.readerText.value, "正文1");
  await tab.loadChapter(0);
  await tab.bookAction("a", "update_progress", tab.readerChapterIdx.value);
  assert.equal(saved[0].chapter_index, 0);
  assert.equal(saved[0].persona_id, "reader");
  for (const cursor of [0, 1]) {
    const rewound = { ...book, chapter_index: cursor };
    assert.equal(tab.bookProgressPct(rewound), 50 * cursor);
    assert.doesNotMatch(tab.bookProgressLabel(rewound), /已读完/);
  }
});

test("P08: normal and boundary cursors only request entries present in the catalogue", async () => {
  for (const [cursor, indexes, expected] of [
    [0, [0, 1], [0]], [1, [0, 1], [1]], [1, [0], [0]],
    [-2, [0, 1], [0]], [7, [0, 2], [2]], [0, [], []],
  ] as const) {
    const { tab, requested } = setup(cursor, [...indexes]);
    await tab.openBookReader({ book_id: "b" });
    assert.deepEqual(requested, expected);
    if (!indexes.length) assert.ok(tab.readerText.value);
  }
});
