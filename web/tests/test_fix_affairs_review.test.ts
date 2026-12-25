import test from "node:test";
import assert from "node:assert/strict";
import { guides, reviewCommands, type Snapshot } from "../src/views/core/activity.ts";

test("只复制待审核详情的带范围指令，缺码、旧版响应或无原文时不降级", () => {
  const codes = { 通过: "1800000000." + "a".repeat(32), 驳回: "1800000000." + "b".repeat(32) };
  const detail: Snapshot = {
    id: 12, version: 3, title: "草稿", kind: "FAQ", status: "待审核", action: "投稿",
    body: "保密内容", source: "保密出处", stamp: "今天", expires_on: "长期", review_codes: codes,
  };
  assert.deepEqual(reviewCommands(detail), [
    `/群资料 审核 #12 v3 通过 范围${codes.通过} 确认`,
    `/群资料 审核 #12 v3 驳回 范围${codes.驳回} 确认`,
  ]);
  assert.deepEqual(reviewCommands({ ...detail, review_codes: undefined }), []);
  assert.deepEqual(reviewCommands({ ...detail, review_codes: { ...codes, 驳回: "bad 确认" } }), []);
  assert.deepEqual(reviewCommands({ ...detail, body: undefined }), []);
  assert.deepEqual(reviewCommands({ ...detail, status: "已确认" }), []);
  assert.ok(guides.every(g => g.commands.every(cmd => !cmd.startsWith("/群资料 审核 "))));
});
