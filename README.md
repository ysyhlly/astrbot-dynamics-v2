# AstrBot 群间系列 · Dynamics v2 (Monorepo)

> 星型拓扑精简重构正式版（`v2.1`）—— 1 个核心调度宿主 + 5 个官方扩展（含可选 `steam_monitor` 与 `game_wiki`）+ 统一 Vue 3 面板，相比 v1 精简超 **95% Python 代码** 与 **71% 运行内存**（2GB 宿主机友好）。

## 架构概览（星型 6 插件 + SDK v2）

| 包路径 (`packages/`) | 独立发布包名 | 职责 | 控制台配置项 |
| --- | --- | --- | --- |
| `packages/chat_dynamics` | `astrbot_plugin_chat_dynamics` | **群间核心**：Filter-First 群聊调度（碎发防抖、对话图与多说话人归属、Jev/LLM 参与决策、拟人分段节奏、并发预算与熔断、独立非 LLM I/O 队列）、可复现决策快照与单变量反事实回放/标注、按需看图工具 `inspect_recent_images`、公共 **SDK v2**、Token 用量统计、统一 Web API 与内嵌 Vue 3 SPA (`pages/dynamics/`) | 152 项 |
| `packages/dynamics_memory` | `astrbot_plugin_dynamics_memory` | **群间记忆**：合并原 `memory` + `learning` + `group_chronicle`，统一 WAL 证据库、混合召回（BM25/FTS5 + 向量 + 重排）、**引用回复记忆自纠错与第三方转述隔离**、时机/内容反馈分离与决策层信号反馈、轻量自然回访队列、审阅/回滚队列、群史记与人物传记、**2D QQ 头像群成员社交关系图（含 `/关系图`）** | 279 项 |
| `packages/dynamics_world` | `astrbot_plugin_dynamics_world` | **群间世界**：合并原 `world` + `horizons`，唯一角色时钟与跨日作息滚动引擎、现实城市地理与双后端 POI/天气（高德优先 / OSM 降级，走独立 I/O 队列）、统一居家与外出位置状态机、礼物与社交圈、可选园艺/料理爱好、分层对话反哺与抉择联动、`visual_media` 随手拍、世界书角色卡及多源见闻空闲深读 | 98 项 |
| `packages/visual_media` | `astrbot_plugin_visual_media` | **群间视觉**：表情包图库（SHA-256/pHash 去重、混合检索、批量粘贴上传）、统一轻量化网格/轮廓切图器、角色参考与一致性校验、多模态生图/改图、提示词模板库、Core 回合附件暂存与回执闭环及配额限流治理 | 112 项 |
| `packages/steam_monitor` | `astrbot_plugin_steam_monitor` | **Steam 监控（可选）**：基于 SDK v2 独立抽取的轻量化 Steam 状态监控插件，支持群成员绑定与轮询、退出防抖通知（经 Core Outreach 统一节流）、成就解锁追踪、游玩时长排行榜、`/steam` 指令、6 个 `steam_*`/`query_steam_playing` LLM 工具，并通过 `before_decision_context` / `before_reply_context` 注入实时游玩感知与游戏百科联动提示 | 33 项 |
| `packages/game_wiki` | `astrbot_plugin_game_wiki` | **游戏百科（可选）**：内置 10 款热门游戏 Wiki（BWIKI / PRTS / wiki.gg / Miraheze / Fandom / Liquipedia / Spire Codex）检索、正文清洗与 SQLite 缓存，提供 `/wiki` 指令、`wiki_list_sources` / `wiki_search` / `wiki_get_page` 工具、官方声明式管理页与三栏配置台集成 | 8 项 |

### 核心特性

- **公共 SDK v2 (`packages/chat_dynamics/sdk/`)**：零重型依赖，提供 `ExtensionHandle`（热重载原子 `dispose()`）、Fail-Open 事件总线（含多扩展并发 `before_decision_context`）与回复管道中间件、独立非 LLM `IORunner`、统一 QQ OneBot 表情发送与回合附件暂存回执、**6 个显式 Opt-In 可插拔策略槽位**（`chat.decider`、`chat.pacer`、`memory.retriever`、`memory.reranker`、`world.horizon_source`、`visual.image_backend`，带熔断自动降级 `"builtin"`）、共享 WAL `SQLiteStore`、资源受限 `LLMGateway`（含跨插件 Token 用量自动归因与估算）、数据驱动 `ConfigSchemaManager` 以及 `PanelRouter`（支持零前端 Declarative Schema Tab 与沙箱 iframe Tab）。
- **统一 Vue 3 控制面板 (`web/`)**：Botanical Paper（亮色）与 Deep Observatory（暗色）双主题，56px 侧边图标栏（按插件 `official` 属性自动归类官方模块，含声明式 `game_wiki`）+ 悬浮毛玻璃顶栏 + `Ctrl+K` 全局命令面板 + 审计日志抽屉 + 防误触安全锁（`SafetyLockBar` / `ConfirmDialog`）。
- **682 项三栏专业配置台**：覆盖全部 6 个官方插件（Core / Memory / World / Visual / Steam / Game Wiki），支持基础/高级分级、实时变更 Diff 预览、分组重置，以及**右侧实时预览窗格**（Core 节奏时间线与决策回放、Memory 召回与 Token 预估、World 24 小时作息条与世界书预算、Visual 频率/画幅预览、Steam 轮询与通知策略预览、Game Wiki 缓存 TTL 与正文预算预览）。
- **可复现决策快照、单变量反事实回放与一键标注**：持久化记录全部 `reply`、`wait`、`[SKIP]`（`ambient_self_skip`）及边界 `ignore` 回合的完整历史对话窗口、捕获引用对象、`vibe_mode`/`mpm` 与插件注入摘要；在面板中点击快照即可还原历史现场，支持单变量反事实覆写（切换引用对象/引用原文/@机器人/氛围）并排对比，并提供一键 5 态标注（`该接却没接` / `接错人` / `不该插嘴` / `接得对` / `沉默得对`）与 JSON 数据集导出。
- **引用回复记忆自纠错与反馈防污染闭环**：当群友引用机器人消息进行事实时纠错时，自动关联当次注入的记忆证据——本人事实立即高置信覆盖并更新索引（带可回滚审计记录），第三方转述内容自动降权标记并路由至冲突审阅队列，避免串记忆；同时将时机失误（`timing_miss`）与表达/内容失误严格分流，反哺 Core 决策层自适应调节。
- **全链路 Token 用量统计**：自动追踪 Core/Memory/World/Visual/Steam/Game Wiki 及第三方扩展的 `chat` / `decision` / `rerank` / `embed` 实测或估算消耗，提供按插件、模型、群组（UMO）及趋势柱状图分析。
- **现实生活舞台 & 对话反哺联动**：零首屏重渲染的 SVG/CSS 日夜气象舞台、现实城市坐标与周边真实 POI 日程、统一居家/外出位置状态机、按需分层对话注入与抉择模型感知、联动 `visual_media` 的生活随手拍（未安装自动降级纯文字实况），以及可选开启的园艺/料理爱好。
- **离线 v1 -> v2 无损迁移器 (`tools/migrate_v1_to_v2.py`)**：零运行时耦合，支持 `--dry-run`、`--astrbot-layout`、`--steam-supplement-only`、`--supplement-all`、自动备份与幂等重跑，完整迁移原 v1 全部核心/记忆/世界/视觉及 `dynamics_games` 中的 Steam 监控数据与配置。

---

## AstrBot 安装步骤（推荐）

从 [Releases](https://github.com/ysyhlly/astrbot-dynamics-v2/releases) 下载独立插件包（均为 `astrbot_plugin_<name>/` 根目录结构，可直接通过 AstrBot 面板上传安装或解压至 `data/plugins/`）：

1. **必须先安装核心**：`astrbot_plugin_chat_dynamics-v*.zip`
2. 按需安装官方伴生扩展：
   - `astrbot_plugin_dynamics_memory-v*.zip`
   - `astrbot_plugin_dynamics_world-v*.zip`
   - `astrbot_plugin_visual_media-v*.zip`
   - `astrbot_plugin_steam_monitor-v*.zip`（可选）
   - `astrbot_plugin_game_wiki-v*.zip`（可选）
3. 若从 v1 升级：请先备份原 `data/plugins/`、`data/plugin_data/` 与 `data/config/`，停用或移除已合并的旧插件（`astrbot_plugin_dynamics_learning`、`astrbot_plugin_group_chronicle`、`astrbot_plugin_dynamics_horizons`、`astrbot_plugin_dynamics_games`），并使用离线迁移脚本迁移历史数据后重启 AstrBot（需 `AstrBot >= 4.29.4, < 5`）。

### 离线迁移示例（v1 -> v2）

```bash
# 先试运行检查迁移条目数（不修改目标目录）
python tools/migrate_v1_to_v2.py --v1-root <v1_data_dir> --v2-root <astrbot_data_dir> --astrbot-layout --dry-run

# 正式迁移（自动备份目标目录已有文件，支持幂等重跑）
python tools/migrate_v1_to_v2.py --v1-root <v1_data_dir> --v2-root <astrbot_data_dir> --astrbot-layout

# 仅迁移原 dynamics_games 中的 Steam 监控数据库与配置（支持直接读取 .tar.gz 备份）
python tools/migrate_v1_to_v2.py --v1-root <v1_backup_dir> --v2-root <astrbot_data_dir> --astrbot-layout --steam-supplement-only

# 或对已运行的 v2 数据做非覆盖式全量补充迁移（配置 / 居民 / 生态 / 社交关系 / 作品与日程 / Steam）
python tools/migrate_v1_to_v2.py --v1-root <v1_data_dir> --v2-root <astrbot_data_dir> --astrbot-layout --supplement-all
```

---

## 开发与构建命令

```bash
# 运行全部后端与集成测试
pytest

# 运行架构护栏与 Ruff 静态检查（单文件 <=600L, main.py <=250L, 零跨插件私有导入）
python tools/check_guardrails.py

# 前端测试、类型检查与构建（输出至 packages/chat_dynamics/web_dist/）
npm --prefix web test
npm --prefix web run typecheck
npm --prefix web run build

# 打包全部 6 个独立 AstrBot 插件目录与 zip（输出至 release_dist/）
python tools/release_split.py
```

## 上线前实机冒烟检查

1. 在 AstrBot 仪表盘打开 `群间 · 控制面板`（Plugin Page `pages/dynamics/`），确认通过 `window.AstrBotPluginPage` 正常加载 `/api/dynamics/capabilities` 与 `/api/dynamics/slots`（零 404/401）。
2. 检查全部 6 个官方页签（`群间核心`、`群间记忆`、`群间世界`、`视觉工坊`、`Steam 监控`、`游戏百科`）、`决策快照回放与标注`、`Token 用量` 及 `三栏配置台` 均可正常加载与预览。
3. 在 `群间世界` 配置现实城市锚点并刷新周边地点池，确认生活日程、随手拍画廊、礼物列表与可选爱好开关均可正常加载与交互。
4. 在群聊发送普通消息与指令（`/群间`、`/记忆`、`/关系图`、`/视觉帮助`、`/steam 列表`、`/wiki 列表`），确认 Filter-First 不阻断其他无关 AstrBot 插件。

## 文档

- [架构设计与 SDK v2 契约](docs/ARCHITECTURE_V2.md)
- [第三方扩展开发指南](docs/EXTENSION_GUIDE.md)
- [开源协议 (MIT)](LICENSE)
