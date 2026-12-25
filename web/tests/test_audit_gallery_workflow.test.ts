import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";
import ts from "typescript";
import { compileScript, parse } from "vue/compiler-sfc";
import { reactive, ref } from "vue";
import { resolveClampedPageOffset } from "../src/api/urls.ts";
import * as scopes from "../src/views/visual/galleryScope.ts";
import * as split from "../src/views/visual/splitCommit.ts";

// Run the real setup handlers in Node with a local transport, without a DOM or a live host.
function tab(name: "VisualGalleryTab" | "VisualSplitterTab", post: (path: string, body: any) => unknown) {
  const source = readFileSync(new URL("../src/views/visual/" + name + ".vue", import.meta.url), "utf8");
  const { descriptor } = parse(source, { filename: name + ".vue" });
  const script = compileScript(descriptor, { id: name });
  const js = ts.transpileModule(script.content, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const events: string[] = [];
  const messages: [string, string][] = [];
  const modules: Record<string, unknown> = {
    vue: { ref, reactive, defineComponent: (component: unknown) => component, onMounted() {}, onUnmounted() {} },
    "@/api/client": {
      resolveClampedPageOffset,
      apiGet: async () => ({ items: [], total: 0 }),
      apiPost: async (path: string, body: unknown) => post(path, JSON.parse(JSON.stringify(body))),
    },
    "@/composables/useDynamics": { pushToast: (msg: string, kind: string) => messages.push([msg, kind]) },
    "@/composables/useSafety": { logAudit() {} },
    "@/composables/useConfirm": {},
    "./galleryScope": scopes,
    "./splitCommit": split,
  };
  const exports: Record<string, any> = {};
  runInNewContext(js.outputText, {
    exports,
    require(id: string) {
      if (id.endsWith(".vue")) return {};
      assert.ok(id in modules, "missing test double for " + id);
      return modules[id];
    },
  });
  const handlers = exports.default.setup(
    { apiPrefix: "/visual", categories: ["happy", "sad"] },
    { emit: (event: string) => events.push(event), expose() {} },
  );
  return { handlers, messages, events };
}

function pieces(count: number): split.SplitPiece[] {
  return Array.from({ length: count }, (_, index) => ({
    index, box: [], width: 24, height: 24, selected: true, preview_base64: "piece" + index,
  }));
}

test("P04: 81 selected pieces use two batches and only failures without a valid receipt are retried", async () => {
  const calls: string[][] = [];
  const { handlers, events, messages } = tab("VisualSplitterTab", (path, body) => {
    assert.equal(path, "/visual/stickers/split/commit");
    assert.equal(body.category, "happy");
    assert.deepEqual(body.tags, ["猫", "笑"]);
    const names = body.items.map((item: any) => item.preview_base64);
    calls.push(names);
    const receipts = names.map((id: string, index: number) => ({
      index, ok: true, created: calls.length !== 3, sticker_id: "stk_" + id,
    }));
    if (calls.length === 1) receipts[3] = { index: 3, ok: false, error: "图片损坏" };
    if (calls.length === 2) receipts.splice(2, 1);
    return { saved_count: names.length, receipts: receipts.reverse() };
  });
  handlers.pieces.value = pieces(81);
  handlers.form.category = "happy";
  handlers.form.tags = "猫，笑";
  await Promise.all([handlers.commitSelected(), handlers.commitSelected()]);
  const all: split.SplitPiece[] = handlers.pieces.value;
  assert.deepEqual(calls.map((c) => c.length), [64, 17]);
  assert.deepEqual(all.filter((p) => p.selected).map((p) => p.index), [3, 66]);
  assert.equal(all[3].saveError, "图片损坏");
  assert.ok(all[66].saveError);
  assert.equal(all[80].sticker_id, "stk_piece80");
  assert.equal(all.filter((p) => p.committed).length, 79);
  assert.equal(messages.at(-1)?.[1], "error");
  assert.deepEqual(events, ["saved"]);
  handlers.selectAllPieces(true);
  await handlers.commitSelected();
  assert.deepEqual(calls[2], ["piece3", "piece66"]);
  assert.ok(all.every((p) => p.committed && !p.selected && !p.saveError));
  assert.match(messages.at(-1)![0], /已存在 2/);
  await handlers.commitSelected();
  assert.equal(calls.length, 3);
});

test("P04: stale count-only responses, duplicate indexes and lost batches cannot mark a piece saved", async () => {
  const all = pieces(144);
  let round = 0;
  const result = await split.commitSplitPieces(all, async () => {
    if (++round === 1) throw new Error("无回执");
    if (round === 2) return { saved_count: 64, items: [] };
    return { receipts: [
      { index: 0, ok: true, sticker_id: "a" },
      { index: 0, ok: false },
      { index: 1, ok: true, sticker_id: " " },
      { index: 99, ok: true, sticker_id: "b" },
      { index: -1, ok: true, sticker_id: "c" },
    ] };
  });
  assert.deepEqual(result, { saved: 0, duplicates: 0, failed: 144 });
  assert.equal(round, 3);
  assert.ok(all.every((p) => p.selected && !p.committed && p.saveError));
});

test("P05: only concrete group targets are suggested and sender identifiers are omitted", () => {
  assert.deepEqual(scopes.galleryGroupOptions([
    { group_id: "101", umo: "bot:GroupMessage:565_101" },
    { group_id: "101", scope_key: "bot:GroupMessage:101" },
    { group_id: "101", umo: "second:group:101" },
    { group_id: "101", umo: "bot:GroupMessage:202" },
    { group_id: "404", is_private: true },
    { group_id: "404", scope_key: "bot:FriendMessage:404" },
    { group_id: "*", umo: "bot:GroupMessage:*" },
    { group_id: "303", scope_key: "group:303" },
  ]), ["bot:GroupMessage:101", "second:GroupMessage:101", "group:303"]);
  for (const origin_scope of ["", "  ", "global", ":GroupMessage:1", "group:", "bot:FriendMessage:1", "*", "x".repeat(129)]) {
    assert.throws(() => scopes.galleryScope({ scope_mode: "group", origin_scope }), /目标群/);
  }
  assert.deepEqual(scopes.galleryScope({ scope_mode: "public", origin_scope: "101" }), { scope_mode: "public" });
});

test("P05: batch upload and edit block missing targets and pass the chosen group to the panel", async () => {
  const calls: any[] = [];
  const { handlers, messages } = tab("VisualGalleryTab", (path, body) => {
    calls.push({ path, body });
    return { created_count: 1, items: [{ index: 0, ok: true }] };
  });
  handlers.uploadQueue.value = [{ localId: "q1", description: "笑", image_base64: "image" }];
  handlers.uploadForm.scope_mode = "group";
  await handlers.submitBatchUpload();
  assert.equal(handlers.uploadQueue.value.length, 1);
  assert.equal(calls.length, 0);
  assert.match(messages.at(-1)![0], /目标群/);
  handlers.uploadForm.origin_scope = "  bot:GroupMessage:101  ";
  await handlers.submitBatchUpload();
  assert.equal(calls[0].path, "/visual/stickers/batch_upload");
  assert.equal(calls[0].body.origin_scope, "bot:GroupMessage:101");
  handlers.openEditDrawer({ sticker_id: "s1", scope_mode: "group", origin_scope: "101" });
  assert.equal(handlers.editForm.origin_scope, "101");
  handlers.openEditDrawer({ sticker_id: "s2", scope_mode: "public" });
  assert.equal(handlers.editForm.origin_scope, "");
  handlers.editForm.scope_mode = "group";
  await handlers.saveEditDrawer();
  assert.equal(calls.length, 1);
  assert.equal(handlers.editDrawerOpen.value, true);
  handlers.editForm.origin_scope = "group:202";
  await handlers.saveEditDrawer();
  assert.equal(calls[1].path, "/visual/stickers/update");
  assert.equal(calls[1].body.origin_scope, "group:202");
  assert.equal(calls[1].body.sticker_id, "s2");
});

test("P05: a partial batch keeps its target and only resubmits rejected uploads", async () => {
  const calls: any[] = [];
  const { handlers, messages } = tab("VisualGalleryTab", (_, body) => {
    calls.push(body);
    return {
      created_count: 1,
      items: calls.length === 1
        ? [{ index: 1, ok: false, error: "目标群与原图冲突" }, { index: 0, ok: true }]
        : [{ index: 0, ok: true }],
    };
  });
  handlers.uploadQueue.value = ["one", "two"].map((id) => ({ localId: id, description: id, image_base64: id }));
  handlers.uploadModalOpen.value = true;
  handlers.uploadForm.scope_mode = "group";
  handlers.uploadForm.origin_scope = "101";
  await handlers.submitBatchUpload();
  assert.equal(handlers.uploadModalOpen.value, true);
  assert.equal(handlers.uploadForm.origin_scope, "101");
  assert.equal(handlers.uploadQueue.value.length, 1);
  assert.match(handlers.uploadQueue.value[0].uploadError, /目标群/);
  assert.equal(messages.at(-1)?.[1], "error");
  handlers.uploadForm.origin_scope = "202";
  await handlers.submitBatchUpload();
  assert.equal(calls[1].origin_scope, "202");
  assert.deepEqual(calls[1].items, [{ description: "two", image_base64: "two" }]);
  assert.equal(handlers.uploadQueue.value.length, 0);
  assert.equal(handlers.uploadForm.origin_scope, "");
  assert.equal(handlers.uploadModalOpen.value, false);
});

test("P06: actual gallery search forwards filters and offset and recovers after the final page shrinks", async () => {
  const calls: any[] = [];
  let total = 30;
  const { handlers } = tab("VisualGalleryTab", (path, body) => {
    assert.equal(path, "/visual/stickers/search");
    calls.push(body);
    const items = Array.from({ length: total }, (_, i) => ({ sticker_id: "s" + i })).slice(body.offset, body.offset + body.limit);
    return { total, count: items.length, items };
  });
  handlers.searchQuery.value = "  好耶  ";
  handlers.activeCategory.value = "happy";
  handlers.favoriteOnly.value = true;
  await handlers.loadStickers(true);
  assert.deepEqual(calls[0], { query: "好耶", category: "happy", favorite: true, offset: 0, limit: 24 });
  assert.equal(handlers.totalStickers.value, 30);
  assert.equal(handlers.stickers.value.length, 24);
  handlers.searchQuery.value = "编辑中";
  await handlers.loadStickers(false, 24);
  assert.equal(handlers.pageOffset.value, 24);
  assert.deepEqual(calls[1], { ...calls[0], offset: 24 });
  assert.equal(handlers.stickers.value.length, 6);
  assert.equal(handlers.stickers.value[5].sticker_id, "s29");
  total = 24;
  await handlers.loadStickers();
  assert.deepEqual(calls.map((c) => c.offset), [0, 24, 24, 0]);
  assert.equal(handlers.pageOffset.value, 0);
  assert.equal(handlers.totalStickers.value, 24);
  assert.equal(handlers.stickers.value.length, 24);
});

test("P06: a failed page request keeps the shown range and permits another attempt", async () => {
  let fail = true;
  const { handlers, messages } = tab("VisualGalleryTab", (_, body) => {
    if (body.offset && fail) throw new Error("temporary error");
    return { total: 25, items: [{ sticker_id: "s" + body.offset }] };
  });
  handlers.searchQuery.value = "signal";
  await handlers.loadStickers(true);
  await handlers.loadStickers(false, 24);
  assert.equal(handlers.pageOffset.value, 0);
  assert.equal(handlers.stickers.value[0].sticker_id, "s0");
  assert.equal(messages.at(-1)?.[1], "error");
  fail = false;
  await handlers.loadStickers(false, 24);
  assert.equal(handlers.pageOffset.value, 24);
  assert.equal(handlers.stickers.value[0].sticker_id, "s24");
});

test("P06: a slow previous search cannot overwrite a new category result", async () => {
  let resolveOld!: (value: unknown) => void;
  const oldPage = new Promise((resolve) => { resolveOld = resolve; });
  const { handlers } = tab("VisualGalleryTab", (_, body) => body.category === "happy"
    ? { total: 1, items: [{ sticker_id: "match" }] } : oldPage);
  handlers.searchQuery.value = "signal";
  const first = handlers.loadStickers(true);
  handlers.activeCategory.value = "happy";
  await handlers.loadStickers(true);
  resolveOld({ total: 51, items: [{ sticker_id: "stale" }] });
  await first;
  assert.equal(handlers.totalStickers.value, 1);
  assert.equal(handlers.stickers.value[0].sticker_id, "match");
  assert.equal(handlers.loading.value, false);
});
