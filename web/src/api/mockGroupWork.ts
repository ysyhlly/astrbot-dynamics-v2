import type { GroupWork } from "../views/core/activity";

export function mockGroupWork(umo: string): GroupWork {
  const group_id = umo.split(":").pop()?.replace(/^.*_(?=\d+$)/, "") ?? "";
  const demo = /^[^:*]+:(group|GroupMessage):10086$/i.test(umo);
  const due = Math.floor(Date.now() / 1000) + 86400;
  return {
    umo, group_id, persona_id: "default",
    affairs: {
      total: demo ? 3 : 0,
      items: demo ? [
        { id: 3, kind: "活动", title: "周末手冲分享会", status: "进行中",
          due, capacity: 6, count: 6, waiting: 2, votes: [] },
        { id: 2, kind: "投票", title: "下次分享的咖啡产区", status: "进行中",
          due: due + 3600, capacity: 0, count: 9, waiting: 0, votes: [5, 1, 3] },
        { id: 1, kind: "待办", title: "整理冲煮笔记", status: "已完成",
          due: 0, capacity: 0, count: 1, waiting: 0, votes: [] },
      ] : [],
    },
    handbook: {
      total: demo ? 4 : 0, active: demo ? 2 : 0, pending: demo ? 1 : 0,
      expired: demo ? 1 : 0, withdrawn: 0, rejected: 0,
      items: demo ? [
        { id: 3, version: 2, kind: "FAQ", title: "如何借用手冲器具", status: "已确认",
          expires_at: null, expires_on: "长期" },
        { id: 2, version: 1, kind: "群规", title: "第一条", status: "已确认",
          expires_at: null, expires_on: "长期" },
        { id: 1, version: 3, kind: "群公告", title: "旧址开放时间", status: "已过期",
          expires_at: Date.parse("2025-01-01T00:00:00+08:00") / 1000, expires_on: "2024-12-31" },
      ] : [],
    },
  };
}

