import test from "node:test";
import assert from "node:assert/strict";
import { availableGroups, dueLabel, memberCommands, scopedWork } from "../src/views/core/activity.ts";
import { mockGroupWork } from "../src/api/mockGroupWork.ts";

const group = {
  umo: "qq:group:10086", group_id: "10086", is_private: false, live: true,
  bound: true, takeover_enabled: true, shadow_mode: false,
};

test("保留历史会话和 sender_group 真实 UMO，排除别名和不可接管范围", () => {
  const saved = { ...group, live: false, umo: "bot:GroupMessage:42_10086" };
  const excluded = [
    { bound: false }, { is_private: true }, { shadow_mode: true }, { takeover_enabled: false },
    { umo: "group:10086" }, { umo: "qq:FriendMessage:10086" }, { umo: "qq:group:*" },
    { group_id: "999" }, { umo: "qq:group:10086:extra" },
  ];
  assert.deepEqual(availableGroups([group, ...excluded.map(row => ({ ...group, ...row })), saved]), [group, saved]);
});

test("不展示错群、错会话、无人格或未审核的资料", () => {
  const data = mockGroupWork(group.umo);
  for (const change of [{ group_id: "2" }, { umo: "bot:group:10086" }, { persona_id: "" }]) {
    assert.throws(() => scopedWork(group, { ...data, ...change }));
  }
  const book = data.handbook;
  const extra = ["待审核", "已驳回"].map(status => ({ ...book.items[0], status }));
  const dirty = { ...book, items: [...book.items, ...extra] };
  assert.deepEqual(scopedWork(group, { ...data, handbook: dirty as typeof book }).handbook, book);
});

test("演示群覆盖满员候补、票数和有效期，其他会话没有样例记录", () => {
  const { affairs, handbook } = mockGroupWork(group.umo);
  const [event, poll] = affairs.items;
  assert.equal(event.capacity, event.count);
  assert.ok(event.waiting > 0);
  assert.equal(poll.votes.reduce((a, b) => a + b), poll.count);
  assert.equal(handbook.total, handbook.items.length + handbook.pending + handbook.rejected);
  assert.equal(handbook.items.find(item => item.status === "已过期")?.expires_on, "2024-12-31");
  for (const umo of ["qq:group:20480", "qq:private:10086"]) {
    const empty = mockGroupWork(umo);
    assert.equal(empty.affairs.total + empty.handbook.total, 0);
  }
});

test("按类型生成本人指令，截止后仅查看", () => {
  const [event, poll, done] = mockGroupWork(group.umo).affairs.items;
  assert.ok(memberCommands(event).includes("/群事务 报名 #3"));
  assert.ok(memberCommands(event).includes("/群事务 提醒我 #3"));
  assert.ok(memberCommands(poll).includes("/群事务 投票 #2 1"));
  assert.deepEqual(memberCommands(done), ["/群事务 查看 #1"]);
  assert.deepEqual(memberCommands({ ...poll, status: "已截止" }), ["/群事务 查看 #2"]);
});

test("按 Unix 秒显示北京时间，未设时间不显示纪元日期", () => {
  assert.equal(dueLabel(0), "未设时间");
  assert.match(dueLabel(Date.parse("2026-12-31T16:15:00Z") / 1000), /2027.01.01 00:15/);
});
