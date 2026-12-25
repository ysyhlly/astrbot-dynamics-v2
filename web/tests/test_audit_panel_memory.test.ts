import test from "node:test";
import assert from "node:assert/strict";
import { deferred, flush, panel } from "./test_audit_panel_harness.ts";

const apiPrefix = "/api/dynamics/memory";
const a = "one:GroupMessage:42", b = "two:GroupMessage:42";
const row = (umo: string, id = 1) => ({ umo, id, text: "ev-" + umo, content: "memory-" + umo, status: "active" });
const payload = (umo: string, id = 1) => ({ items: [row(umo, id)], total: id });
const viewProps = (umo: string) => ({ apiPrefix, umo, availableUmos: [a, b] });

for (const [first, last] of [[a, b], [b, a]]) {
  test("F14 迟到的另一实例同号群不能覆盖记忆、证据与详情 " + last, async () => {
    const oldMemory = deferred(), oldEvidence = deferred();
    const p = panel(({ path, data }) => data.umo === last ? payload(last, 2)
      : path.endsWith("/memories") ? oldMemory.promise : oldEvidence.promise);
    const { props, state: s, mount } = p.setup("memory/MemoryRecordsTab", viewProps(first));
    await mount();
    props.umo = last;
    await flush();
    assert.equal(s.memories.value[0].umo, last);
    assert.equal(s.evidence.value[0].umo, last);
    s.openEditMemory(s.memories.value[0]);
    s.openEditEvidence(s.evidence.value[0]);
    oldMemory.resolve(payload(first));
    oldEvidence.resolve(payload(first));
    await flush();
    assert.equal(s.memoriesTotal.value, 2);
    assert.equal(s.evidenceTotal.value, 2);
    assert.equal(s.memories.value[0].umo, last);
    assert.equal(s.evidence.value[0].umo, last);
    assert.equal(s.memoryForm.umo, last);
    assert.equal(s.editingEvidence.value.umo, last);
    s.openEditMemory(row(first));
    s.openEditEvidence(row(first));
    assert.equal(s.memoryForm.umo, last);
    assert.equal(s.editingEvidence.value.umo, last);
    assert.equal(s.editingMemoryId.value, 2);
    assert.equal(s.editingEvidence.value.id, 2);
  });
}

test("F14 切群立即清空旧行、编辑器、召回详情和删除确认，迟到错误不结束新列表加载", async () => {
  const nextMemory = deferred(), nextEvidence = deferred(), recall = deferred(), stale = deferred();
  let delay = false;
  const p = panel(({ path, data }) => {
    if (path.endsWith("/recall")) return recall.promise;
    if (data.umo === a) return delay ? stale.promise : payload(a);
    return path.endsWith("/memories") ? nextMemory.promise : nextEvidence.promise;
  });
  const { props, state: s, mount } = p.setup("memory/MemoryRecordsTab", viewProps(a));
  await mount();
  await flush();
  const m = s.memories.value[0], ev = s.evidence.value[0];
  s.openEditMemory(m);
  s.openEditEvidence(ev);
  s.recallQuery.value = "old";
  s.recallHits.value = [{ content: "old" }];
  s.expandedHits[0] = true;
  const reading = s.runRecall();
  const removal = s.deleteMemory(m);
  await flush();
  assert.equal(p.confirmState.open, true);
  delay = true;
  const oldPage = s.loadMemories();
  props.umo = b;
  await flush();
  assert.equal(s.memoryModalOpen.value, false);
  assert.equal(s.evidenceModalOpen.value, false);
  assert.equal(s.editingMemoryId.value, null);
  assert.equal(s.editingEvidence.value, null);
  assert.equal(s.memoryForm.content, "");
  assert.equal(s.evidenceEditText.value, "");
  assert.equal(p.confirmState.open, false);
  assert.equal(p.confirmState.message, "");
  assert.equal(p.confirmState.target, "");
  assert.deepEqual(s.memories.value, []);
  assert.deepEqual(s.evidence.value, []);
  assert.deepEqual(s.recallHits.value, []);
  assert.deepEqual(s.expandedHits, {});
  p.resolveConfirm(true);
  stale.reject(Error("old request"));
  recall.resolve({ hits: [{ content: "old" }] });
  await Promise.all([reading, oldPage, removal, s.saveMemory(), s.saveEvidenceEdit(),
    s.toggleMemoryArchive(m), s.toggleEvidenceHidden(ev), s.deleteEvidence(ev)]);
  assert.deepEqual(s.recallHits.value, []);
  assert.equal(s.memoriesLoading.value, true);
  assert.equal(s.evidenceLoading.value, true);
  assert.deepEqual(p.dynamics.toasts.value, []);
  assert.equal(p.calls.filter(c => c.method === "POST").length, 1);
  nextMemory.resolve(payload(b));
  await flush();
  assert.equal(s.memoriesLoading.value, false);
  assert.equal(s.evidenceLoading.value, true);
  nextEvidence.resolve(payload(b));
  await flush();
  assert.equal(s.evidenceLoading.value, false);
});

test("F14 在途编辑返回不得关闭新群编辑框、覆盖保存状态或刷新新群", async () => {
  const old = deferred(), current = deferred();
  const p = panel(({ method, data }) => method === "GET" ? payload(data.umo, data.umo === a ? 1 : 2)
    : (data.memory_id ?? data.evidence_id) === 1 ? old.promise : current.promise);
  const { props, state: s, mount } = p.setup("memory/MemoryRecordsTab", viewProps(a));
  const edit = () => {
    s.openEditMemory(s.memories.value[0]);
    s.openEditEvidence(s.evidence.value[0]);
    return Promise.all([s.saveMemory(), s.saveEvidenceEdit()]);
  };
  await mount();
  await flush();
  const saving = edit();
  await flush();
  props.umo = b;
  await flush();
  const newSaving = edit();
  await flush();
  old.resolve({});
  await saving;
  assert.equal(s.memorySaving.value, true);
  assert.equal(s.evidenceSaving.value, true);
  assert.equal(s.memoryModalOpen.value, true);
  assert.equal(s.evidenceModalOpen.value, true);
  assert.equal(p.calls.filter(c => c.method === "GET").length, 4);
  assert.deepEqual(p.events, []);
  current.resolve({});
  await newSaving;
  assert.equal(s.memorySaving.value, false);
  assert.equal(s.evidenceSaving.value, false);
  assert.equal(s.memoryModalOpen.value, false);
  assert.equal(s.evidenceModalOpen.value, false);
  assert.equal(p.events.length, 2);
  assert.deepEqual(p.calls.filter(c => c.method === "POST").map(c => c.data.memory_id ?? c.data.evidence_id), [1, 1, 2, 2]);
});

test("F14 全部会话允许来自各群的合法记录，当前范围仍须复验行、会话和编辑目标", async () => {
  const p = panel(() => ({ items: [row(a, 1), row(b, 2)], total: 2 }));
  const { props, state: s, mount } = p.setup("memory/MemoryRecordsTab", viewProps(""));
  await mount();
  await flush();
  assert.equal(s.memories.value.length, 2);
  assert.equal(s.evidence.value.length, 2);
  s.openEditMemory(s.memories.value[1]);
  s.openEditEvidence(s.evidence.value[1]);
  await Promise.all([s.saveMemory(), s.saveEvidenceEdit()]);
  assert.deepEqual(p.calls.filter(c => c.method === "POST").map(c => c.data.memory_id ?? c.data.evidence_id), [2, 2]);
  props.umo = a;
  await flush();
  assert.deepEqual(s.memories.value.map((r: any) => r.umo), [a]);
  assert.deepEqual(s.evidence.value.map((r: any) => r.umo), [a]);
  s.openEditMemory(s.memories.value[0]);
  s.openEditEvidence(s.evidence.value[0]);
  s.memoryForm.umo = b;
  s.editingEvidence.value = row(b, 1);
  await Promise.all([s.saveMemory(), s.saveEvidenceEdit()]);
  assert.equal(p.calls.filter(c => c.method === "POST").length, 2);
});

test("F14 同群重选后迟到页不能修正页码，当前越界空页只重试一次", async () => {
  const late = deferred();
  const p = panel(({ data }) => data.offset === "100" ? late.promise :
    data.offset === "50" ? { total: 1, items: [] } : payload(a));
  const { state: s } = p.setup("memory/MemoryRecordsTab", viewProps(a));
  s.memoriesOffset.value = 100;
  const old = s.loadMemories();
  s.memoriesOffset.value = 50;
  await s.loadMemories();
  assert.equal(s.memoriesOffset.value, 0);
  assert.equal(s.memories.value[0].umo, a);
  late.resolve({ items: [], total: 0 });
  await old;
  assert.equal(s.memories.value[0].umo, a);
  assert.deepEqual(p.calls.map(c => c.data.offset), ["100", "50", "0"]);
});

test("F14 记忆总览也只展示最后所选会话的计数", async () => {
  const late = deferred();
  const p = panel(({ data }) => data.umo === a ? late.promise : { umos: [a, b], memories_active: 9 });
  const { state: s } = p.setup("MemoryView", { apiPrefix });
  const old = s.selectUmo(a);
  await s.selectUmo(b);
  late.resolve({ umos: [a, b], memories_active: 1 });
  await old;
  assert.equal(s.stats.value.memories_active, 9);
});
