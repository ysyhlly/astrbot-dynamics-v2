import test from "node:test";
import assert from "node:assert/strict";
import { checkReview, type ReviewPage } from "../src/views/core/activity.ts";
import { mockGroupWork } from "../src/api/mockGroupWork.ts";

const work = mockGroupWork("qq:group:10086");
const target = { id: 1, version: 2 };
const data: ReviewPage = {
  umo: work.umo, group_id: work.group_id, persona_id: work.persona_id,
  page: 1, mode: "pending", more: false,
  items: [{ ...target, kind: "FAQ", title: "Example", status: "待审核", stamp: "today",
    action: "投稿", expires_on: "长期" }],
};

test("审阅仅接受本群本人格与指定版本，列表不接收原文", () => {
  assert.equal(checkReview(work, data, "pending", 1), data);
  const details = { ...data, items: [{ ...data.items[0], body: "<b>text</b>", source: "manual" }] };
  assert.equal(checkReview(work, details, "pending", 1, target), details);
  assert.throws(() => checkReview(work, details, "pending", 1));
  assert.throws(() => checkReview(work, { ...data, mode: "active" }, "active", 1));
  for (const change of [{ umo: "qq:group:1" }, { group_id: "1" }, { persona_id: "" }, { page: 2 }]) {
    assert.throws(() => checkReview(work, { ...details, ...change }, "pending", 1, target));
  }
  assert.throws(() => checkReview(work, details, "pending", 1, { ...target, version: 3 }));
});
