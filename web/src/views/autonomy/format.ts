export interface JournalRow {
  cycle_id: string;
  mode?: string;
  created_at?: number;
  started_at?: number;
  finished_at?: number;
  action?: string;
  trigger?: string;
  reason?: string;
}
export interface QuotaWindow {
  complete: boolean;
  consumed: number;
  limit: number | null;
  remaining: number | null;
  releasesAt: number | null;
}
export function actionWindow(records: JournalRow[], mode: string, limit: number | undefined,
                              now: number, complete = true): QuotaWindow {
  const starts = new Map<string,number>();
  for (const row of records) {
    const time = row.created_at ?? row.started_at;
    if (!time || row.mode !== mode || time < now - 86400) continue;
    if (["act","pursue","grow"].includes(row.action || "") ||
        (row.trigger === "growth" && row.reason === "action_incomplete")) starts.set(row.cycle_id,time);
  }
  const ordered = Array.from(starts.values()).sort((a,b) => a-b);
  const cap = typeof limit === "number" && Number.isInteger(limit) && limit >= 0 ? limit : null;
  const remaining = cap == null || !complete ? null : Math.max(0,cap-ordered.length);
  const end = cap && remaining === 0 ? ordered[ordered.length-cap] + 86400 : null;
  return {complete,consumed:ordered.length,limit:cap,remaining,releasesAt:end};
}
export function selectWindow<T extends JournalRow>(records: T[], now: number): T[] {
  return records.filter(r => (r.created_at ?? r.started_at ?? 0) >= now - 86400);
}
export function shortRoom(umo?: string) {
  if (!umo) return "独处";
  const part = umo.match(/(?:^|:)(?:groupmessage|group|group_message):([^:]+)$/i);
  return part ? "群 " + part[1].split("_").pop() : umo;
}
export function prettyMoment(ts?: number | null, now = Date.now()/1000) {
  if (!ts || !Number.isFinite(ts)) return "未安排";
  const d = new Date(ts*1000);
  const today = new Date(now*1000);
  const tomorrow = new Date(today);
  tomorrow.setDate(today.getDate()+1);
  const date = d.toDateString() === today.toDateString() ? "今天" :
    d.toDateString() === tomorrow.toDateString() ? "明天" : (d.getMonth()+1) + "月" + d.getDate() + "日";
  return date+" "+String(d.getHours()).padStart(2,"0")+":"+String(d.getMinutes()).padStart(2,"0");
}
export const actionNames: Record<string,string> = {
  mood:"短暂兴致",taste:"日常口味",pattern:"认识自己",reconsider:"改变看法",forget:"放下旧看法",
  browse:"回看群内材料",link:"联系两件事",revisit:"回看旧物",collect:"留下纪念物",arrange:"布置藏品",redesign:"重新设计纪念物",
  shelve:"收起藏品",pastime:"私人随记",discard:"丢掉随记",
  create:"提出目标",reshape:"改变方向",combine:"合并目标",pause:"搁置目标",resume:"恢复目标",
  finish:"完成目标",drop:"放下目标",consider:"产生想法",compare:"对照材料",read:"回顾阅读",
  write:"创作初稿",revise:"修订作品",open:"允许提及",withdraw:"收起作品",offer:"准备分享",
  reflect:"记录感想",opinion:"提出观点",distill:"总结方法",feedback:"收到了反馈",
  start_project:"创建长篇",continue_project:"续写作品",finish_project:"作品定稿",take_snapshot:"保存随手拍",
  wiki_search:"查阅百科",plan_tomorrow:"安排明天",read_horizons:"阅读见闻",
  life_water:"照料花草",life_cook:"准备餐饮",life_enjoy:"享用餐饮",life_story:"推进手稿",
  life_pause:"安排休息",life_indoors:"调整外出",life_invite:"邀请亲友",life_meet:"赴约",
  life_accept:"接受邀约",life_decline:"婉拒邀约",
};
export const labels: Record<string,string> = {
  off:"关闭",live:"正式",shadow:"影子",stay:"保持沉默",observe:"看看群聊",speak:"主动发言",
  defer:"推迟",drop:"放弃",rest:"休息",pursue:"继续探索",act:"自主行动",grow:"自主成长",
  growth:"成长检查",scheduled:"定时检查",manual:"手动检查",postscript:"补充说明",
  awake:"清醒",sleep:"睡眠",busy:"忙碌",idle:"空闲",active:"进行中",paused:"已搁置",dropped:"已放下",
  completed:"已完成",expired:"已过期",cancelled:"已取消",pending:"待考虑",deferred:"已推迟",sent:"已发送",claimed:"处理中",
  reading:"阅读",memory:"记忆",group:"群聊",spontaneous:"临时念头",life:"自主生活",life_action:"来自生活",experience:"生活经历",goal:"作品",horizons:"群间见闻",
  discussion:"讨论",musing:"想法",followup:"后续",work:"作品",metadata_only:"标题与简介",subtitle_only:"字幕",
  full_text:"全文",full_video:"完整视频",curiosity:"好奇",note:"随记",project:"创作",ignored:"未确认",negative:"明确拒绝",replied:"已接话",
};
export function displayName(code?: string, fallback = "—") { return code ? labels[code] || code : fallback; }
export function displayStage(code?: string) {
  if (!code) return "未记录";
  if (code.startsWith("reading:")) return "阅读 · " + displayName(code.slice(8));
  return actionNames[code] || displayName(code);
}

export const wakeNames: Record<string,string> = {
  rotation:"轮到这里", due:"想起到期的目标", clue:"遇到新线索", feedback:"作品有新回应", continue:"继续上一步",
};
export const placeNames: Record<string,string> = {
  album:"收藏册", shelf:"书架", desk:"书桌", wall:"照片墙", box:"收纳盒",
};
export const facetNames: Record<string,string> = {
  taste:"日常口味", mood:"短暂兴致", pattern:"自我认识", pastime:"私人随记",
};
export const signNames: Record<string,string> = {
  like:"偏爱", avoid:"不太喜欢", unsure:"还没想好", curious:"好奇", tired:"有些厌倦",
};
