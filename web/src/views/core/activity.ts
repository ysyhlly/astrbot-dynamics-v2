export interface GroupScope {
  umo: string;
  group_id: string;
  is_private: boolean;
  live: boolean;
  bound: boolean;
  takeover_enabled: boolean;
  shadow_mode: boolean;
}

export interface Affair {
  id: number;
  title: string;
  kind: "报名" | "活动" | "投票" | "接龙" | "待办" | "值日";
  status: string;
  due: number;
  capacity: number;
  count: number;
  waiting: number;
  votes: number[];
  options?: string[];
}

interface Reference {
  id: number;
  version: number;
  kind: "群公告" | "群规" | "FAQ" | "解决方案";
  title: string;
  status: "已确认" | "已过期" | "已撤回";
  expires_at: number | null;
  expires_on: string;
}

export interface GroupWork {
  umo: string;
  group_id: string;
  persona_id: string;
  affairs: { total: number; items: Affair[] };
  handbook: {
    total: number;
    active: number;
    pending: number;
    rejected: number;
    expired: number;
    withdrawn: number;
    items: Reference[];
  };
}

export function availableGroups(rows: GroupScope[]) {
  return rows.filter(row => {
    if (row.is_private !== false || row.bound !== true ||
        row.takeover_enabled !== true || row.shadow_mode !== false) return false;
    // Match scope.actual_group while preserving the original sender_group session key.
    const raw = /^[^:*]+:(?:GroupMessage|group):([^:*]+)$/i.exec(row.umo)?.[1];
    return raw && (raw.match(/_(\d+)$/)?.[1] ?? raw) === row.group_id;
  });
}

export function scopedWork(group: GroupScope, data: GroupWork) {
  if (data.umo !== group.umo || data.group_id !== group.group_id || !data.persona_id ||
      !Array.isArray(data.affairs?.items) || !Array.isArray(data.handbook?.items) ||
      !data.affairs.items.every(item => Array.isArray(item.votes))) {
    throw new Error("群会话或摘要格式不匹配");
  }
  return {
    ...data,
    handbook: {
      ...data.handbook,
      items: data.handbook.items.filter(item => ["已确认", "已过期", "已撤回"].includes(item.status)),
    },
  };
}

const timeFormat = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

export function dueLabel(seconds: number) {
  return seconds ? timeFormat.format(seconds * 1000) : "未设时间";
}

export function memberCommands(item: Affair) {
  const id = "#" + item.id;
  const commands = ["查看 " + id];
  if (item.status === "进行中") {
    switch (item.kind) {
      case "投票": commands.push("投票 " + id + " 1"); break;
      case "接龙": commands.push("接龙 " + id + " 接龙内容"); break;
      case "待办": commands.push((item.count ? "完成 " : "认领 ") + id); break;
      default: commands.push("报名 " + id);
    }
    if (item.count) commands.push("退出 " + id);
    if (item.due > Date.now() / 1000) commands.push("提醒我 " + id, "取消提醒 " + id);
  }
  return commands.map(command => "/群事务 " + command);
}

export const guides = [
  {
    role: "群成员",
    hint: "本人报名、投票或投稿。提醒会在本群公开发送一次，改期后需重新订阅。",
    commands: [
      "/群事务 创建 活动 周末读书会 限8人 明天 20:00",
      "/群事务 创建 投票 下次读什么 | 小说 | 散文",
      "/群资料 投稿 FAQ|怎样报名|在群内发送报名指令|活动说明|长期",
      "/群资料 查询 群规",
    ],
  },
  {
    role: "创建者或管理员",
    hint: "可以改期、结束或取消事务。待办认领人也可完成待办，当值成员也可轮换。",
    commands: ["/群事务 改期 #编号 明天 20:00", "/群事务 结束 #编号", "/群事务 取消 #编号"],
  },
  {
    role: "管理员",
    hint: "在管理员后台审阅正文与出处。审核可选通过或驳回，发布、修订和停用也需在群内确认。",
    commands: ["/群资料 待审核", "/群资料 帮助"],
  },
];

export type ReviewMode = "active" | "pending" | "history";
export interface Snapshot extends Omit<Reference, "status" | "expires_at"> {
  status: Reference["status"] | "待审核" | "已驳回";
  action: string;
  stamp: string;
  source?: string;
  body?: string;
  review_codes?: Record<"通过" | "驳回", string>;
}

export function reviewCommands(row: Snapshot) {
  if (row.status !== "待审核" || typeof row.body !== "string" || typeof row.source !== "string" ||
      !Number.isSafeInteger(row.id) || row.id < 1 || !Number.isSafeInteger(row.version) || row.version < 1) return [];
  const commands: string[] = [];
  for (const choice of ["通过", "驳回"] as const) {
    const code = row.review_codes?.[choice];
    if (typeof code !== "string" || !/^[0-9]{1,12}\.[a-f0-9]{32}$/.test(code)) return [];
    commands.push(`/群资料 审核 #${row.id} v${row.version} ${choice} 范围${code} 确认`);
  }
  return commands;
}
export interface ReviewPage {
  umo: string;
  group_id: string;
  persona_id: string;
  mode: ReviewMode;
  page: number;
  more: boolean;
  items: Snapshot[];
}

export function checkReview(work: GroupWork, data: ReviewPage, mode: ReviewMode, page: number,
  target?: Pick<Snapshot, "id" | "version">) {
  if (data.umo !== work.umo || data.group_id !== work.group_id || data.persona_id !== work.persona_id ||
      data.mode !== mode || data.page !== page || !Array.isArray(data.items) || data.items.length > 10 ||
      data.items.some(row => !Number.isSafeInteger(row.id) || !Number.isSafeInteger(row.version) ||
        (mode === "active" && row.status !== "已确认") || (mode === "pending" && row.status !== "待审核"))) {
    throw new Error("资料范围已变化");
  }
  if (target) {
    const item = data.items[0];
    if (data.items.length !== 1 || !item || item.id !== target.id || item.version !== target.version ||
        typeof item.source !== "string" || typeof item.body !== "string") throw new Error("版本已变化");
  } else if (data.items.some(row => row.body !== undefined || row.source !== undefined)) {
    throw new Error("列表不应包含正文和出处");
  }
  return data;
}
