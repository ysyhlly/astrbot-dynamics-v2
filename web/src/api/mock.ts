import type { CapabilitiesPayload, SlotsPayload, SlotSnapshot } from "@/types/sdk";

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
      version: "2.0.0",
      title: "群间核心 · Chat Dynamics",
      description: "群聊对话调度、碎发聚合、SDK v2 枢纽与统一管理面板",
      official: true,
      api_prefix: "/api/dynamics/core",
      healthy: true,
      slots_provided: ["chat.decider:builtin", "chat.pacer:builtin"],
    },
    {
      plugin_id: "dynamics_memory",
      version: "2.0.0",
      title: "群间记忆 · Dynamics Memory",
      description: "统一证据库、混合召回、社交学习审核与群聊纪事",
      official: true,
      api_prefix: "/api/dynamics/memory",
      healthy: true,
      slots_provided: ["memory.retriever:builtin", "memory.reranker:builtin"],
    },
    {
      plugin_id: "dynamics_world",
      version: "2.0.0",
      title: "群间世界 · Dynamics World",
      description: "统一角色时钟与叙事、世界书、地图与 3D 小屋及视野深读",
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
      version: "2.0.0",
      title: "视觉工坊 · Visual Media",
      description: "表情包库、统一智能切图、角色参考图与多模态生图编辑",
      official: true,
      api_prefix: "/api/dynamics/visual",
      healthy: true,
      slots_provided: ["visual.image_backend:builtin"],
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
      static_mounts: {
        azgaar: "/static/dynamics/dynamics_world/azgaar",
        cabin3d: "/static/dynamics/dynamics_world/cabin3d",
      },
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
  static_mounts: {
    "/static/dynamics/dynamics_world/azgaar": "static_assets/azgaar",
    "/static/dynamics/dynamics_world/cabin3d": "static_assets/cabin3d",
  },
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

const mockSampleConfig: Record<string, unknown> = {
  enabled: true,
  mode: "balanced",
  threshold: 0.65,
};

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

  // Core
  if (cleanPath === "/api/dynamics/core/overview") {
    return {
      ...mockCoreConfig,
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
  if (cleanPath === "/api/dynamics/core/config") {
    if (m === "POST") {
      const b = (body as { config?: Record<string, unknown> }) ?? {};
      Object.assign(mockCoreConfig, b.config ?? b);
    }
    return { config: { ...mockCoreConfig } };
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
  if (cleanPath === "/api/dynamics/memory/reviews") {
    return { items: structuredClone(mockReviews) };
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
        clock: {
          persona_id: "default",
          state: "idle",
          activity_code: "reading",
          activity_label: "深度阅读",
          mood: "专注平静",
          location: "翠柏书房",
          outfit: "针织开衫",
          summary: "在窗边整理 RSS 订阅的建筑笔记",
          timezone: "Asia/Shanghai",
          quiet_hours: "00:00-08:00",
        },
        weather: { label: "微雨", temperature_c: 14 },
        scene: { cabin_style: "cottage" },
        events: [
          { event_id: "ev_1", kind: "reading", title: "完成一段深度阅读笔记", detail: "整理了《木构声学空间》的 3 条要点。", occurred_at: Date.now() / 1000 - 1200 },
          { event_id: "ev_2", kind: "walk", title: "晨间河岸散步", detail: "沿着河岸步行 20 分钟。", occurred_at: Date.now() / 1000 - 7200 },
        ],
        static_mounts: {
          azgaar: "/static/dynamics/dynamics_world/azgaar",
          cabin3d: "/static/dynamics/dynamics_world/cabin3d",
          azgaar_index: "/static/dynamics/dynamics_world/azgaar/index.html",
          cabin3d_index: "/static/dynamics/dynamics_world/cabin3d/index.html",
        },
      },
    };
  }
  if (cleanPath === "/api/dynamics/world/worldbooks") {
    return {
      ok: true,
      data: {
        items: [
          { id: "wb_1", name: "翠柏小屋与青石河岸", description: "日常居住空间与周边风物设定", enabled: true, entries: [{ uid: "e1", name: "翠柏书房" }] },
        ],
      },
    };
  }
  if (cleanPath === "/api/dynamics/world/postcard") {
    return {
      ok: true,
      data: { title: "翠柏书房 · 微雨", renderer: "svg", caption: "离线模拟预览明信片快照。" },
    };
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
