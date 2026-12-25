import assert from "node:assert/strict";
import test from "node:test";
import { deferred, flush, panel } from "./test_audit_panel_harness.ts";

const room = "test:GroupMessage:alpha:1";
const other = "test:GroupMessage:beta:1";
const apiPrefix = "/dynamics/memory";
const props = { apiPrefix, umo: room };

test("M07 workbench requests global order on every page and ignores a late room", async () => {
  const old = deferred();
  const p = panel(({ data }) => data.umo === room ? old.promise : { daily: [12], cursor: 55, groups: [] });
  try {
    const view = p.setup("memory/ReviewWorkbench", { ...props });
    view.props.umo = other;
    await flush();
    old.resolve({ daily: [99], cursor: 1, groups: [] });
    await flush();
    assert.deepEqual(view.state.page.value.daily, [12]);
    await view.state.load(55);
    assert.equal(p.calls.at(-1)?.data.cursor, "55");
    assert.ok(p.calls.every(c => c.method === "GET" && c.data.order === "priority"));
  } finally {
    p.dispose();
  }
});

test("M07 singleton submission requires confirmation and review remains a separate action", async () => {
  const item = { id: 7, available: true, persona_id: "p" };
  const p = panel(c => c.method === "GET" ? { items: [item] } : { review_id: 41 });
  try {
    const { state } = p.setup("memory/LearningSignals", { ...props });
    await flush();
    const cancel = state.submit(item);
    assert.ok(p.confirmState.open);
    p.resolveConfirm(false);
    await cancel;
    assert.ok(p.calls.every(c => c.method === "GET"));
    const accept = state.submit(item);
    p.resolveConfirm(true);
    await accept;
    const writes = p.calls.filter(c => c.method === "POST");
    assert.equal(writes.length, 1);
    assert.ok(writes[0].path.endsWith("/reviews/signals/submit"));
    assert.deepEqual(writes[0].data, { umo: room, signal_id: 7, persona_id: "p", confirm: true });
    assert.deepEqual(p.events, [["submitted", 41]]);
  } finally {
    p.dispose();
  }
});

test("M09 guard confirmation expires when the selected conversation changes", async () => {
  const item = { id: 9, umo: room, persona_id: "role", revision: 5, generation: 3 };
  const p = panel(c => c.method === "GET" ? { items: c.data.umo === room ? [item] : [] } : {});
  try {
    const view = p.setup("memory/FeedbackHealth", { ...props, refresh: 0 });
    await flush();
    const cancel = view.state.change(item, "quarantine");
    view.props.umo = other;
    p.resolveConfirm(true);
    await cancel;
    assert.equal(p.calls.filter(c => c.method === "POST").length, 0);
    view.props.umo = room;
    await flush();
    const accept = view.state.change(item, "quarantine");
    p.resolveConfirm(true);
    await accept;
    const writes = p.calls.filter(c => c.method === "POST");
    assert.equal(writes.length, 1);
    assert.ok(writes[0].path.endsWith("/feedback/guard"));
    assert.deepEqual(writes[0].data, { lesson_id: 9, lesson_umo: room, umo: room, revision: 5, generation: 3,
      persona_id: "role", action: "quarantine", confirm: true });
  } finally {
    p.dispose();
  }
});

test("M05 feedback panel discards delayed cases and lessons from the previous room", async () => {
  const old = deferred();
  const p = panel(({ data }) => data.umo === room ? old.promise : { items: [{ id: 42 }], total: 1 });
  try {
    const view = p.setup("memory/MemoryFeedbackPanel", { ...props, availableUmos: [room, other] });
    const tasks = [view.state.loadCases(), view.state.loadLessons()];
    view.props.umo = other;
    await flush();
    old.resolve({ items: [{ id: 1 }], total: 1 });
    await Promise.all(tasks);
    assert.equal(view.state.lessons.value[0].id, 42);
    assert.equal(view.state.cases.value[0].id, 42);
  } finally {
    p.dispose();
  }
});
