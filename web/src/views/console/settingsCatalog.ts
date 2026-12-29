// Presentation only. Group IDs used for writes always come from the server.
export const catalog = {
  core: {
    title: "群聊核心", help: "决定接管哪些群、何时接话和主动开场。单群例外在「群聊与会话」调整，整套模型方案在「模型中心」管理。",
    common: ["enable", "shadow_mode", "takeover_all", "takeover_groups", "exclude_groups", "private_chat_enabled", "presence_knob", "debounce_seconds"],
  },
  memory: {
    title: "记忆与学习", help: "管理记忆读写权限、召回和学习规则。查看记录或审核学习结果，请进入群间记忆。",
    common: ["access_control_whitelist_enabled", "access_control_allowed_ids", "access_control_disabled_ids", "recall_top_k", "enable_vectors", "enable_rerank", "learning_enabled", "feedback_learning_enabled"],
  },
  world: {
    title: "角色世界", help: "设置角色作息、世界书注入、天气和见闻。角色的具体日程、地点和条目在群间世界管理。",
    common: ["enabled", "timezone", "quiet_hours", "worldbook_enabled", "weather_mode", "enable_idle_reading", "horizons_daily_read_limit"],
  },
  visual: {
    title: "视觉与表情", help: "设置表情和生图的默认策略。单群偏好、图库和生图任务在视觉工坊管理。",
    common: ["auto_collect_stickers", "sticker_intake", "auto_send_meme", "default_sticker_frequency", "enable_embedding_search", "image_provider", "image_model"],
  },
  steam: {
    title: "Steam", help: "设置凭据、轮询和通知规则。账号绑定、游玩记录和成就在 Steam 监控页管理。",
    common: ["enabled", "steam_api_key", "poll_interval_seconds", "enable_game_start_notify", "enable_game_end_notify", "enable_achievement_poll"],
  },
  game_wiki: {
    title: "游戏百科", help: "设置检索来源、正文长度和缓存期限。查看未命中记录或清理缓存，请进入游戏百科。",
    common: ["default_max_chars", "page_cache_ttl_hours", "search_cache_ttl_hours", "enable_builtin_games", "enable_english_fallback", "enable_esports_liquipedia"],
  },
};

export type ModuleId = keyof typeof catalog;

const labels: Record<string, string> = {
  takeover: "接管与权限", decision: "接话判断与存在感", debounce: "消息合并与等待",
  routing: "对话归属", pacing: "分段与发送节奏", vibe: "社交分寸与作息",
  budget: "并发与防护", context: "上下文长度", autonomy: "主动发言与成长",
  models: "模型与路由", basic: "访问权限", recall: "记忆召回", decay: "衰减与过滤",
  extraction: "提炼与反思", learning: "社交学习与反馈", chronicle: "群史与传记",
  clock_schedule: "角色时钟与作息", worldbook_inject: "世界书注入", geo_life_snapshot: "天气、位置与随手拍",
  horizons_model_review: "见闻与审核", horizons_poll_quota: "见闻频率与配额",
  generation: "生图接口与画幅", policy_joint: "媒体权限与限流", search_send: "检索与发送",
  network_cache: "代理与缓存", notifications: "通知与排行", polling: "轮询与过滤",
};

export function groupTitle(group: { id: string; title: string }) {
  return labels[group.id] ?? group.title;
}

export function topic(group: string, key: string) {
  if (group === "autonomy") {
    if (/^autonomy_life_/.test(key)) return "日常生活与分享";
    if (/^autonomy_(agency_|growth_(enabled|interval))/.test(key)) return "成长与探索";
    if (/^autonomy_(actions_|growth_)/.test(key)) return "行动权限与预算";
    return "主动开场与冷却";
  }
  if (group === "learning") {
    if (key.startsWith("impression_")) return "成员印象";
    if (/^feedback_(emoji|trusted)/.test(key)) return "表情反馈与可信成员";
    if (/^feedback_(inject|max_active|lesson|cross_group)/.test(key)) return "经验审核与使用";
    if (key.startsWith("feedback_")) return "回复反馈与评估";
    if (/^(followup_|memory_correction)/.test(key)) return "记忆修正与后续跟进";
    return "社交关系与表达";
  }
  if (group === "policy_joint") {
    if (key.includes("rate_limit")) return "发送限流";
    if (/^(send|steal|group)_/.test(key)) return "收发范围";
    return "联合回复与留存";
  }
  return "";
}

const synonyms: Record<string, string> = {
  takeover_groups: "白名单 接管群 群号", exclude_groups: "黑名单 排除群", presence_knob: "话多 活跃 插嘴",
  shadow_mode: "影子 只看不说", autonomy_groups: "主动群 白名单", debounce_seconds: "碎发 等待",
  image_api_key: "生图密钥", auto_collect_stickers: "偷图 自动收集", quiet_hours: "免打扰 睡眠",
};

interface Field { key: string; label?: string; hint?: string; planned?: boolean }
interface Group<T> { id: string; title: string; items: T[] }

export function matches<T extends Field>(id: ModuleId, group: Group<T>, field: T, query: string) {
  if (field.planned) return false;
  const text = [catalog[id].title, id, group.title, groupTitle(group), topic(group.id, field.key),
    field.key, field.label, field.hint, synonyms[field.key]].join(" ").toLowerCase();
  return query.trim().toLowerCase().split(/\s+/).every(word => text.includes(word));
}

export function commonKeys<T extends Field>(id: ModuleId, groups: Group<T>[]) {
  const items = groups.flatMap(g => g.items).filter(f => !f.planned);
  const keys = items.filter(f => catalog[id].common.includes(f.key)).map(f => f.key);
  return new Set(keys.length ? keys : items.slice(0, 8).map(f => f.key));
}
