import type { CapabilitiesPayload, SlotsPayload, SlotSnapshot } from "@/types/sdk";
import type { CoreBackup, SlotSelections } from "../views/core/coreBackup";
import { mockOperations } from "./mockOperations.ts";

const mockSlotsState: SlotSnapshot[] = [
  {
    slot_id: "chat.decider",
    title: "参与决策器",
    description: "决定机器人是否参与当前群聊回合（默认使用内置 Jev / LLM 决策）。",
    owner: "chat_dynamics",
    mode: "single",
    active: "builtin",
    candidates: [
      {
        provider_id: "builtin",
        plugin_id: "chat_dynamics",
        label: "内置 Jev / LLM 参与决策器",
        description: "确定性 Jev 启发式规则，支持切换 LLM 仲裁。",
        is_builtin: true,
        healthy: true,
        circuit_open: false,
        error_count: 0,
        last_error: "",
      },
      {
        provider_id: "sample_ext:custom_decider",
        plugin_id: "sample_ext",
        label: "示例启发式决策器（第三方）",
        description: "通过 SDK v2 注册的显式可选演示实现。",
        is_builtin: false,
        healthy: false,
        circuit_open: true,
        error_count: 3,
        last_error: "TimeoutError: 外部评分器超过 10.0 秒未响应（已自动回退至内置实现）",
      },
    ],
  },
  {
    slot_id: "chat.pacer",
    title: "回复节奏器",
    description: "控制自然分段切分与多气泡发送间隔节奏。",
    owner: "chat_dynamics",
    mode: "single",
    active: "builtin",
    candidates: [
      {
        provider_id: "builtin",
        plugin_id: "chat_dynamics",
        label: "内置自然节奏发送器",
        description: "自适应语义分段与拟人输入停顿。",
        is_builtin: true,
        healthy: true,
        circuit_open: false,
        error_count: 0,
        last_error: "",
      },
    ],
  },
  {
    slot_id: "memory.retriever",
    title: "记忆检索器",
    description: "从统一 UMO 记忆库中混合召回相关证据与事实。",
    owner: "dynamics_memory",
    mode: "single",
    active: "builtin",
    candidates: [
      {
        provider_id: "builtin",
        plugin_id: "dynamics_memory",
        label: "内置 FTS5 + 向量混合检索器",
        description: "SQLite FTS5 BM25 与可选向量召回融合。",
        is_builtin: true,
        healthy: true,
        circuit_open: false,
        error_count: 0,
        last_error: "",
      },
    ],
  },
  {
    slot_id: "memory.reranker",
    title: "记忆重排器",
    description: "在注入回复上下文前对召回候选进行重排。",
    owner: "dynamics_memory",
    mode: "single",
    active: "builtin",
    candidates: [
      {
        provider_id: "builtin",
        plugin_id: "dynamics_memory",
        label: "内置网关重排器",
        description: "通过核心 LLMGateway 调用重排接口并带启发式回退。",
        is_builtin: true,
        healthy: true,
        circuit_open: false,
        error_count: 0,
        last_error: "",
      },
    ],
  },
  {
    slot_id: "world.horizon_source",
    title: "视野订阅源",
    description: "可叠加多选的自主空闲阅读信息源适配器。",
    owner: "dynamics_world",
    mode: "multi",
    active: ["builtin:rss", "builtin:bilibili", "builtin:ebook", "builtin:clippings"],
    candidates: [
      {
        provider_id: "builtin:rss",
        plugin_id: "dynamics_world",
        label: "RSS / Atom 订阅",
        description: "内置 RSS 与 Atom 资讯源阅读器。",
        is_builtin: true,
        healthy: true,
        circuit_open: false,
        error_count: 0,
        last_error: "",
      },
      {
        provider_id: "builtin:bilibili",
        plugin_id: "dynamics_world",
        label: "Bilibili 关注动态",
        description: "追踪关注的 UP 主视频与字幕弹幕摘要。",
        is_builtin: true,
        healthy: true,
        circuit_open: false,
        error_count: 0,
        last_error: "",
      },
      {
        provider_id: "builtin:ebook",
        plugin_id: "dynamics_world",
        label: "电子书与连载",
        description: "本地 .txt / .epub 逐章连续深读。",
        is_builtin: true,
        healthy: true,
        circuit_open: false,
        error_count: 0,
        last_error: "",
      },
      {
        provider_id: "builtin:clippings",
        plugin_id: "dynamics_world",
        label: "网页剪报与摘录",
        description: "手动投喂的文章、链接与文字片段。",
        is_builtin: true,
        healthy: true,
        circuit_open: false,
        error_count: 0,
        last_error: "",
      },
      {
        provider_id: "sample_ext:hn_feed",
        plugin_id: "sample_ext",
        label: "Hacker News 精选（第三方）",
        description: "需手动勾选启用的社区信息源。",
        is_builtin: false,
        healthy: true,
        circuit_open: false,
        error_count: 0,
        last_error: "",
      },
    ],
  },
  {
    slot_id: "visual.image_backend",
    title: "图像生成后端",
    description: "多模态生图与图像编辑服务提供方。",
    owner: "visual_media",
    mode: "single",
    active: "builtin",
    candidates: [
      {
        provider_id: "builtin",
        plugin_id: "visual_media",
        label: "内置多模态生图后端",
        description: "基于有界异步队列的图像生成与编辑服务。",
        is_builtin: true,
        healthy: true,
        circuit_open: false,
        error_count: 0,
        last_error: "",
      },
    ],
  },
];

export const MOCK_CAPABILITIES: CapabilitiesPayload = {
  sdk_version: "2.0",
  plugins: [
    {
      plugin_id: "chat_dynamics",
      version: "2.6.3",
      title: "群间核心 · Chat Dynamics",
      description: "群聊对话调度、碎发聚合、SDK v2 枢纽与统一管理面板",
      official: true,
      api_prefix: "/api/dynamics/core",
      healthy: true,
      slots_provided: ["chat.decider:builtin", "chat.pacer:builtin"],
    },
    {
      plugin_id: "dynamics_memory",
      version: "2.6.3",
      title: "群间记忆 · Dynamics Memory",
      description: "统一证据库、混合召回、社交学习审核与群聊纪事",
      official: true,
      api_prefix: "/api/dynamics/memory",
      healthy: true,
      slots_provided: ["memory.retriever:builtin", "memory.reranker:builtin"],
    },
    {
      plugin_id: "dynamics_world",
      version: "2.6.3",
      title: "群间世界 · Dynamics World",
      description: "统一角色时钟与叙事、现实地理/POI、世界书、生活随手拍及视野深读",
      official: true,
      api_prefix: "/api/dynamics/world",
      healthy: true,
      slots_provided: [
        "world.horizon_source:builtin:rss",
        "world.horizon_source:builtin:bilibili",
        "world.horizon_source:builtin:ebook",
        "world.horizon_source:builtin:clippings",
      ],
    },
    {
      plugin_id: "visual_media",
      version: "2.6.3",
      title: "视觉工坊 · Visual Media",
      description: "表情包库、统一智能切图、角色参考图与多模态生图编辑",
      official: true,
      api_prefix: "/api/dynamics/visual",
      healthy: true,
      slots_provided: ["visual.image_backend:builtin"],
    },
    {
      plugin_id: "steam_monitor",
      version: "2.6.3",
      title: "Steam 监控 · Steam Monitor",
      description: "群友 Steam 在线游玩监控、防抖播报、成就动态、时长排行与卡片渲染",
      official: true,
      api_prefix: "/api/dynamics/steam",
      healthy: true,
      slots_provided: [],
    },
    {
      plugin_id: "game_wiki",
      version: "2.6.3",
      title: "游戏百科 · Game Wiki",
      description: "统一查询 11 款内置游戏 Wiki（BWIKI / PRTS / wiki.gg / Liquipedia / Spire Codex）与本地 SQLite 缓存",
      official: true,
      api_prefix: "/api/dynamics/wiki",
      healthy: true,
      slots_provided: [],
    },
    {
      plugin_id: "sample_ext",
      version: "1.0.0",
      title: "示例第三方扩展",
      description: "离线预览演示：零前端代码声明式 Schema 标签页",
      official: false,
      api_prefix: "/api/dynamics/ext/sample_ext",
      healthy: true,
      slots_provided: ["chat.decider:sample_ext:custom_decider", "world.horizon_source:sample_ext:hn_feed"],
    },
  ],
  tabs: [
    {
      tab_id: "core",
      plugin_id: "chat_dynamics",
      title: "群间核心",
      kind: "official",
      icon: "activity",
      order: 10,
      api_prefix: "/api/dynamics/core",
      schema: null,
      iframe_url: "",
      static_mounts: {},
    },
    {
      tab_id: "memory",
      plugin_id: "dynamics_memory",
      title: "群间记忆",
      kind: "official",
      icon: "brain",
      order: 20,
      api_prefix: "/api/dynamics/memory",
      schema: null,
      iframe_url: "",
      static_mounts: {},
    },
    {
      tab_id: "world",
      plugin_id: "dynamics_world",
      title: "群间世界",
      kind: "official",
      icon: "globe",
      order: 30,
      api_prefix: "/api/dynamics/world",
      schema: null,
      iframe_url: "",
      static_mounts: {},
    },
    {
      tab_id: "visual",
      plugin_id: "visual_media",
      title: "视觉工坊",
      kind: "official",
      icon: "image",
      order: 40,
      api_prefix: "/api/dynamics/visual",
      schema: null,
      iframe_url: "",
      static_mounts: {},
    },
    {
      tab_id: "steam",
      plugin_id: "steam_monitor",
      title: "Steam 监控",
      kind: "official",
      icon: "gamepad",
      order: 50,
      api_prefix: "/api/dynamics/steam",
      schema: null,
      iframe_url: "",
      static_mounts: {},
    },
    {
      tab_id: "game_wiki",
      plugin_id: "game_wiki",
      title: "游戏百科",
      kind: "schema",
      icon: "book",
      order: 55,
      api_prefix: "/api/dynamics/wiki",
      schema: {
        version: "1",
        title: "游戏百科 · Game Wiki",
        description: "添加游戏和 Wiki 地址，管理内置来源与本地缓存。",
        sections: [
          {
            id: "overview",
            type: "cards",
            title: "运行概览",
            endpoint: "/api/dynamics/wiki/overview",
            fields: [
              { key: "game_count", label: "已接入游戏", unit: "款" },
              { key: "source_count", label: "数据源总数", unit: "个" },
              { key: "active_entries", label: "有效缓存条目", unit: "条" },
              { key: "total_hits", label: "累计缓存命中", unit: "次" },
              { key: "size_kb", label: "缓存占用", unit: "KB" },
            ],
          },
          {
            id: "games",
            type: "table",
            title: "已接入游戏与 Wiki 源",
            endpoint: "/api/dynamics/wiki/sources",
            items_key: "items",
            columns: [
              { key: "game_id", label: "游戏 ID" },
              { key: "name", label: "游戏名称" },
              { key: "steam_appid", label: "Steam AppID" },
              { key: "aliases_text", label: "识别别名" },
              { key: "sources_text", label: "数据源链路" },
              { key: "cache_entries", label: "缓存条目" },
            ],
          },
          {
            id: "settings",
            type: "form",
            title: "检索与缓存参数",
            endpoint: "/api/dynamics/wiki/config",
            submit_method: "POST",
            fields: [
              { name: "default_max_chars", label: "单页正文上限（字符）", type: "number", default: 6000 },
              { name: "page_cache_ttl_hours", label: "正文缓存 TTL（小时）", type: "number", default: 24 },
              { name: "search_cache_ttl_hours", label: "搜索缓存 TTL（小时）", type: "number", default: 6 },
              { name: "codex_cache_ttl_hours", label: "Spire Codex 缓存 TTL（小时）", type: "number", default: 12 },
              { name: "enable_builtin_games", label: "启用内置游戏目录", type: "boolean", default: true },
              { name: "enable_english_fallback", label: "中文无匹配时自动回退英文 Wiki", type: "boolean", default: true },
              { name: "enable_esports_liquipedia", label: "启用 Liquipedia 电竞源（CS / 无畏契约）", type: "boolean", default: true },
              { name: "proxy_url", label: "可选 HTTP 代理地址（留空直连）", type: "text", placeholder: "http://127.0.0.1:7890" },
              { name: "max_query_variants", label: "最多检索词数（含首选词）", type: "number", default: 3 },
              { name: "custom_wikis_json", label: "自定义扩展 MediaWiki JSON", type: "textarea", default: "[]" },
            ],
          },
          {
            id: "actions",
            type: "actions",
            title: "缓存维护",
            buttons: [
              { label: "清理过期缓存", method: "POST", endpoint: "/api/dynamics/wiki/cache/prune", variant: "default" },
              {
                label: "清空全部 Wiki 缓存",
                method: "POST",
                endpoint: "/api/dynamics/wiki/cache/clear",
                variant: "danger",
                confirm: "确认清空所有已缓存的 Wiki 搜索结果、条目正文与 Spire Codex 图鉴吗？",
              },
            ],
          },
        ],
      },
      iframe_url: "",
      static_mounts: {},
    },
    {
      tab_id: "sample_ext",
      plugin_id: "sample_ext",
      title: "示例扩展",
      kind: "schema",
      icon: "puzzle",
      order: 200,
      api_prefix: "/api/dynamics/ext/sample_ext",
      schema: {
        version: "1",
        title: "示例第三方扩展",
        description: "直接由 JSON Schema 声明式渲染，第三方插件无需编写任何前端代码。",
        sections: [
          {
            id: "metrics",
            type: "cards",
            title: "实时指标",
            endpoint: "/api/dynamics/ext/sample_ext/status",
            fields: [
              { key: "items_count", label: "已索引条目" },
              { key: "status", label: "运行状态" },
              { key: "last_sync", label: "上次同步" },
            ],
          },
          {
            id: "items",
            type: "table",
            title: "最近条目",
            endpoint: "/api/dynamics/ext/sample_ext/items",
            items_key: "items",
            columns: [
              { key: "id", label: "编号" },
              { key: "title", label: "标题" },
              { key: "score", label: "评分" },
            ],
          },
          {
            id: "config",
            type: "form",
            title: "扩展配置",
            endpoint: "/api/dynamics/ext/sample_ext/config",
            submit_method: "POST",
            fields: [
              { name: "enabled", label: "启用评分器", type: "boolean", default: true },
              {
                name: "mode",
                label: "评分模式",
                type: "select",
                default: "balanced",
                options: [
                  { label: "快速", value: "fast" },
                  { label: "均衡", value: "balanced" },
                  { label: "精准", value: "accurate" },
                ],
              },
              { name: "threshold", label: "置信度阈值", type: "number", default: 0.65 },
            ],
          },
          {
            id: "actions",
            type: "actions",
            title: "快捷操作",
            buttons: [
              { label: "立即同步", method: "POST", endpoint: "/api/dynamics/ext/sample_ext/sync", variant: "primary" },
              { label: "清空缓存", method: "POST", endpoint: "/api/dynamics/ext/sample_ext/clear", variant: "danger" },
            ],
          },
        ],
      },
      iframe_url: "",
      static_mounts: {},
    },
  ],
  static_mounts: {},
};

const mockCoreConfig: Record<string, unknown> = {
  enable: true,
  shadow_mode: false,
  takeover_all: false,
  private_chat_enabled: false,
  presence_knob: "sensible",
  participation_backend: "jev",
  routing_backend: "rerank",
  debounce_seconds: 2.5,
  max_concurrent_agents: 2,
};
let mockProfiles: Record<string, unknown> = {};
const mockSelections: SlotSelections = {};

function mockCoreBackup() {
  return structuredClone({
    version: "2.0", exported_at: Date.now() / 1000,
    config: mockCoreConfig, group_profiles: mockProfiles, slot_selections: mockSelections,
  });
}

const mockDecisionNow = Math.floor(Date.now() / 1000);
const mockDecisionSnapshots: Array<Record<string, unknown>> = [
  {
    decision_id: 501,
    umo: "qq:group:10086",
    msg_id: "m_501",
    user_id: "u_alice",
    sender_name: "Alice",
    trigger_text: "我说的是二代，一代是小林玩的",
    reply_to_id: "m_500",
    reply_to_sender_id: "bot",
    reply_to_sender_name: "Bot",
    reply_to_text: "你上次不是在玩杀戮尖塔一吗？",
    explicit_mention: false,
    explicit_reply_to_bot: true,
    mentioned_ids: [],
    history_window: [
      { id: "m_498", user_id: "u_lin", sender_name: "小林", text: "尖塔一代铁甲战士刚通A20", is_bot: false },
      { id: "m_499", user_id: "u_alice", sender_name: "Alice", text: "我昨晚终于把亡灵契约师打通了", is_bot: false },
      { id: "m_500", user_id: "bot", sender_name: "Bot", text: "你上次不是在玩杀戮尖塔一吗？", is_bot: true },
      { id: "m_501", user_id: "u_alice", sender_name: "Alice", text: "我说的是二代，一代是小林玩的", is_bot: false },
    ],
    vibe_mode: "fast_banter",
    mpm: 7.8,
    plugin_decision_blocks: {
      memory_signals: { familiarity: "high", timing_miss_rate: 0.08 },
      steam_playing: { active_count: 1, games: ["Slay the Spire 2"] },
    },
    decision_json: {
      should_reply: true,
      action: "reply",
      join_probability: 0.94,
      reason: "直接引用机器人回复并纠正记忆，高意愿接话",
      backend: "jev",
    },
    action: "reply",
    label: "good_reply",
    label_note: "正确触发回复并纠错",
    labeled_at: mockDecisionNow - 300,
    created_at: mockDecisionNow - 600,
  },
  {
    decision_id: 502,
    umo: "qq:group:10086",
    msg_id: "m_502",
    user_id: "u_bob",
    sender_name: "Bob",
    trigger_text: "你这把狙怎么空了哈哈哈",
    reply_to_id: "m_501b",
    reply_to_sender_id: "u_carol",
    reply_to_sender_name: "Carol",
    reply_to_text: "刚刚 CS2 残局差点 1v3",
    explicit_mention: false,
    explicit_reply_to_bot: false,
    mentioned_ids: ["u_carol"],
    history_window: [
      { id: "m_501b", user_id: "u_carol", sender_name: "Carol", text: "刚刚 CS2 残局差点 1v3", is_bot: false },
      { id: "m_502", user_id: "u_bob", sender_name: "Bob", text: "你这把狙怎么空了哈哈哈", is_bot: false },
    ],
    vibe_mode: "fast_banter",
    mpm: 11.2,
    plugin_decision_blocks: {
      memory_signals: { familiarity: "medium", timing_miss_rate: 0.12 },
    },
    decision_json: {
      should_reply: false,
      action: "ignore",
      join_probability: 0.34,
      reason: "群友之间互相引用调侃，保持旁听不插嘴",
      backend: "jev",
    },
    action: "ignore",
    label: "good_silence",
    label_note: "",
    labeled_at: mockDecisionNow - 180,
    created_at: mockDecisionNow - 420,
  },
  {
    decision_id: 503,
    umo: "qq:group:20480",
    msg_id: "m_503",
    user_id: "u_carol",
    sender_name: "Carol",
    trigger_text: "周末有人一起去新开的猫咖吗？",
    reply_to_id: "",
    reply_to_sender_id: "",
    reply_to_sender_name: "",
    reply_to_text: "",
    explicit_mention: false,
    explicit_reply_to_bot: false,
    mentioned_ids: [],
    history_window: [
      { id: "m_503", user_id: "u_carol", sender_name: "Carol", text: "周末有人一起去新开的猫咖吗？", is_bot: false },
    ],
    vibe_mode: "chill_fade",
    mpm: 1.4,
    plugin_decision_blocks: {
      memory_signals: { familiarity: "high", timing_miss_rate: 0.25 },
    },
    decision_json: {
      should_reply: false,
      action: "ambient_self_skip",
      join_probability: 0.56,
      reason: "模型判断为线下约饭群内互问，返回 [SKIP] 自弃",
      backend: "llm",
    },
    action: "ambient_self_skip",
    label: "",
    label_note: "",
    labeled_at: null,
    created_at: mockDecisionNow - 120,
  },
];

// Synthetic messages belong only to the explicitly selected offline demo.
const demoThread = [
  ["小林","先把网络切到手机热点试试。","网络"],
  ["小满","周末几点出发？","出游"],
  ["阿奇","试了下还是不行。","网络","link","0"],
  ["小林","九点半，地铁口见。","出游","reply","1"],
  ["星河","新买的镜头到了。","摄影"],
  ["阿奇","路由器重启过了。","网络","self","2"],
  ["小满","我带野餐垫和水。","出游","abstain"],
  ["小林","样张发来看看？","摄影","actor","4"],
  ["星河","我发两张夜景。","摄影","agree","7"],
  ["阿奇","还是原来的问题。","网络","hint","0"],
  ["小满","明早是九点半吧？","出游","inferred_reply","3"],
  ["小林","对，地铁口见。","出游","link","10"],
] as const;
const demoUmo = "qq:group:10086";
const demoNodes = demoThread.map((line,i) => {
  const [author,text,topic,kind,ref] = line;
  const other = ref ? demoThread[Number(ref)]?.[0] : undefined;
  const self = kind==="self", peer = kind==="link" || kind==="actor";
  return { msg_id: "demo-"+i, user_id: author, sender_name: author, text, topic_id: topic,
    timestamp: mockDecisionNow-108+i*8,
    reply_to_id: kind==="reply" ? "demo-"+ref : "",
    recipient: { kind: self?"self":other?"single":"unknown",
      source: self?"threadlm_self":peer?"threadlm":kind==="reply"?"quote":other?"combined":"insufficient",
      to: other && !self ? [other] : [], confidence: peer?0.7:other&&!self?0.81:0 },
  };
});
demoNodes.forEach((node,i) => {
  const kind = demoThread[i]?.[3], ref = demoThread[i]?.[4];
  const local = kind && kind!=="reply" && kind!=="inferred_reply";
  const related = kind==="link" || kind==="self" || kind==="hint";
  const graph = {
    version:1, stage:kind==="hint"?"threadlm_hint":"rules", hint:kind==="hint"?node.topic_id:"",
    recipient:{...node.recipient,evidence:related?["demo-"+ref]:[]},
    threadlm:local?{version:"0.6.0rc4",status:kind==="hint"?"agree":kind,ms:3+i%5,
      parent:kind==="hint"?"demo-"+ref:undefined}:undefined,
  };
  mockDecisionSnapshots.unshift({ ...node, decision_id:601+i, umo:demoUmo, trigger_text:node.text, label:"",
    created_at:node.timestamp, action:"ignore", history_window:demoNodes.slice(Math.max(0,i-4),i),
    decision_json:{graph,routing:{topic_id:node.topic_id,addressee_ids:node.recipient.to,
      addressee_confidence:node.recipient.confidence,bot_is_addressee:false},action:"ignore",should_reply:false} });
});

const mockReviews = [
  {
    id: 101,
    umo: "qq:group:10086",
    domain: "learning",
    kind: "expression_trait",
    title: "在轻松讨论中频繁使用“哈哈确实”表示赞同",
    reason: "已在 4 个对话回合中观察到",
    status: "pending",
    evidence_ids: [1, 2],
  },
  {
    id: 102,
    umo: "qq:group:10086",
    domain: "memory",
    kind: "conflict",
    title: "Alice 更喜欢浅烘手冲咖啡（与旧记录“拿铁”存在冲突）",
    reason: "最新对话与历史偏好存在差异",
    status: "pending",
    evidence_ids: [1],
  },
];

const mockGameWikiConfig: Record<string, unknown> = {
  default_max_chars: 6000,
  page_cache_ttl_hours: 24,
  search_cache_ttl_hours: 6,
  codex_cache_ttl_hours: 12,
  enable_builtin_games: true,
  max_query_variants: 3,
  enable_english_fallback: true,
  enable_esports_liquipedia: true,
  proxy_url: "",
  custom_wikis_json: "[]",
};

const mockGameWikiDefaults: Record<string, unknown> = { ...mockGameWikiConfig };

const mockGameWikiGroups = [
  {
    id: "wiki_general",
    title: "百科检索与缓存",
    description: "控制游戏 Wiki 检索回退、章节输出上限与本地 SQLite 缓存时长。",
    items: [
      { key: "default_max_chars", label: "页面默认最大字数", type: "int", default: 6000, min: 1500, max: 20000, tier: "basic", hint: "单次 wiki_get_page 返回正文字符上限（保留 Infobox、数值表与完整目录）。" },
      { key: "page_cache_ttl_hours", label: "条目正文缓存（小时）", type: "int", default: 24, min: 1, max: 168, tier: "basic", hint: "Wiki 条目解析结果的 SQLite 本地缓存 TTL。" },
      { key: "search_cache_ttl_hours", label: "搜索结果缓存（小时）", type: "int", default: 6, min: 1, max: 72, tier: "basic", hint: "Wiki 搜索列表的 SQLite 缓存 TTL。" },
      { key: "codex_cache_ttl_hours", label: "Spire Codex 缓存（小时）", type: "int", default: 12, min: 1, max: 168, tier: "advanced", hint: "杀戮尖塔 2 结构化卡牌/遗物/怪物图鉴目录缓存 TTL。" },
      { key: "enable_builtin_games", label: "启用内置游戏目录", type: "bool", default: true, tier: "basic", hint: "关闭后只显示和查询你添加的游戏与 Wiki 来源。" },
      { key: "enable_english_fallback", label: "自动回退英文 Wiki", type: "bool", default: true, tier: "basic", hint: "中文主源结果不足时自动查询英文官方/社区 Wiki。" },
      { key: "enable_esports_liquipedia", label: "启用 Liquipedia 电竞源", type: "bool", default: true, tier: "basic", hint: "允许查询 CS 与无畏契约的职业战队、选手与赛事数据（内置严格频控）。" },
      { key: "proxy_url", label: "HTTP 代理地址", type: "string", default: "", tier: "advanced", hint: "可选代理（如 http://127.0.0.1:7890），留空直接连接。" },
      { key: "max_query_variants", label: "最多检索词数（含首选词）", type: "int", default: 3, min: 1, max: 5, tier: "advanced", hint: "含首选词在内的检索词上限，命中后停止改写。" },
      { key: "custom_wikis_json", label: "自定义扩展 Wiki (JSON)", type: "text", default: "[]", tier: "advanced", hint: "按 [{id, name, aliases, sources: [{source_id, label, lang, api_url, page_base}]}] 格式扩展任意 MediaWiki。" },
    ],
  },
];

const mockSampleConfig: Record<string, unknown> = {
  enabled: true,
  mode: "balanced",
  threshold: 0.65,
};

const mockWorldMap = {
  map_type: "real",
  mode: "real",
  revision: 2,
  city: "上海",
  district: "静安区",
  home_label: "静安寺附近住处",
  name: "上海",
  center: [121.445, 31.223] as [number, number],
  latitude: 31.223,
  longitude: 121.445,
  timezone: "Asia/Shanghai",
  walking_kmh: 4.5,
  places: [
    { id: "home", name: "家里", address: "静安寺附近住处", x: 121.445, y: 31.223, kind: "home", source: "manual" },
    { id: "poi_cafe_1", name: "愚园路街角咖啡馆", address: "愚园路 288 号", x: 121.441, y: 31.221, kind: "cafe", distance_m: 420, source: "amap" },
    { id: "poi_book_1", name: "静安独立书店", address: "巨鹿路 675 号", x: 121.449, y: 31.219, kind: "bookstore", distance_m: 680, source: "amap" },
    { id: "poi_park_1", name: "静安公园", address: "南京西路 1649 号", x: 121.446, y: 31.224, kind: "park", distance_m: 310, source: "osm" },
  ],
  poi_cache_meta: {
    provider: "amap",
    updated_at: Math.floor(Date.now() / 1000) - 600,
    status: "ok",
  },
  traffic_hint: {
    summary: "周边愚园路与南京西路主干道畅通",
    updated_at: Math.floor(Date.now() / 1000) - 600,
  },
  actor_place_id: "home",
};

const mockWorldScene = {
  persona_id: "default",
  location_mode: "home" as "home" | "outing",
  current_room: "study",
  active_place_id: "home",
  active_place_name: "家里",
  rooms: {
    study: { name: "书房", items: ["手账本", "降噪耳机", "台灯"] },
    bedroom: { name: "卧室", items: ["针织毯", "床头香薰"] },
    living_room: { name: "客厅", items: ["绿植龟背竹", "手冲壶"] },
    kitchen: { name: "厨房", items: ["浅烘咖啡豆", "燕麦奶"] },
  } as Record<string, { name: string; items: string[] }>,
  carrying: ["雨伞", "蓝牙耳机"],
  active_action: null as Record<string, unknown> | null,
};

const mockWorldEcology = {
  persona_id: "default",
  enabled: false,
  revision: 1,
  flowerbed: { stage: "含苞", progress: 65, bloom_count: 2, species: ["迷迭香", "洋甘菊"] },
  veg_patch: { stage: "长叶", progress: 45, harvest_count: 1, crops: ["小番茄", "罗勒"] },
  pantry: { 咖啡豆: 2, 燕麦奶: 1, 罗勒叶: 3 } as Record<string, number>,
  recent_meals: [
    { id: "m_1", title: "热美式与可颂", kind: "tea", ingredients: ["咖啡豆"], at: Math.floor(Date.now() / 1000) - 3600, status: "已享用" },
  ],
};

const mockWorldResidents = {
  persona_id: "default",
  residents: [
    {
      id: "res_1",
      resident_id: "res_1",
      name: "林澈",
      relation: "朋友",
      last_met_at: Math.floor(Date.now() / 1000) - 18000,
      enabled: true,
      profile: { description: "在静安做平面设计的老朋友，常约在愚园路喝手冲。", personality: "健谈、随和" },
    },
    {
      id: "res_2",
      resident_id: "res_2",
      name: "周岚",
      relation: "同事",
      last_met_at: Math.floor(Date.now() / 1000) - 54000,
      enabled: true,
      profile: { description: "同项目组的架构师，偶尔一起下楼买咖啡。", personality: "干练、冷幽默" },
    },
  ],
  invitations: [
    {
      id: "inv_1",
      invitation_id: "inv_1",
      host: "default",
      guest: "林澈",
      place_id: "愚园路街角咖啡馆",
      scheduled_at: "周末下午 15:00",
      status: "accepted",
      reason: "试喝新到的埃塞水洗豆",
    },
  ],
  recent_encounters: [
    { summary: "下午在愚园路街角咖啡馆偶遇朋友林澈，顺便聊了会儿展览。", at: Math.floor(Date.now() / 1000) - 18000 },
  ],
};

const mockWorldKeepsakes = {
  persona_id: "default",
  items: [
    {
      id: "ks_1",
      title: "浅蓝保温杯",
      kind: "gift",
      sender: "Alice",
      summary: "群里聊到降温时 Alice 寄来的保温杯，装热拿铁刚好。",
      color: "#3b82f6",
      placed_at: Math.floor(Date.now() / 1000) - 14400,
    },
    {
      id: "ks_2",
      title: "手绘银杏书签",
      kind: "memento",
      sender: "Bob",
      summary: "秋天在巨鹿路书店买书时附赠的小书签。",
      color: "#d97706",
      placed_at: Math.floor(Date.now() / 1000) - 86400,
    },
  ],
  archive: [
    {
      id: "ks_arc_1",
      title: "夏日明信片夹",
      kind: "memento",
      sender: "Carol",
      summary: "去年海边旅行收到的明信片，收在抽屉里。",
      color: "#059669",
      archived_at: Math.floor(Date.now() / 1000) - 172800,
    },
  ],
};

const MOCK_SNAPSHOT_IMAGE_DATA_URL =
  "data:image/svg+xml;utf8," +
  encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="480" height="320" viewBox="0 0 480 320">' +
      '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#1e4d3b"/><stop offset="100%" stop-color="#b8764a"/></linearGradient></defs>' +
      '<rect width="480" height="320" fill="url(#g)"/>' +
      '<circle cx="380" cy="78" r="34" fill="#fff0c9" opacity="0.72"/>' +
      '<rect x="34" y="210" width="412" height="76" rx="12" fill="rgba(12,24,19,0.52)"/>' +
      '<text x="54" y="242" fill="#fcfdfb" font-size="16" font-family="sans-serif">上海静安 · 微雨窗边的手冲咖啡</text>' +
      '<text x="54" y="268" fill="#d7eadf" font-size="12" font-family="monospace">renderer: visual_media (mock preview)</text>' +
      "</svg>",
  );

const mockWorldSnapshots = [
  {
    postcard_id: "snap_1",
    title: "上海·静安区 书房窗边",
    shot: "窗边雨景与热咖啡",
    renderer: "visual_media",
    mime: "image/svg+xml",
    caption: "窗外正下着细雨，手边刚冲好的热咖啡冒着微雾。",
    data_url: MOCK_SNAPSHOT_IMAGE_DATA_URL,
    created_at: Math.floor(Date.now() / 1000) - 2400,
  },
  {
    postcard_id: "snap_2",
    title: "愚园路街角咖啡馆 · 午后",
    shot: "午后街角散步",
    renderer: "text_only",
    mime: "text/plain",
    caption: "顺路绕到愚园路买了一杯燕麦拿铁，梧桐叶被小雨打湿，街口人不多。",
    data_url: "",
    data_base64: "",
    created_at: Math.floor(Date.now() / 1000) - 9600,
  },
];

const mockSteamNow = Math.floor(Date.now() / 1000);
const mockSteamDefaults = { monitor_enabled: true, achievement_enabled: true, rank_push_enabled: false };
const mockSteamGroups = new Map([["10086", { ...mockSteamDefaults, group_id: "10086" }]]);
const mockSteamPlayers = [
  { steam_id: "76561198000000001", display_name: "林深", qq_id: "10001", groups: ["10086"],
    status_known: true, is_online: true, is_playing: true, current_game_id: "1245620", current_game_name: "ELDEN RING" },
  { steam_id: "76561198000000002", display_name: "阿木", qq_id: "10002", groups: ["10086"],
    status_known: true, is_online: true, is_playing: false },
];

export function handleMockRequest(method: string, path: string, body?: unknown): unknown {
  const cleanPath = path.split("?")[0];
  const m = method.toUpperCase();

  if (cleanPath === "/api/dynamics/capabilities" && m === "GET") {
    return structuredClone(MOCK_CAPABILITIES);
  }
  if (cleanPath === "/api/dynamics/slots" && m === "GET") {
    const payload: SlotsPayload = { sdk_version: "2.0", slots: structuredClone(mockSlotsState) };
    return payload;
  }
  if (cleanPath === "/api/dynamics/slots" && m === "POST") {
    const req = (body ?? {}) as { slot_id?: string; active?: string | string[] };
    const slot = mockSlotsState.find((s) => s.slot_id === req.slot_id);
    if (!slot) throw new Error(`未知策略槽位：${req.slot_id}`);
    slot.active = req.active as string | string[];
    mockSelections[slot.slot_id] = structuredClone(slot.active);
    for (const c of slot.candidates) {
      const sel = Array.isArray(slot.active) ? slot.active.includes(c.provider_id) : slot.active === c.provider_id;
      if (sel) {
        c.circuit_open = false;
        c.error_count = 0;
        c.healthy = true;
        c.last_error = "";
      }
    }
    return { sdk_version: "2.0", slot: structuredClone(slot) };
  }

  const ops = mockOperations(m, path, body);
  if (ops !== undefined) return ops;
  // Core
  if (cleanPath === "/api/dynamics/core/overview") {
    return {
      ...mockCoreConfig,
      threadlm:{version:"0.6.0rc4",enabled:true,loaded:true,lookback:32,seconds:900},
      uptime_seconds: 14820,
      active_sessions: 2,
      active_debounce_slots: 1,
      budget: { in_flight: 1, max_concurrency: Number(mockCoreConfig.max_concurrent_agents ?? 2) },
      gateway: { bg_queue_size: 2 },
    };
  }
  if (cleanPath === "/api/dynamics/core/sessions") {
    return {
      total: 2,
      items: [
        {
          umo: "qq:group:10086",
          vibe_mode: "fast_banter",
          mpm: 8.4,
          cooldown_remaining: 0,
          turn_count: 42,
          reply_count: 11,
          last_decision: { should_reply: true, action: "reply", reason: "高相关性话题接话", join_probability: 0.82 },
        },
        {
          umo: "qq:group:20480",
          vibe_mode: "chill_fade",
          mpm: 1.2,
          cooldown_remaining: 0,
          turn_count: 15,
          reply_count: 3,
          last_decision: { should_reply: false, action: "ignore", reason: "低价值闲聊旁听", join_probability: 0.18 },
        },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/core/graph") {
    const umo = new URLSearchParams(path.split("?")[1] || "").get("umo") || "";
    if (umo!==demoUmo) return {umo,nodes:[],edges:[],topics:[]};
    return structuredClone({umo,nodes:demoNodes,topics:[],edges:[
      {source:"demo-1",target:"demo-3",kind:"reply"},
      {source:"demo-3",target:"demo-10",kind:"inferred_reply"},
    ]});
  }
  if (cleanPath === "/api/dynamics/core/graph-review/stats") return {reviewed:0,uncertain:0};
  if (cleanPath === "/api/dynamics/core/decisions") {
    const params = new URLSearchParams(path.split("?")[1] || "");
    const samples = mockDecisionSnapshots.filter(s =>
      (!params.get("umo") || params.get("umo") === s.umo) && (!params.get("action") || params.get("action") === s.action));
    const replied = samples.filter(s => s.action==="reply").length;
    return {
      total: samples.length,
      items: samples.map((s) => {
        const dj = (s.decision_json ?? {}) as Record<string, unknown>;
        return {
          id: s.decision_id,
          umo: s.umo,
          should_reply: Boolean(dj.should_reply),
          action: s.action,
          reason: dj.reason || s.action,
          backend: dj.backend || "jev",
          confidence: dj.join_probability ?? 0.5,
          join_probability: dj.join_probability ?? 0.5,
          created_at: s.created_at,
          text_preview: s.trigger_text,
        };
      }),
      summary: {
        total: samples.length,
        replied,
        ignored: samples.length-replied,
        reply_rate: samples.length ? replied/samples.length : 0,
      },
    };
  }
  if (cleanPath === "/api/dynamics/core/decision-snapshots") {
    const qs = new URLSearchParams(path.includes("?") ? path.split("?")[1] : "");
    const umoF = qs.get("umo") || "";
    const actF = qs.get("action") || "";
    const lblF = qs.get("label") || "";
    const filtered = mockDecisionSnapshots.filter((s) => {
      if (umoF && s.umo !== umoF) return false;
      if (actF && s.action !== actF) return false;
      if (lblF === "unlabeled" && s.label) return false;
      if (lblF && lblF !== "unlabeled" && s.label !== lblF) return false;
      return true;
    });
    const labelCounts: Record<string, number> = {};
    for (const s of mockDecisionSnapshots) {
      const k = String(s.label || "");
      if (k) labelCounts[k] = (labelCounts[k] || 0) + 1;
    }
    return {
      items: structuredClone(filtered),
      total: filtered.length,
      label_counts: labelCounts,
      allowed_labels: ["should_have_replied", "wrong_target", "should_not_reply", "good_reply", "good_silence"],
    };
  }
  if (cleanPath === "/api/dynamics/core/decision-snapshot") {
    const qs = new URLSearchParams(path.includes("?") ? path.split("?")[1] : "");
    const did = Number(qs.get("decision_id") || 0);
    const found = mockDecisionSnapshots.find((s) => Number(s.decision_id) === did) ?? mockDecisionSnapshots[0];
    return { snapshot: structuredClone(found) };
  }
  if (cleanPath === "/api/dynamics/core/decision-snapshots/label" && m === "POST") {
    const b = (body ?? {}) as { decision_id?: number; label?: string; label_note?: string };
    const found = mockDecisionSnapshots.find((s) => Number(s.decision_id) === Number(b.decision_id));
    if (!found) throw new Error(`未找到决策快照 #${b.decision_id}`);
    found.label = String(b.label ?? "");
    found.label_note = String(b.label_note ?? "");
    found.labeled_at = found.label ? Math.floor(Date.now() / 1000) : null;
    return { ok: true, snapshot: structuredClone(found) };
  }
  if (cleanPath === "/api/dynamics/core/decision-snapshots/export") {
    return {
      items: structuredClone(mockDecisionSnapshots),
      total: mockDecisionSnapshots.length,
      exported_at: Math.floor(Date.now() / 1000),
    };
  }
  if (cleanPath === "/api/dynamics/core/replay" && m === "POST") {
    const b = (body ?? {}) as Record<string, unknown>;
    const snap = b.decision_id != null
      ? mockDecisionSnapshots.find((s) => Number(s.decision_id) === Number(b.decision_id))
      : undefined;
    const baseDj = (snap?.decision_json ?? {}) as Record<string, unknown>;
    const baseShouldReply = snap ? Boolean(baseDj.should_reply) : Boolean(b.explicit_mention || b.explicit_reply_to_bot);
    const baseProb = snap ? Number(baseDj.join_probability ?? 0.45) : baseShouldReply ? 0.88 : 0.35;
    const baseAction = snap ? String(snap.action) : baseShouldReply ? "reply" : "ignore";

    const overrides: Record<string, unknown> = {};
    for (const k of [
      "override_reply_to_sender_id",
      "override_reply_to_sender_name",
      "override_reply_to_text",
      "override_explicit_reply_to_bot",
      "override_explicit_mention",
      "override_vibe_mode",
    ]) {
      if (k in b) overrides[k] = b[k];
    }

    const effReplyToBot = "override_explicit_reply_to_bot" in b
      ? Boolean(b.override_explicit_reply_to_bot)
      : snap
        ? Boolean(snap.explicit_reply_to_bot)
        : Boolean(b.explicit_reply_to_bot);
    const effMention = "override_explicit_mention" in b
      ? Boolean(b.override_explicit_mention)
      : snap
        ? Boolean(snap.explicit_mention)
        : Boolean(b.explicit_mention);
    const draftShouldReply = effReplyToBot || effMention || (b.draft_config && (b.draft_config as Record<string, unknown>).presence_knob === "lively");
    const draftProb = effReplyToBot || effMention ? 0.93 : draftShouldReply ? 0.72 : 0.24;
    const draftAction = draftShouldReply ? "reply" : "ignore";
    return {
      input: {
        text: snap?.trigger_text ?? b.text ?? "",
        umo: snap?.umo ?? b.umo ?? "qq:group:10086",
        vibe_mode: b.override_vibe_mode ?? snap?.vibe_mode ?? b.vibe_mode ?? "chill_fade",
        explicit_mention: effMention,
        explicit_reply_to_bot: effReplyToBot,
      },
      snapshot: snap ? structuredClone(snap) : undefined,
      counterfactual_overrides: overrides,
      current: {
        decision: {
          should_reply: baseShouldReply,
          action: baseAction,
          join_probability: baseProb,
          reason: String(baseDj.reason ?? "基准历史决策"),
        },
        debounce_ms: 2500,
        timeline: baseShouldReply ? [{ text: "收到，记下啦！", delay_ms: 620, typing_ms: 480 }] : [],
        total_ms: baseShouldReply ? 3120 : 2500,
      },
      draft: {
        decision: {
          should_reply: Boolean(draftShouldReply),
          action: draftAction,
          join_probability: draftProb,
          reason: Object.keys(overrides).length
            ? `反事实覆写 (${Object.keys(overrides).join(", ")}) 推演结果`
            : "草稿参数推演结果",
        },
        debounce_ms: 1500,
        timeline: draftShouldReply ? [{ text: "好呀，原来你说的是二代，我把记忆改过来啦~", delay_ms: 540, typing_ms: 680 }] : [],
        total_ms: draftShouldReply ? 2040 : 1500,
      },
      changed: baseShouldReply !== Boolean(draftShouldReply) || baseAction !== draftAction,
    };
  }
  if (cleanPath === "/api/dynamics/core/config/export" && m === "GET") return mockCoreBackup();
  if (cleanPath === "/api/dynamics/core/config/import" && m === "POST") {
    const backup = body as CoreBackup;
    const updates = Object.entries(backup.slot_selections ?? {}).map(([id, desired]) => {
      const slot = mockSlotsState.find(item => item.slot_id === id);
      if (!slot || slot.mode !== (Array.isArray(desired) ? "multi" : "single")) throw Error("无效的策略选择");
      return { slot, desired };
    });
    for (const { slot, desired } of updates) {
      const available = (id: string) => slot.candidates.some(item => item.provider_id === id);
      mockSelections[slot.slot_id] = structuredClone(desired);
      if (Array.isArray(desired)) slot.active = desired.filter(available);
      else if (desired === "builtin" || available(desired)) slot.active = desired;
    }
    if (backup.config) Object.assign(mockCoreConfig, structuredClone(backup.config));
    if (backup.group_profiles) mockProfiles = structuredClone(backup.group_profiles);
    return { ok: true, ...mockCoreBackup() };
  }
  if (cleanPath === "/api/dynamics/core/group_profiles" && m === "GET") {
    return { profiles: structuredClone(mockProfiles) };
  }
  if (cleanPath === "/api/dynamics/core/config") {
    if (m === "POST") {
      const b = (body as { config?: Record<string, unknown> }) ?? {};
      Object.assign(mockCoreConfig, b.config ?? b);
    }
    return { config: { ...mockCoreConfig } };
  }
  if (cleanPath === "/api/dynamics/core/commands") {
    return {
      commands: [
        { command: "/群间", plugin_id: "chat_dynamics", permission: "member", usage: "/群间 [自检|帮助]", description: "查看群间生态状态卡与健康诊断" },
        { command: "/dynamics", plugin_id: "chat_dynamics", permission: "admin", usage: "/dynamics status|why|on|off|presence|shadow|cool|uncool|reset", description: "群聊调度管理与排障透镜" },
        { command: "/记忆", plugin_id: "dynamics_memory", permission: "member", usage: "/记忆", description: "查看本群长期记忆与召回状态" },
        { command: "/关系图", plugin_id: "dynamics_memory", permission: "member", usage: "/关系图", description: "渲染本群成员 2D QQ 头像社交关系图" },
        { command: "/世界手账", plugin_id: "dynamics_world", permission: "member", usage: "/世界手账", description: "查看角色时钟、今日日程与近期手账" },
        { command: "/找表情", plugin_id: "visual_media", permission: "member", usage: "/找表情 <关键词>", description: "按语义与标签搜索并发送本地表情包" },
        { command: "/steam", plugin_id: "steam_monitor", permission: "member", usage: "/steam 绑定|解绑|列表|状态|排行|设置|帮助", description: "Steam 群成员游玩监控、绑定与时长排行" },
        { command: "/wiki", plugin_id: "game_wiki", permission: "member", usage: "/wiki <游戏|列表> [关键词]", description: "检索游戏百科，例如 /wiki 鸭科夫 地窖钥匙" },
      ],
      llm_tools: [
        { name: "inspect_recent_images", plugin_id: "chat_dynamics", description: "按需回看并分析群聊近期消息中的图片内容" },
        { name: "memory_recall", plugin_id: "dynamics_memory", description: "混合检索本群长期记忆与证据溯源" },
        { name: "get_dynamics_world_state", plugin_id: "dynamics_world", description: "读取角色当前时钟、心情、天气、位置与日程" },
        { name: "visual_send_sticker", plugin_id: "visual_media", description: "按 ID 附带发送指定表情包" },
        { name: "query_steam_playing", plugin_id: "steam_monitor", description: "查询本群已绑定 Steam 玩家当前游玩状态与时长" },
        { name: "steam_search_games", plugin_id: "steam_monitor", description: "在 Steam 商店搜索游戏，返回 AppID、中文名与当前折扣价格" },
        { name: "steam_get_game_details", plugin_id: "steam_monitor", description: "查询 Steam 游戏详情：价格折扣、实时在线人数与好评率" },
        { name: "steam_get_game_news", plugin_id: "steam_monitor", description: "获取指定 Steam 游戏的最新官方更新公告与补丁日志" },
        { name: "steam_get_player_library", plugin_id: "steam_monitor", description: "查询指定群友的 Steam 近期常玩及已购游戏库时长排行" },
        { name: "steam_find_common_games", plugin_id: "steam_monitor", description: "对比多位群友 Steam 游戏库，找出共同拥有的游戏用于开黑选游" },
        { name: "wiki_list_sources", plugin_id: "game_wiki", description: "列出群间游戏百科支持的全部游戏、识别别名与数据源链路" },
        { name: "wiki_search", plugin_id: "game_wiki", description: "搜索指定游戏的官方/社区 Wiki 条目，自动中文优先并回退英文/Liquipedia" },
        { name: "wiki_get_page", plugin_id: "game_wiki", description: "读取清洗后的游戏 Wiki 正文、Infobox 属性表与章节目录" },
      ],
    };
  }

  // Memory
  if (cleanPath === "/api/dynamics/memory/stats") {
    return {
      umos: ["qq:group:10086", "qq:group:20480"],
      evidence_total: 3,
      memories_active: 12,
      reviews_pending: mockReviews.filter((r) => r.status === "pending").length,
      traits_active: 2,
      events_admitted: 6,
      culture_approved: 2,
      volumes_total: 1,
      active_retriever: "builtin",
      active_reranker: "builtin",
    };
  }
  if (cleanPath === "/api/dynamics/memory/evidence") {
    return {
      total: 3,
      items: [
        { id: 1, umo: "qq:group:10086", sender_name: "Alice", text: "周末试了浅烘手冲，柑橘调很明显。", extracted: true },
        { id: 2, umo: "qq:group:10086", sender_name: "Bob", text: "周五晚上老地方开黑，记得带耳机。", extracted: true },
        { id: 3, umo: "qq:group:20480", sender_name: "Carol", text: "刚切好一套猫猫表情包。", extracted: false },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/memory/recall") {
    const q = (body as { query?: string; umo?: string }) ?? {};
    return {
      umo: q.umo || "qq:group:10086",
      query: q.query || "",
      active_retriever: "builtin",
      active_reranker: "builtin",
      hits: [
        { memory_id: 1, content: "Alice 偏爱浅烘柑橘调手冲咖啡。", score: 0.92, bm25_score: 0.88, vector_score: 0.91, rerank_score: 0.95, atom_type: "preference", evidence_ids: [1], conflicts: [] },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/memory/reviews/signals") {
    return { items: [], waiting: 0, incoming: 0, submitted: 0, oldest: null, cursor: 0 };
  }
  if (cleanPath === "/api/dynamics/memory/reviews/board") {
    const query = new URLSearchParams(path.split("?")[1]);
    const items = mockReviews.filter(r => r.umo === query.get("umo") && r.domain === "learning" &&
      r.status === "pending" && query.get("mode") === "pending");
    const groups = items.map(r => ({ category: "expression_style", ids: [r.id], manual: false,
      evidence: r.evidence_ids.length, eligible: [] }));
    return { groups, daily: items.map(r => r.id), total: items.length, individual: 0, oldest_days: 0, cursor: 0 };
  }
  if (cleanPath === "/api/dynamics/memory/reviews") {
    const query = new URLSearchParams(path.split("?")[1]);
    const items = mockReviews.filter(r => (!query.has("umo") || r.umo === query.get("umo")) &&
      (!query.has("review_id") || String(r.id) === query.get("review_id")) &&
      (!query.has("domain") || r.domain === query.get("domain")) &&
      (!query.has("status") || query.get("status") === "all" || r.status === query.get("status")));
    return { items: structuredClone(items), total: items.length };
  }
  if (cleanPath === "/api/dynamics/memory/reviews/action") {
    const b = (body as { review_id?: number; action?: string }) ?? {};
    const target = mockReviews.find((r) => r.id === b.review_id);
    if (target) {
      target.status = b.action === "approve" ? "approved" : b.action === "rollback" ? "rolled_back" : "rejected";
    }
    return { review_id: b.review_id, status: target?.status ?? "ok" };
  }
  if (cleanPath === "/api/dynamics/memory/traits") {
    return {
      items: [
        { id: 1, umo: "qq:group:10086", category: "style", trait_key: "casual_ack", value: { phrase: "哈哈确实" }, revision: 2, status: "active" },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/memory/chronicle/volumes") {
    return {
      items: [
        { id: 1, umo: "qq:group:10086", volume_no: 12, title: "第 12 卷 · 冬日咖啡与深夜电台", style: "official", content: "围绕手冲咖啡与周末桌游展开的群聊纪事。", event_ids: [1, 2, 3] },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/memory/chronicle/biographies") {
    return {
      items: [
        { member_id: "u_alice", member_name: "Alice", tier: "小传", content: "热衷浅烘手冲与摄影。", hidden: false },
        { member_id: "u_bob", member_name: "Bob", tier: "小记", content: "深夜组队发起人。", hidden: false },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/memory/chronicle/culture") {
    return {
      items: [
        { id: 1, name: "浅烘党", kind: "meme", meaning: "偏爱花果酸质手冲咖啡的群友阵营", independent_count: 5 },
      ],
    };
  }

  // World & Horizons
  if (cleanPath === "/api/dynamics/world/overview") {
    return {
      ok: true,
      data: {
        persona_id: "default",
        personas: ["default"],
        clock: {
          persona_id: "default",
          state: "idle",
          activity_code: "reading",
          activity_label: "深度阅读",
          mood: "专注平静",
          location: mockWorldScene.location_mode === "outing" ? mockWorldScene.active_place_name : "书房",
          outfit: "针织开衫",
          summary: "在静安住处窗边整理 RSS 订阅的建筑笔记",
          timezone: mockWorldMap.timezone,
          quiet_hours: "00:00-08:00",
        },
        weather: { label: "微雨", temperature_c: 18, summary: "小雨 · 18°C" },
        map: structuredClone(mockWorldMap),
        scene: structuredClone(mockWorldScene),
        ecology_enabled: mockWorldEcology.enabled,
        snapshot_available: true,
        keepsakes_count: mockWorldKeepsakes.items.length,
        residents_count: mockWorldResidents.residents.length,
        enabled_residents_count: mockWorldResidents.residents.filter((r) => r.enabled).length,
        events: [
          { event_id: "ev_1", kind: "reading", title: "完成一段深度阅读笔记", detail: "整理了《木构声学空间》的 3 条要点。", occurred_at: Date.now() / 1000 - 1200 },
          { event_id: "ev_2", kind: "walk", title: "愚园路街角散步", detail: "在附近街区买了杯热拿铁。", occurred_at: Date.now() / 1000 - 7200 },
        ],
        static_mounts: {},
      },
    };
  }
  if (cleanPath === "/api/dynamics/world/map") {
    if (m === "POST") {
      const b = (body ?? {}) as Record<string, unknown>;
      const action = String(b.action || "");
      if (action === "configure_real" || b.mode === "real") {
        const city = String(b.city || b.name || mockWorldMap.city).trim() || mockWorldMap.city;
        mockWorldMap.city = city;
        mockWorldMap.name = city;
        if (b.timezone) mockWorldMap.timezone = String(b.timezone);
        if (b.latitude != null && Number.isFinite(Number(b.latitude))) {
          mockWorldMap.latitude = Number(b.latitude);
          mockWorldMap.center[1] = Number(b.latitude);
        }
        if (b.longitude != null && Number.isFinite(Number(b.longitude))) {
          mockWorldMap.longitude = Number(b.longitude);
          mockWorldMap.center[0] = Number(b.longitude);
        }
        mockWorldMap.poi_cache_meta.updated_at = Math.floor(Date.now() / 1000);
        mockWorldMap.poi_cache_meta.status = "ok";
      } else if (action === "refresh_pois") {
        mockWorldMap.poi_cache_meta.updated_at = Math.floor(Date.now() / 1000);
        mockWorldMap.poi_cache_meta.status = "ok";
        mockWorldMap.traffic_hint = {
          summary: `${mockWorldMap.city}周边主干道整体畅通`,
          updated_at: Math.floor(Date.now() / 1000),
        };
      } else if (action === "upsert_place") {
        const name = String(b.name || "").trim();
        if (name) {
          mockWorldMap.places.push({
            id: `place_${Date.now()}`,
            name,
            address: `${mockWorldMap.city}${mockWorldMap.district || ""}`,
            x: Number(b.x ?? mockWorldMap.center[0]),
            y: Number(b.y ?? mockWorldMap.center[1]),
            kind: String(b.kind || "landmark"),
            distance_m: 350,
            source: "manual",
          });
        }
      } else if (action === "delete_place") {
        const pid = String(b.place_id || "");
        mockWorldMap.places = mockWorldMap.places.filter((p) => p.id !== pid || p.id === "home");
      }
    }
    return { ok: true, data: structuredClone(mockWorldMap) };
  }
  if (cleanPath === "/api/dynamics/world/scene") {
    if (m === "POST") {
      const b = (body ?? {}) as Record<string, unknown>;
      const kind = String(b.kind || "");
      if (kind === "enter" && b.target) {
        mockWorldScene.location_mode = "home";
        mockWorldScene.current_room = String(b.target);
        mockWorldScene.active_place_id = "home";
        mockWorldScene.active_place_name = "家里";
      } else if (kind === "return_home") {
        mockWorldScene.location_mode = "home";
        mockWorldScene.active_place_id = "home";
        mockWorldScene.active_place_name = "家里";
      } else if (kind === "depart") {
        mockWorldScene.location_mode = "outing";
        mockWorldScene.active_place_name = String(b.target || "愚园路街角咖啡馆");
      }
    }
    return { ok: true, data: structuredClone(mockWorldScene) };
  }
  if (cleanPath === "/api/dynamics/world/residents") {
    if (m === "POST") {
      const b = (body ?? {}) as Record<string, unknown>;
      const action = String(b.action || "");
      if (action === "upsert_resident") {
        const r = (b.resident ?? b) as Record<string, unknown>;
        const rid = String(r.id || `res_${Date.now()}`);
        const existing = mockWorldResidents.residents.find((x) => x.id === rid || x.resident_id === rid);
        if (existing) {
          existing.name = String(r.name || existing.name);
          existing.relation = String(r.relation || existing.relation || "");
          existing.enabled = r.enabled !== false;
          existing.profile = {
            description: String(r.description || existing.profile?.description || ""),
            personality: String(r.personality || existing.profile?.personality || ""),
          };
        } else {
          mockWorldResidents.residents.push({
            id: rid,
            resident_id: rid,
            name: String(r.name || "新亲友"),
            relation: String(r.relation || "朋友"),
            last_met_at: Math.floor(Date.now() / 1000),
            enabled: r.enabled !== false,
            profile: {
              description: String(r.description || ""),
              personality: String(r.personality || ""),
            },
          });
        }
      } else if (action === "toggle_resident") {
        const target = mockWorldResidents.residents.find((x) => x.id === b.resident_id || x.resident_id === b.resident_id);
        if (target) target.enabled = Boolean(b.enabled);
      } else if (action === "delete_resident") {
        mockWorldResidents.residents = mockWorldResidents.residents.filter(
          (x) => x.id !== b.resident_id && x.resident_id !== b.resident_id,
        );
      }
    }
    return {
      ok: true,
      data: {
        ...structuredClone(mockWorldResidents),
        stats: {
          total: mockWorldResidents.residents.length,
          enabled: mockWorldResidents.residents.filter((r) => r.enabled).length,
          invitations_total: mockWorldResidents.invitations.length,
        },
      },
    };
  }
  if (cleanPath === "/api/dynamics/world/ecology") {
    if (m === "POST") {
      const b = (body ?? {}) as Record<string, unknown>;
      const action = String(b.action || "");
      if (action === "toggle") {
        mockWorldEcology.enabled = Boolean(b.enabled);
      } else if (action === "water") {
        mockWorldEcology.flowerbed.progress = Math.min(100, mockWorldEcology.flowerbed.progress + 10);
      } else if (action === "cook") {
        mockWorldEcology.recent_meals.unshift({
          id: `m_${Date.now()}`,
          title: String(b.title || "手冲乌龙茶"),
          kind: String(b.kind || "meal"),
          ingredients: ["罗勒叶"],
          at: Math.floor(Date.now() / 1000),
          status: "刚做好",
        });
      }
    }
    return { ok: true, data: structuredClone(mockWorldEcology) };
  }
  if (cleanPath === "/api/dynamics/world/keepsakes") {
    if (m === "POST") {
      const b = (body ?? {}) as Record<string, unknown>;
      const action = String(b.action || "");
      if (action === "place") {
        mockWorldKeepsakes.items.unshift({
          id: `ks_${Date.now()}`,
          title: String(b.title || "新礼物"),
          kind: String(b.kind || "gift"),
          sender: String(b.sender || ""),
          summary: String(b.summary || ""),
          color: String(b.color || "#246246"),
          placed_at: Math.floor(Date.now() / 1000),
        });
      } else if (action === "archive") {
        const idx = mockWorldKeepsakes.items.findIndex((it) => it.id === b.item_id);
        if (idx >= 0) {
          const [moved] = mockWorldKeepsakes.items.splice(idx, 1);
          mockWorldKeepsakes.archive.unshift({ ...moved, archived_at: Math.floor(Date.now() / 1000) });
        }
      } else if (action === "restore") {
        const idx = mockWorldKeepsakes.archive.findIndex((it) => it.id === b.item_id);
        if (idx >= 0) {
          const [moved] = mockWorldKeepsakes.archive.splice(idx, 1);
          mockWorldKeepsakes.items.unshift({ ...moved, placed_at: Math.floor(Date.now() / 1000) });
        }
      } else if (action === "delete") {
        mockWorldKeepsakes.items = mockWorldKeepsakes.items.filter((it) => it.id !== b.item_id);
        mockWorldKeepsakes.archive = mockWorldKeepsakes.archive.filter((it) => it.id !== b.item_id);
      }
    }
    return {
      ok: true,
      data: {
        ...structuredClone(mockWorldKeepsakes),
        total_count: mockWorldKeepsakes.items.length,
      },
    };
  }
  if (cleanPath === "/api/dynamics/world/worldbooks") {
    return {
      ok: true,
      data: {
        items: [
          { id: "wb_1", name: "静安街区与日常手记", description: "日常居住空间与周边街区风物设定", enabled: true, entries: [{ uid: "e1", name: "愚园路街角" }] },
        ],
      },
    };
  }
  if (cleanPath === "/api/dynamics/world/snapshot" || cleanPath === "/api/dynamics/world/postcard") {
    const b = (body ?? {}) as Record<string, unknown>;
    const hint = String(b.shot_hint || "").trim();
    const useTextOnly = hint.includes("文字");
    const created = {
      postcard_id: `snap_${Date.now()}`,
      title: `${mockWorldMap.city} · ${hint || "生活随手拍"}`,
      shot: hint || "此刻日常",
      renderer: useTextOnly ? "text_only" : "visual_media",
      mime: useTextOnly ? "text/plain" : "image/svg+xml",
      caption: useTextOnly
        ? `在${mockWorldMap.city}${mockWorldMap.district || ""}随手记下此刻的日常光影。`
        : `在${mockWorldMap.city}拍下一张生活随手拍（visual_media 模拟预览）。`,
      data_url: useTextOnly ? "" : MOCK_SNAPSHOT_IMAGE_DATA_URL,
      data_base64: "",
      created_at: Math.floor(Date.now() / 1000),
    };
    mockWorldSnapshots.unshift(created);
    return { ok: true, data: structuredClone(created) };
  }
  if (cleanPath === "/api/dynamics/world/postcards" || cleanPath === "/api/dynamics/world/snapshots") {
    if (m === "POST") {
      const b = (body ?? {}) as Record<string, unknown>;
      if (b.action === "delete") {
        const id = String(b.postcard_id || "");
        const idx = mockWorldSnapshots.findIndex((s) => s.postcard_id === id);
        if (idx >= 0) mockWorldSnapshots.splice(idx, 1);
        return { ok: true, data: { deleted: idx >= 0 } };
      }
    }
    return { ok: true, data: { items: structuredClone(mockWorldSnapshots) } };
  }
  if (cleanPath === "/api/dynamics/world/horizons/sources") {
    return {
      ok: true,
      data: {
        items: [
          { source_id: "src_1", provider_id: "builtin:rss", source_kind: "rss", name: "ArchDaily 精选", enabled: true },
          { source_id: "src_2", provider_id: "builtin:bilibili", source_kind: "bilibili", name: "独立游戏开发日志", enabled: true },
        ],
      },
    };
  }
  if (cleanPath === "/api/dynamics/world/horizons/bookshelf") {
    return { ok: true, data: { items: [{ book_id: "bk_1", title: "看不见的城市", author: "Italo Calvino" }] } };
  }
  if (cleanPath === "/api/dynamics/world/horizons/notes") {
    return {
      ok: true,
      data: {
        notes: [
          { note_id: "n_1", title: "木构空间的声学静谧感", source_kind: "rss", reflection: "自然材质与低频吸收让长对话后的间隙显得松弛。" },
        ],
        interests: [
          { topic: "声学建筑", decayed_heat: 0.86 },
          { topic: "独立游戏", decayed_heat: 0.71 },
        ],
      },
    };
  }

  // Visual Workshop
  if (cleanPath === "/api/dynamics/visual/overview") {
    return {
      status: "ok",
      counts: { stickers: 3, embeddings: 3, characters: 2, jobs: 1, preferences: 1 },
      active_image_backend: "builtin",
      categories: ["general", "reaction", "cute"],
      duplicate_clusters: 0,
    };
  }
  if (cleanPath === "/api/dynamics/visual/stickers" || cleanPath === "/api/dynamics/visual/stickers/search") {
    return {
      status: "ok",
      items: [
        { sticker_id: "stk_1", description: "摸鱼喝茶", category: "reaction", tags: ["日常", "喝茶"], scope_mode: "public", use_count: 18 },
        { sticker_id: "stk_2", description: "震惊猫猫", category: "cute", tags: ["震惊", "猫猫"], scope_mode: "group", use_count: 12 },
        { sticker_id: "stk_3", description: "赞同点头", category: "reaction", tags: ["赞同"], scope_mode: "public", use_count: 25 },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/visual/stickers/split") {
    return {
      status: "ok",
      count: 4,
      items: [
        { index: 0, box: [0, 0, 128, 128], width: 128, height: 128 },
        { index: 1, box: [128, 0, 256, 128], width: 128, height: 128 },
        { index: 2, box: [0, 128, 128, 256], width: 128, height: 128 },
        { index: 3, box: [128, 128, 256, 256], width: 128, height: 128 },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/visual/characters") {
    return {
      status: "ok",
      items: [
        { key: "default", name: "默认立绘 · 日常装", appearance: "翠绿针织衫与简洁短发", style: "水彩插画", references: ["ref_1.png", "ref_2.png"] },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/visual/jobs") {
    return {
      status: "ok",
      items: [
        { job_id: "job_1", mode: "generate", status: "completed", prompt: "雨后书房窗边的手冲咖啡，温暖水彩插画", provider_id: "builtin" },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/visual/config") {
    return {
      status: "ok",
      config: {
        image_provider: "google",
        image_api_base: "",
        image_model: "gemini-2.5-flash-image-preview",
        default_aspect_ratio: "1:1",
      },
      schema: {
        image_provider: {
          type: "string",
          description: "默认生图协议",
          options: ["google", "openai", "xai", "dashscope", "mock"],
          labels: [
            "Google Gemini / Imagen",
            "OpenAI Images 兼容",
            "xAI (Grok Imagine)",
            "阿里云百炼 (DashScope / 通义万相 / Qwen-Image)",
            "本地模拟（测试用）",
          ],
        },
        image_api_base: { type: "string", description: "自定义生图 API Base URL" },
        image_model: { type: "string", description: "默认生图模型名称" },
      },
    };
  }
  if (cleanPath === "/api/dynamics/visual/generate") {
    const p = (body as { prompt?: string; mode?: string; character_key?: string; provider?: string }) ?? {};
    return {
      status: "ok",
      job: {
        job_id: `job_${Date.now()}`,
        mode: p.mode || "generate",
        status: "queued",
        prompt: p.prompt || "",
        character_key: p.character_key || "",
        provider_id: p.provider || "builtin",
      },
    };
  }

  // Steam Monitor mock endpoints
  if (cleanPath.startsWith("/api/dynamics/steam/")) {
    const req = (body ?? {}) as Record<string, unknown>;
    const filter = new URLSearchParams(path.split("?")[1]).get("group_id") || "";
    const visible = mockSteamPlayers.filter(player => !filter || player.groups.includes(filter));
    const monitored = mockSteamPlayers.filter(player => !player.groups.length || player.groups.some(id =>
      mockSteamGroups.get(id)?.monitor_enabled));
    const playing = monitored.filter(player => player.is_playing);
    const groups = [...mockSteamGroups.values()].map(group => ({
      ...group, player_count: mockSteamPlayers.filter(player => player.groups.includes(group.group_id)).length,
    }));
    if (cleanPath.endsWith("/overview")) {
      return {
        status: "ok", enabled: true, api_key_set: true, polling: true, supports_poll_preview: true,
        last_poll_at: mockSteamNow - 35, last_success_at: mockSteamNow - 35, total_bindings: mockSteamPlayers.length,
        playing_count: playing.length, online_count: monitored.filter(p => p.is_online).length, groups,
        active_players: playing.map(player => ({
          ...player, player_name: player.display_name, game_name: player.current_game_name,
          game_id: player.current_game_id, started_at: mockSteamNow - 3600, duration_text: "1小时",
        })),
      };
    }
    if (cleanPath.endsWith("/poll")) {
      return {
        status: "ok", preview: req.preview === true, polled: monitored.length,
        online_count: monitored.filter(p => p.is_online).length, playing_count: playing.length,
        failed_count: monitored.filter(p => !p.status_known).length,
      };
    }
    if (cleanPath.endsWith("/bindings") && m === "POST") {
      const groupId = String(req.group_id || "");
      const group = mockSteamGroups.get(groupId);
      if (req.action === "toggle_group" && group) {
        for (const key of ["monitor_enabled", "achievement_enabled", "rank_push_enabled"] as const) {
          if (typeof req[key] === "boolean") group[key] = req[key];
        }
        return { status: "ok", group: { ...group } };
      }
      const sid = String(req.steam_input || req.steam_id || "");
      const index = mockSteamPlayers.findIndex(p => p.steam_id === sid);
      const player = mockSteamPlayers[index];
      if (req.action === "delete") {
        if (player) {
          player.groups = player.groups.filter(id => id !== groupId);
          if (!groupId || !player.groups.length) mockSteamPlayers.splice(index, 1);
        }
        return { status: "ok", deleted: Boolean(player) };
      }
      if (req.action === "upsert" && sid) {
        if (groupId && !group) mockSteamGroups.set(groupId, { ...mockSteamDefaults, group_id: groupId });
        const memberships = new Set(player?.groups);
        if (groupId) memberships.add(groupId);
        const updated = {
          ...player, steam_id: sid, groups: [...memberships], qq_id: String(req.qq_id || player?.qq_id || ""),
          display_name: String(req.nickname || player?.display_name || sid), status_known: player?.status_known ?? false,
          is_playing: player?.is_playing ?? false, is_online: player?.is_online ?? false,
        };
        if (player) mockSteamPlayers[index] = updated;
        else mockSteamPlayers.push(updated);
        return { status: "ok", binding: structuredClone(updated) };
      }
    }
    if (cleanPath.endsWith("/bindings") || cleanPath.endsWith("/players")) {
      const items = visible.map(player => monitored.includes(player) ? player : {
        ...player, is_online: false, is_playing: false, status_known: false, online_label: "未知",
      });
      return { status: "ok", items: structuredClone(items), total: items.length, groups };
    }
    if (cleanPath.endsWith("/groups")) return { status: "ok", items: groups };
    const record = { id: 1, steam_id: "76561198000000001", player_name: "林深", game_id: "1245620", game_name: "ELDEN RING" };
    const showHistory = !filter || visible.some(player => player.steam_id === record.steam_id);
    if (cleanPath.endsWith("/sessions")) {
      const duration = { total_minutes: 90, total_seconds: 5400, duration_text: "1小时30分钟" };
      return {
        status: "ok", total: Number(showHistory),
        items: showHistory ? [{ ...record, started_at: mockSteamNow - 10800, ended_at: mockSteamNow - 5400,
          duration_sec: 5400, duration_min: 90, duration_text: duration.duration_text }] : [],
        leaderboard: showHistory ? [{ ...record, ...duration, top_game_name: record.game_name }] : [],
        top_games: showHistory ? [{ ...record, ...duration, player_count: 1 }] : [],
      };
    }
    if (cleanPath.endsWith("/achievements")) {
      return {
        status: "ok", total: Number(showHistory), items: showHistory ? [{
          ...record, display_name: "艾尔登之王", description: "抵达「艾尔登之王」结局",
          global_percent: 28.4, unlocked_at: mockSteamNow - 1200, time_source: "steam",
        }] : [],
      };
    }
  }
  if (cleanPath === "/api/dynamics/steam/config") {
    return {
      ok: true,
      data: {
        config: {
          enabled: true,
          steam_api_key: "",
          steam_api_key_set: true,
          steam_api_key_masked: "MOCK***99",
          poll_interval_seconds: 60,
          exit_debounce_seconds: 180,
          enable_game_start_notify: true,
          enable_game_end_notify: true,
          enable_achievement_poll: false,
          enable_context_injection: true,
        },
        groups: [
          {
            id: "credentials",
            title: "凭据与总开关",
            items: [
              { key: "enabled", type: "bool", default: true, label: "启用 Steam 状态监控", tier: "basic" },
              { key: "steam_api_key", type: "string", default: "", label: "Steam Web API Key", secret: true, tier: "basic" },
              { key: "enable_context_injection", type: "bool", default: true, label: "向群聊回复注入实时游玩状态", tier: "basic" },
            ],
          },
          {
            id: "polling",
            title: "轮询与防抖",
            items: [
              { key: "poll_interval_seconds", type: "int", default: 60, label: "状态轮询间隔（秒）", tier: "basic" },
              { key: "exit_debounce_seconds", type: "int", default: 180, label: "退出防抖确认时长（秒）", tier: "basic" },
              { key: "enable_achievement_poll", type: "bool", default: false, label: "启用游戏成就轮询", tier: "basic" },
            ],
          },
        ],
      },
    };
  }
  if (cleanPath === "/api/dynamics/steam/commands") {
    return {
      commands: [
        { command: "/steam 绑定", permission: "member", usage: "/steam 绑定 <SteamID|链接|好友码> [昵称]", description: "绑定 Steam 账号并加入本群监控" },
        { command: "/steam 列表", permission: "member", usage: "/steam 列表", description: "查看本群所有监控玩家的在线与游玩状态" },
        { command: "/steam 统计", permission: "member", usage: "/steam 统计 [今日|本周|本月]", description: "查看本群 Steam 游玩时长排行榜" },
      ],
      llm_tools: [
        { name: "query_steam_playing", description: "查询当前群聊正在游玩 Steam 游戏的群友与游玩时长" },
        { name: "steam_search_games", description: "在 Steam 商店搜索游戏，返回 AppID、中文名、价格与折扣" },
        { name: "steam_get_game_details", description: "查询 Steam 游戏详情：价格折扣、实时在线人数与好评率" },
        { name: "steam_get_game_news", description: "获取指定 Steam 游戏的最新官方更新公告与补丁日志" },
        { name: "steam_get_player_library", description: "查询指定群友的 Steam 近期常玩及已购游戏库时长排行" },
        { name: "steam_find_common_games", description: "对比群友 Steam 游戏库，找出共同拥有的游戏用于开黑选游" },
      ],
    };
  }
  if (cleanPath.startsWith("/api/dynamics/steam/")) {
    return { ok: true, data: { mock: true } };
  }

  // Game Wiki mock endpoints
  if (cleanPath === "/api/dynamics/wiki/overview" || cleanPath === "/api/dynamics/wiki/sources") {
    const builtins = [
        { game_id: "slay_the_spire_2", name: "杀戮尖塔 2 (Slay the Spire 2)", aliases_text: "sts2 / 杀戮尖塔2 / 尖塔2", sources_text: "Spire Codex 官方解包图鉴 (简中/EN)", cache_entries: 14 },
        { game_id: "arknights", name: "明日方舟 (Arknights)", aliases_text: "ak / prts / 明日方舟 / 方舟", sources_text: "PRTS 中文 Wiki → Arknights Terra Wiki (EN)", cache_entries: 12 },
        { game_id: "endfield", name: "明日方舟：终末地 (Arknights: Endfield)", aliases_text: "zmd / 终末地", sources_text: "终末地 BWIKI → Endfield Talos Wiki (EN)", cache_entries: 8 },
        { game_id: "valorant", name: "无畏契约 (VALORANT)", aliases_text: "val / vct / 瓦", sources_text: "BWIKI → PlayValorant → Fandom → Liquipedia", cache_entries: 6 },
        { game_id: "duckov", name: "逃离鸭科夫 (Escape from Duckov)", aliases_text: "鸭科夫 / 逃离鸭科夫 / duckov / escape from duckov", sources_text: "逃离鸭科夫 BWIKI (中文) → Escape From Duckov Wiki (Fandom EN)", cache_entries: 0 },
        { game_id: "terraria", name: "泰拉瑞亚 (Terraria)", aliases_text: "tr / 泰拉", sources_text: "中文 Terraria Wiki → Terraria Wiki (EN)", cache_entries: 6 },
    ];
    const items = mockGameWikiConfig.enable_builtin_games === false ? [] : builtins.map(game => ({
      ...game, is_builtin: true, is_custom: false, custom_index: null as number | null, steam_appid: "",
    }));
    const custom: unknown = JSON.parse(String(mockGameWikiConfig.custom_wikis_json || "[]"));
    if (!Array.isArray(custom)) throw Error("自定义 Wiki 应为 JSON 数组。");
    custom.forEach((game, index) => {
      const id = String(game.id || game.game_id || "custom_" + index);
      const builtin = items.find(item => item.game_id === id);
      const sources = Array.isArray(game.sources) ? game.sources : [game];
      const labels = sources.map((source: Record<string, unknown>) => source.label || source.url || source.api_url);
      if (builtin && game.include_builtin_sources) labels.push(builtin.sources_text);
      const row = {
        game_id: id, name: game.name || builtin?.name || id, steam_appid: game.steam_appid || game.appid || "",
        aliases_text: builtin?.aliases_text || game.aliases?.join(" / ") || "",
        sources_text: labels.join(" → "), cache_entries: builtin?.cache_entries || 0,
        is_custom: true, is_builtin: !!builtin, custom_index: index,
      };
      if (builtin) Object.assign(builtin, row);
      else items.push(row);
    });
    if (cleanPath.endsWith("/sources")) {
      return {
        ok: true,
        items,
        supports_custom_wikis: true,
        enable_builtin_games: mockGameWikiConfig.enable_builtin_games !== false,
      };
    }
    return {
      ok: true,
      game_count: items.length,
      source_count: items.reduce((total, item) => total + item.sources_text.split(" → ").length, 0),
      supports_custom_wikis: true,
      enable_builtin_games: mockGameWikiConfig.enable_builtin_games !== false,
      active_entries: 46,
      total_hits: 184,
      size_kb: 312,
    };
  }
  if (cleanPath === "/api/dynamics/wiki/config" || cleanPath === "/api/dynamics/game_wiki/config") {
    if (m === "POST") {
      const b = (body ?? {}) as Record<string, unknown>;
      if ("expected_custom_wikis_json" in b && b.expected_custom_wikis_json !== mockGameWikiConfig.custom_wikis_json) {
        throw Error("游戏列表已变更，请刷新后重新编辑。");
      }
      if (b.reset === true) {
        Object.assign(mockGameWikiConfig, mockGameWikiDefaults);
      } else {
        const patch = (b.config && typeof b.config === "object" ? b.config : b) as Record<string, unknown>;
        for (const k of Object.keys(mockGameWikiDefaults)) {
          if (k in patch) mockGameWikiConfig[k] = patch[k];
        }
      }
    }
    const modifiedKeys = Object.keys(mockGameWikiDefaults).filter(
      (k) => JSON.stringify(mockGameWikiConfig[k]) !== JSON.stringify(mockGameWikiDefaults[k]),
    );
    return {
      ok: true,
      status: "ok",
      version: "2.0",
      config: { ...mockGameWikiConfig },
      values: { ...mockGameWikiConfig },
      defaults: { ...mockGameWikiDefaults },
      groups: mockGameWikiGroups,
      modified_keys: modifiedKeys,
      total_keys: Object.keys(mockGameWikiDefaults).length,
      ...mockGameWikiConfig,
    };
  }
  if (cleanPath === "/api/dynamics/wiki/config/reset" || cleanPath === "/api/dynamics/game_wiki/config/reset") {
    Object.assign(mockGameWikiConfig, mockGameWikiDefaults);
    return {
      ok: true,
      status: "ok",
      config: { ...mockGameWikiConfig },
      values: { ...mockGameWikiConfig },
      defaults: { ...mockGameWikiDefaults },
      groups: mockGameWikiGroups,
      modified_keys: [],
      total_keys: Object.keys(mockGameWikiDefaults).length,
    };
  }
  if (cleanPath === "/api/dynamics/wiki/cache/prune" || cleanPath === "/api/dynamics/wiki/cache/clear") {
    return { ok: true, removed: 12, message: "已清理 12 条模拟 Wiki 缓存" };
  }
  if (cleanPath.startsWith("/api/dynamics/wiki/")) {
    return { ok: true, mock: true };
  }

  // Sample 3rd-party Schema Extension endpoints
  if (cleanPath === "/api/dynamics/ext/sample_ext/status") {
    return { items_count: 42, status: "运行中", last_sync: "2 分钟前" };
  }
  if (cleanPath === "/api/dynamics/ext/sample_ext/items") {
    return {
      items: [
        { id: "ext-1", title: "Dynamics SDK v2 扩展契约", score: 0.98 },
        { id: "ext-2", title: "零前端代码声明式标签页", score: 0.94 },
        { id: "ext-3", title: "熔断保护策略槽位", score: 0.91 },
      ],
    };
  }
  if (cleanPath === "/api/dynamics/ext/sample_ext/config") {
    if (m === "POST" || m === "PUT") {
      Object.assign(mockSampleConfig, (body as Record<string, unknown>) ?? {});
      return { ok: true, ...mockSampleConfig };
    }
    return { ...mockSampleConfig };
  }
  if (cleanPath.startsWith("/api/dynamics/ext/sample_ext/")) {
    return { ok: true, message: `已执行 ${m} ${cleanPath}（模拟）` };
  }

  return { ok: true, mock: true };
}
