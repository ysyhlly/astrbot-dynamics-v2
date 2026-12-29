import assert from "node:assert/strict";
import test from "node:test";
import { deferred, flush, panel } from "./test_audit_panel_harness.ts";

const A = "one:GroupMessage:42", B = "two:GroupMessage:42";
const propsFor = (umo: string) => ({ apiPrefix: "/api/dynamics/memory", umo, availableUmos: [A, B] });
const view = "memory/MemoryLearningTab";
const audit = "/api/dynamics/core/audit";
const empty = { items: [], total: 0 };
const review = (id: number, umo: string, risk?: boolean) => ({
  id, umo, title: "local", status: "pending", kind: "chronicle_event", domain: "chronicle", payload: { risk },
});
const items = [review(9, A, true), review(10, B, false), { ...review(11, A), manual_only: true }];
const failed = [
  { review_id: 9, umo: A, error: "人工复核" },
  { review_id: 10, umo: B, error: "版本变化" },
];
const fullFailure = { succeeded_count: 0, failed_count: 2, failed, audit_recorded: true };
const fullSuccess = { succeeded_count: 1, failed_count: 0, failed: [], audit_recorded: true };
const auditRow = { domain: "memory", action: "review_batch_approve", detail: { failed, succeeded_ids: [] } };

test("审核首屏只读分页和审计，慢响应不妨碍切页，切群后旧请求失效", async () => {
  const old = deferred();
  const p = panel(({ path, data }) => {
    if (path.endsWith("/reviews")) return data.umo === A ? old.promise : { items: [items[1]], total: 14650 };
    return empty;
  });
  try {
    const { props, state: s, mount } = p.setup(view, propsFor(A));
    await mount();
    await flush();
    assert.deepEqual(p.calls.map(c => c.path).sort(), [audit, "/api/dynamics/memory/reviews"]);
    assert.equal(s.boardOpen.value, false);
    assert.equal(s.reviewsLoading.value, true);
    s.innerSection.value = "traits";
    await flush();
    assert.equal(s.traitsReady.value, true);
    assert.equal(p.calls.at(-1)?.path, "/api/dynamics/memory/traits");
    props.umo = B;
    await flush();
    assert.equal(p.calls.length, 4);
    assert.equal(p.calls.at(-1)?.data.umo, B);
    s.innerSection.value = "reviews";
    await flush();
    old.resolve({ items: [items[0]], total: 1 });
    await flush();
    assert.equal(s.reviewsTotal.value, 14650);
    assert.deepEqual(s.reviews.value, [items[1]]);
    assert.equal(s.reviewsLoading.value, false);
    assert.equal(p.calls.length, 6);
    assert.ok(p.calls.every(c => c.method === "GET"));
  } finally { p.dispose(); }
});

test("手动刷新可替换无响应的审核查询，晚到数据无法覆盖新页", async () => {
  const slow = deferred();
  let count = 0;
  const p = panel(({ path }) => path.endsWith("/reviews") ? ++count === 1 ? slow.promise : { items: [items[0]] } : empty);
  try {
    const { state: s, mount } = p.setup(view, propsFor(A));
    await mount();
    await flush();
    await s.refreshAll();
    assert.equal(count, 2);
    assert.equal(s.reviewsLoading.value, false);
    slow.resolve(empty);
    await flush();
    assert.deepEqual(s.reviews.value, [items[0]]);
  } finally { p.dispose(); }
});

test("大批失败记录只渲染当前页，审核失败可重试，审核完成不会预载特质", async () => {
  const rows = Array.from({ length: 100 }, (_, i) => ({ domain: "memory", action: "review_batch_approve",
    detail: { failed: Array.from({ length: 100 }, (_, j) => ({ review_id: i * 100 + j + 1, umo: A, error: "冲突" })) } }));
  let attempt = 0;
  const p = panel(({ path }) => {
    if (path === audit) return { items: rows };
    if (path.endsWith("/reviews")) {
      if (!attempt++) throw Error("读取超时");
      return { items: [items[0]] };
    }
    return empty;
  });
  try {
    const { state: s, mount } = p.setup(view, propsFor(A));
    await mount();
    await flush();
    assert.match(s.reviewsError.value, /读取超时/);
    assert.equal(s.batchFailures.value.length, 10000);
    assert.equal(s.failurePage.value.length, 20);
    s.failureOffset.value = 20;
    assert.equal(s.failurePage.value[0].review_id, 21);
    await s.loadReviews();
    assert.equal(s.reviewsError.value, "");
    s.expandedReview.value = 9;
    await s.actOnReview(s.reviews.value[0], "approve");
    assert.equal(s.expandedReview.value, null);
    assert.equal(s.failureOffset.value, 0);
    assert.ok(!p.calls.some(c => c.path.endsWith("/traits")));
  } finally { p.dispose(); }
});

test("按需加载成员与红线，已填写的红线草稿在标签切换时保留", async () => {
  const p = panel(() => empty);
  try {
    const { position } = p.load("composables/consoleNavigation");
    position.value = { ...position.value, tab: "memory", sub: "learning", section: "members" };
    const { state: s, mount } = p.setup(view, propsFor(A));
    await mount();
    await flush();
    assert.deepEqual(p.calls.map(c => c.path), ["/api/dynamics/memory/members"]);
    s.innerSection.value = "redlines";
    await flush();
    s.redlines.policy = "草稿";
    s.innerSection.value = "members";
    await flush();
    s.innerSection.value = "redlines";
    await flush();
    assert.equal(p.calls.length, 2);
    assert.equal(s.redlines.policy, "草稿");
  } finally { p.dispose(); }
});

test("U06 全部失败保持勾选和逐项原因，按实例、群和风险汇总，刷新恢复失败列表", async () => {
  const p = panel(({ path }) => path.endsWith("/reviews") ? { items } : path === audit ? { items: [auditRow] } :
    path.endsWith("/reviews/batch") ? fullFailure : empty);
  const { state: s } = p.setup(view, propsFor(""));
  await s.loadReviews();
  s.toggleSelectAllPending();
  const act = s.batchActReviews("approve");
  assert.ok(p.confirmState.message.includes(A));
  assert.ok(p.confirmState.message.includes(B));
  assert.match(p.confirmState.message, /风险 1 条/);
  assert.match(p.confirmState.message, /普通 1 条/);
  assert.doesNotMatch(p.confirmState.message, /#11/);
  s.toggleReviewSelect(9);
  p.resolveConfirm(true);
  await act;
  const req = p.calls.find(c => c.path.endsWith("/reviews/batch"))!;
  assert.deepEqual(req.data.expected_umos, { 9: A, 10: B });
  assert.deepEqual(s.selectedReviewIds.value, [9, 10]);
  assert.deepEqual(s.batchFailures.value, failed);
  assert.match(s.batchResult.value, /全部失败/);
  assert.equal(p.dynamics.toasts.value.at(-1).kind, "error");
  assert.deepEqual(p.events, []);
  assert.equal(p.calls.filter(c => c.path === audit && c.method === "POST").length, 0);
  s.batchFailures.value = [];
  await s.refreshAll();
  assert.deepEqual(s.batchFailures.value, failed);
  assert.match(s.batchResult.value, /审计/);
  p.dispose();
});

test("U06 部分成功后只提交失败项，旧接口失败字段和审计写入也可恢复", async () => {
  const logs: any[] = [];
  const submitted: number[][] = [];
  const p = panel(({ path, data, method }) => {
    if (path === audit) {
      if (method === "GET") return { items: logs };
      logs.unshift(data);
      return { ok: true };
    }
    if (path.endsWith("/reviews")) return { items };
    if (path.endsWith("/reviews/batch")) {
      submitted.push(data.review_ids);
      return submitted.length === 1
        ? { succeeded_count: 1, failed_count: 1, failed: [{ id: 10, reason: "版本变化" }] }
        : { succeeded_count: 1, failed_count: 0, failed: [] };
    }
    return empty;
  });
  const { state: s } = p.setup(view, propsFor(""));
  await s.loadReviews();
  s.toggleSelectAllPending();
  const pending = s.batchActReviews("reject");
  p.resolveConfirm(true);
  await pending;
  assert.deepEqual(s.batchFailures.value, [failed[1]]);
  assert.deepEqual(s.selectedReviewIds.value, [10]);
  assert.deepEqual(s.reviews.value.map((r: any) => r.id), [10, 11]);
  assert.match(s.batchResult.value, /部分成功/);
  assert.equal(p.dynamics.toasts.value.at(-1).kind, "info");
  assert.deepEqual(logs[0].detail.failed, [failed[1]]);
  assert.deepEqual(logs[0].detail.succeeded_ids, [9]);
  s.recheckFailures();
  await flush();
  assert.equal(p.calls.filter(c => c.path.endsWith("/reviews")).at(-1)!.data.review_ids, "10");
  assert.deepEqual(s.reviews.value.map((r: any) => r.id), [10]);
  assert.deepEqual(s.selectedReviewIds.value, [10]);
  const retry = s.batchActReviews("reject");
  p.resolveConfirm(true);
  await retry;
  assert.deepEqual(submitted, [[9, 10], [10]]);
  assert.deepEqual(s.batchFailures.value, []);
  assert.match(s.batchResult.value, /全部成功/);
  assert.equal(p.dynamics.toasts.value.at(-1).kind, "success");
  await s.refreshAll();
  assert.deepEqual(s.batchFailures.value, []);
  p.dispose();
});

test("U06 审计按最近结果去重且只恢复本群，重新复核不越过手动审核", async () => {
  const logs = [
    { domain: "memory", action: "review_batch_reject", detail: JSON.stringify({ succeeded_ids: [9] }) },
    { domain: "memory", action: "review_batch_approve", detail: "plain" },
    { domain: "memory", action: "review_batch_approve", detail: { count: 2 } },
    { domain: "world", action: "review_batch_approve", detail: { failed: [failed[0]] } },
    auditRow, auditRow,
  ];
  const p = panel(({ path }) => path === audit ? { items: logs } :
    path.endsWith("/reviews") ? { items: [items[0], { ...items[1], manual_only: true }, items[2]] } : empty);
  const { props, state: s, mount } = p.setup(view, propsFor(A));
  await mount();
  await flush();
  assert.deepEqual(s.batchFailures.value, []);
  props.umo = B;
  await flush();
  assert.deepEqual(s.batchFailures.value, [failed[1]]);
  s.recheckFailures();
  await flush();
  assert.equal(s.reviews.value.length, 1);
  assert.equal(s.reviews.value[0].manual_only, true);
  assert.deepEqual(s.pendingReviews.value, []);
  assert.deepEqual(s.selectedReviewIds.value, []);
  assert.ok(!p.calls.some(c => c.method === "POST"));
  p.dispose();
});

test("U06 旧确认、旧审计和旧批次不能更改切换后的队列与勾选", async () => {
  const oldAudit = deferred(), oldBatch = deferred();
  let reads = 0;
  const p = panel(({ path }) => path === audit ? ++reads === 1 ? oldAudit.promise : empty :
    path.endsWith("/reviews") ? { items } : path.endsWith("/reviews/batch") ? oldBatch.promise : empty);
  const { props, state: s, mount } = p.setup(view, propsFor(A));
  await mount();
  await flush();
  s.toggleSelectAllPending();
  const cancel = s.batchActReviews("approve");
  assert.equal(p.confirmState.open, true);
  props.umo = B;
  p.resolveConfirm(true);
  await cancel;
  await flush();
  assert.ok(!p.calls.some(c => c.method === "POST"));
  s.toggleSelectAllPending();
  const act = s.batchActReviews("approve");
  p.resolveConfirm(true);
  await flush();
  props.umo = A;
  await flush();
  s.toggleSelectAllPending();
  oldBatch.resolve(fullSuccess);
  oldAudit.resolve({ items: [auditRow] });
  await act;
  await flush();
  assert.deepEqual(s.selectedReviewIds.value, [9]);
  assert.deepEqual(s.batchFailures.value, []);
  assert.equal(s.batchReviewBusy.value, false);
  assert.deepEqual(p.events, []);
  assert.deepEqual(p.dynamics.toasts.value, []);
  p.dispose();
});

test("U06 网络异常或不完整结果不报成功；独立审计故障保留失败原因", async () => {
  let attempt = 0;
  const p = panel(({ path }) => {
    if (path.endsWith("/reviews")) return { items };
    if (path.endsWith("/reviews/batch")) {
      if (++attempt === 1) throw Error("offline");
      if (attempt === 2) return { succeeded_count: 1, failed_count: 1 };
      return { ...fullFailure, audit_recorded: false };
    }
    return empty;
  });
  const { state: s } = p.setup(view, propsFor(""));
  await s.loadReviews();
  s.toggleSelectAllPending();
  for (let i = 0; i < 3; i++) {
    const action = s.batchActReviews("approve");
    p.resolveConfirm(true);
    await action;
    assert.equal(p.dynamics.toasts.value.at(-1).kind, "error");
    assert.deepEqual(s.selectedReviewIds.value, [9, 10]);
  }
  assert.match(s.auditWarning.value, /审计/);
  assert.deepEqual(s.batchFailures.value, failed);
  p.dispose();
});
