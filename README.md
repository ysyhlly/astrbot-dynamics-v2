# AstrBot 群间系列 · Dynamics v2 (Monorepo)

> 群间 v2 由一个核心调度宿主、五个扩展和统一的 Vue 3 面板组成。各发布包版本请见 metadata.yaml。在「群间核心 → 投递与版本」可核对实际宿主版本、模块指纹、当前前端入口与平台回执。

## 2.7.0 原话回忆与群聊接话

本版重点更新群间核心和群间记忆。六个组件统一使用 2.7.0 版本号，群间世界、群间视觉、Steam 监控和游戏百科随系列同步打包。

- **按人和时间找原话**。可问「小白提过牛肉面吗」「我上周五说了什么来着」。同名时会提示澄清。「刚才」指最近 10 分钟，日期按北京时间计算。
- **少写重复摘要**。精简抽取会筛掉简单附和、复读和一次性的表情感叹。偏好和约定会核对本人原话，保留时间、条件和否定。明确的更正、约定和需要记住的事项可优先处理。
- **分清接话对象**。核心结合点名、引用和近期接话反馈判断是否加入公开话题。同一群按成员拆分会话时，同一机器人和角色共享公开接话限额。概览页显示调度器的实际并发容量。

升级前备份配置和插件数据。先更新群间核心，再更新已安装的扩展，重启 AstrBot 并刷新面板。新记忆功能按群启用，两个群组设置默认留空。开启向量召回后，符合权限的历史和新增原文会分批交给配置的嵌入模型。[查看记忆设置与示例](./packages/dynamics_memory/README.md) · [下载 2.7.0](https://github.com/ysyhlly/astrbot-dynamics-v2/releases/tag/v2.7.0)

## 2.6.3 升级说明

六个组件统一升级到 2.6.3。请先更新群间核心，再更新已安装的扩展。升级后刷新控制面板，可在「投递与版本」核对各组件版本。

- 群间核心和记忆修复多人合并消息中的记忆偏好判断。学习页按需加载各标签，审核详情可展开，批量失败记录支持翻页。
- 群间世界按会话和角色筛选待聊话题与生活动态。群间视觉修复角色参考图隔离和生图任务状态恢复问题。
- Steam 监控修复手动轮询影响后续通知及游玩时长重复统计的问题。游戏百科改进自定义游戏匹配和并发保存。

## 2.6.2 远端 Astra 媒体资料与合并转发

群间核心可将 QQ 合并转发正文和当前会话获准查询的群资料交给选定的 GPT-6.3 Astra。升级时只需更新核心。启用方法见[核心设置说明](./packages/chat_dynamics/README.md)。

- 支持引用中的合并转发，也能把明确追问关联到同一会话、同一发送者最近 3 分钟发的记录。
- 兼容 NapCat 的多种节点格式，按顺序保留作者和正文。每轮合并转发最多读取 64,000 个字符，同一事件重复的转发 ID 共用读取结果。
- 带资料的远端回复固定使用所选 Astra。开启严格隐私或明确要求仅在本机处理时，资料留在本机。

## 2.6.1 视觉配置兼容修复

群间核心按当前会话和 AstrBot 提供商配置处理图片与 QQ 群视频，支持自定义平台 ID、服务地址和数据目录。从 2.6.0 升级只需更新核心。

## 2.6.0 群聊续聊与回复节奏

配套更新群间核心和群间记忆。群友隔天继续讲一件未完的事时，记忆会核对本人原话和日期。提到共同话题时，会区分群友之间的讨论和机器人亲自回复过的对话。自主开场会参考本群先前的接话情况。内置节奏器可在「节奏对齐」中启用或关闭按场景调整停顿。

## 2.5.4 群间核心支持 LivingMemory

从 2.5.3 升级时只需更新群间核心。五个配套扩展可继续使用 2.5.3。外部记忆默认关闭，已有用户可沿用原来的配置。

- 群间核心可以直接从 LivingMemory 或其他提供 `memory-recall` 服务的插件读取历史摘要。与群间记忆一起使用时，优先采用群间记忆的结果，查询完成且没有命中时再使用外部服务。
- 接入 LivingMemory 需要 AstrBot 4.30.4 及以上和 LivingMemory 2.17.0 及以上。在 LivingMemory 创建「插件 · 指定会话只读」授权，然后在 AstrBot 的群间核心配置中填写完整会话标识、人格 ID 和凭证。管理员可用 `/群间 自检` 查看服务注册状态。[配置步骤](packages/chat_dynamics/README.md#用-livingmemory-补充回复记忆)
- 每轮最多读取 3 条摘要。授权失效、服务离线或检索超时，机器人会继续正常回复。外部摘要仅供本轮参考，群间记忆会跳过该回复的学习。

## 2.5.3 升级说明

从 2.5.2 的本地构建升级时，先更新群间核心，再更新已启用的扩展。六个插件分别使用正式版本号 2.5.3，便于 AstrBot 检测更新。无需安装未使用的扩展。

核心面板已整合全局设置，支持为每个机器人实例配置制造者。每个插件的安装包均包含独立图标、封面和使用说明。打包工具会在计算校验值前统一文本换行符，避免 Windows 打包后经 Git 分发时误报文件变更。

## 让机器人认出制造者

新安装时主人列表为空。每位部署者都能为自己的机器人设置主人。平台实例 ID 取自 AstrBot 中对应的 OneBot 机器人配置，QQ 号填写制造者本人的账号。如果一套 AstrBot 同时运行两台机器人，可以分行填写 `qq01:12345678|小雨` 和 `qq02:87654321|阿明`，两台机器人分别识别自己的主人。

在 AstrBot 的「插件管理 → 群间 · Chat Dynamics → 配置 → 主人（制造者）」中，每行填写 `平台实例ID:QQ号|公开称呼`，例如 `qq01:12345678|小雨`。只填 `qq01:12345678` 时默认叫「主人」。同一人的多个账号可分行填写，同一实例共用首个有效称呼。称呼最多 32 字，请勿填写私人信息。清空列表即可关闭。保存并重载核心后生效。

群间接管的 QQ 群聊和私聊按当前 OneBot 实例和发言账号识别。昵称、转述、引用和管理员身份均不能证明本人身份。多人合并发言时不把整轮归给主人。绑定只用于生成回复，不改变接话条件或管理权限。

## 2.5.1 群聊互动与记忆纠正

本次更新覆盖群间核心、群间记忆和群间世界。视觉、Steam 监控及游戏百科继续使用 2.5.0，公共 SDK 保持 2.0。

- 成员引用机器人发给自己的消息并明确纠正称呼后，后续回复优先使用本人确认的称呼。升级时只检查最近七天内最多 256 条候选引用。隐藏、撤回或关闭记忆时不再使用相关偏好。
- 发送前核对同群已送达的内容，避免并发插话重复。连续发言时可以自然收尾，保留点名、追问和求助。
- 主动话题需要交代来由，没人接的话题暂不重复。遇到明确的重话或道歉时，短时语气变化只影响同群、同角色与该成员的互动。
- 生成失败单独记录。上游拒绝授权时不重放工具或转交其他模型，需在相应服务恢复授权。

## 2.5.0 日常换模型

进入「群间核心 → 模型中心」或按 Ctrl+K 搜索「换模型」。日常只需选择主聊天模型，预览影响范围并确认。可选质量优先、性价比优先、全本地文本或另存自定义组合。私聊、后台、识图等任务可以分别固定，向量与重排独立保留。升级不会自动改动已有模型。

管理员可以发送 `/群间模型 状态`、`/群间模型 切换 性价比` 或 `/群间模型 回滚`，收到预览后再确认。详见 [模型中心与跨插件切换](docs/MODEL_CENTER.md)。

## 2.5.x 快速接入

1. 先装核心，再按需安装同系列的扩展。跨版本更新公共 SDK 后重启 AstrBot。本次补丁未改变 SDK 契约。
2. 进入「群间核心 → 接入向导」。一个聊天模型即可选择「点名才回」，也可选择「自然群聊」「独立决策」或「本地对话」。向导按当前宿主检测可用服务，不会下载模型。多机器人共用时，优先填完整会话标识 `实例:GroupMessage:群号`。裸群号会匹配所有实例，排除规则优先。
3. 预览改动后再确认。向导保留原有范围和群画像，可撤销上一次应用。若相关参数已被其他人修改，撤销会停止以免覆盖新设置。「仅观察」仍可能产生判断费用。「本地对话」限制核心群聊文本，私聊、扩展和工具的服务设置需单独核对。
4. 使用管理员命令 `/群间 自检` 核对接管范围、模型与平台能力。在「用量统计」查看提供方报告量、估算量及缓存占比。后台日预算默认不限，费用按录入的价目表估算。达到限额后延后可推迟任务，正常对话不受此阈值限制。

| 想做什么 | 入口和边界 |
| --- | --- |
| 调整个人偏好 | [群间偏好](docs/MEMBER_CONTROLS.md) 支持 `/群间偏好 记忆 关`、`/群间偏好 主动 关` 和简短回答等设置。只能修改本人在当前会话的偏好，关闭记忆不会删除旧资料。 |
| 补看讨论和决定 | 安装记忆后用 [补课和事件线](docs/CATCHUP.md) 查询，例如 `/补课 3天 决定`、`/补课 提到我` 和 `/事件线 春游`。结果在本群可见，带发言时间和证据编号。 |
| 投票、报名、待办或值日 | [群事务](docs/GROUP_AFFAIRS.md) 支持 `/群事务 帮助`。名额满后自动候补，只有本人可以订阅提醒。 |
| 维护群规与常见问题 | [群资料](docs/GROUP_HANDBOOK.md) 支持 `/群资料 帮助`。投稿先审核，查询只展示有效版本，待审正文在已登录后台查看。 |
| 处理学习积压 | [学习审核与反馈重试](docs/REVIEW_OPERATIONS.md) 提供按群审阅、归档预览和恢复。提炼失败会冷却、缩批，多次失败后隔离。不会自动通过历史积压。 |
| 检查机器人是否该接话 | [每日参与抽查](docs/QUALITY_SAMPLE.md) 从已有记录抽样，可回到具体决策核查对象和时机。 |

跨媒体资料输入、本地视频帧分析、自主生活联动和公开分享各有独立开关，默认关闭。上一版已有的自主行动和成长设置会保留。已有宿主白名单、账号权限和插件范围共同决定实际可用范围。

## 架构概览（星型 6 插件 + SDK v2）

### 设置入口

| 要做的事 | 从哪里进入 |
| --- | --- |
| 设置接管群、排除群、私聊、仅观察或发言频率 | 群间控制面板 → 系统管理 → 插件设置 → 群聊核心 |
| 调整主动开场、行动权限、生活分享或成长 | 插件设置 → 群聊核心 → 主动发言与成长。运行记录在群间自主查看 |
| 配置召回、学习、作息、表情、生图、Steam 和百科 | 插件设置 → 对应模块。记录审核、图库、日程、绑定和单群偏好留在各自业务页 |
| 检查首次接入、切换模型方案、调整单群覆盖 | 群间核心 → 接入向导、模型中心或群聊与会话 |
| 导出单模块参数、恢复默认值 | 插件设置 → 对应模块 → 备份与重置。分组重置仅在完整分类显示，包含未显示的预留字段 |
| 应用场景预设、备份核心参数及群覆盖和槽位 | 群间核心 → 预设与备份 |
| 维护主人账号 | AstrBot 插件管理 → 群间 · Chat Dynamics → 配置。宿主保留原有接入字段，日常调整建议使用群间面板 |
| 接入 LivingMemory 或兼容插件 | AstrBot 插件管理 → 群间 · Chat Dynamics → 配置 → 外部记忆（只读） |

### 插件包与职责

| 包路径 (`packages/`) | 独立发布包名 | 职责 | 参数定义数（含规划项） |
| --- | --- | --- | --- |
| `packages/chat_dynamics` | `astrbot_plugin_chat_dynamics` | **群间核心**：Filter-First 群聊调度（碎发防抖、对话图与多说话人归属、Jev/LLM 参与决策、拟人分段节奏、并发预算与熔断、独立非 LLM I/O 队列）、可复现决策快照与单变量反事实回放/标注、按需看图工具 `inspect_recent_images`、公共 **SDK v2**、Token 用量统计、统一 Web API 与内嵌 Vue 3 SPA (`pages/dynamics/`) | 194 项 |
| `packages/dynamics_memory` | `astrbot_plugin_dynamics_memory` | **群间记忆**：合并原 `memory` + `learning` + `group_chronicle`，统一 WAL 证据库、混合召回（BM25/FTS5 + 向量 + 重排）、**引用回复记忆自纠错与第三方转述隔离**、时机/内容反馈分离与决策层信号反馈、轻量自然回访队列、审阅/回滚队列、群史记与人物传记、**2D QQ 头像群成员社交关系图（含 `/关系图`）** | 281 项 |
| `packages/dynamics_world` | `astrbot_plugin_dynamics_world` | **群间世界**：合并原 `world` + `horizons`，唯一角色时钟与跨日作息滚动引擎、现实城市地理与双后端 POI/天气（高德优先 / OSM 降级，走独立 I/O 队列）、统一居家与外出位置状态机、礼物与社交圈、可选园艺/料理爱好、分层对话反哺与抉择联动、`visual_media` 随手拍、世界书角色卡及多源见闻空闲深读 | 98 项 |
| `packages/visual_media` | `astrbot_plugin_visual_media` | **群间视觉**：表情包图库（SHA-256/pHash 去重、混合检索、批量粘贴上传）、统一轻量化网格/轮廓切图器、角色参考与一致性校验、多模态生图/改图、提示词模板库、Core 回合附件暂存与回执闭环及配额限流治理 | 114 项 |
| `packages/steam_monitor` | `astrbot_plugin_steam_monitor` | **Steam 监控（可选）**：基于 SDK v2 独立抽取的轻量化 Steam 状态监控插件，支持群成员绑定与轮询、退出防抖通知（经 Core Outreach 统一节流）、成就解锁追踪、游玩时长排行榜、`/steam` 指令、6 个 `steam_*`/`query_steam_playing` LLM 工具，并通过 `before_decision_context` / `before_reply_context` 注入实时游玩感知与游戏百科联动提示 | 33 项 |
| `packages/game_wiki` | `astrbot_plugin_game_wiki` | **游戏百科（可选）**：内置 11 款游戏 Wiki（含《逃离鸭科夫》），支持中英文数据源（BWIKI / PRTS / wiki.gg / Miraheze / Fandom / Liquipedia / Spire Codex）检索、正文清洗与 SQLite 缓存，提供 `/wiki` 指令、`wiki_list_sources` / `wiki_search` / `wiki_get_page` 工具、官方声明式管理页与插件设置集成 | 10 项 |

### 升级与兼容

- 运行时兼容 AstrBot 4.30.5 的 QQ 消息序列化。文字、引用、普通图片、表情按气泡记录平台消息号，结果未确认时不进行盲目重发。
- 群聊表达建议检查反馈、证据和历史版本。私聊生成的建议留在原会话。旧版存疑群梗可以在「群间记忆 → 学习特质、审核与成员 → 仅看隔离群梗」逐个重新提审。重新提审不会公开词条。
- 活跃时段按群和角色单独汇总。原始快照轮换后仍能导出匿名参与标签，清理会话时一并清理。自主生活联动和公开分享保留独立开关。
- 运行完整测试前使用 Python 3.12+ 执行 `python -m pip install ".[dev]"`，前端使用 Node 24 并在 `web` 目录执行 `npm ci`。真实宿主合同测试需要可导入 AstrBot。

### 插件联动

- 反馈按单条消息归属，核心在合并碎片前把判定写入 TurnEvent.metadata.feedback_target。群间记忆用同一判定评估回复，视觉按每张表情的实际回执记分。未引用时仅接受仍在对话中的原对象对纯单图回复的反馈。回复文字、路人插话、重发同一条反应都不会给旁边的表情加分。
- 配套人物画像插件从群间记忆读取当前群、当前角色的成员印象。普通画像与查看画像不发起模型请求。隐私隐藏、保护名单和会话权限优先。特殊模板只读取本人可见发言，不回写普通档案。
- 游戏百科与 Steam 共用 SDK 的游戏目录。自定义 Wiki 在原有配置中增加可选字段 steam_appid，如 "123456"。保存后 Steam 别名查询和游玩提示同步更新。内置游戏先匹配 AppID，再匹配完整名称和别名。卸载百科后，Steam 仍可本地识别内置游戏。修改内置游戏身份请编辑 packages/chat_dynamics/sdk/games.py，来源地址由百科维护。

### 核心特性

- **公共 SDK v2 (`packages/chat_dynamics/sdk/`)**：零重型依赖，提供 `ExtensionHandle`（热重载原子 `dispose()`）、Fail-Open 事件总线（含多扩展并发 `before_decision_context`）与回复管道中间件、独立非 LLM `IORunner`、统一 QQ OneBot 表情发送与回合附件暂存回执、**6 个显式 Opt-In 可插拔策略槽位**（`chat.decider`、`chat.pacer`、`memory.retriever`、`memory.reranker`、`world.horizon_source`、`visual.image_backend`，带熔断自动降级 `"builtin"`）、共享 WAL `SQLiteStore`、资源受限 `LLMGateway`（含跨插件 Token 用量自动归因与估算）、数据驱动 `ConfigSchemaManager` 以及 `PanelRouter`（支持零前端 Declarative Schema Tab 与沙箱 iframe Tab）。
- **统一 Vue 3 控制面板 (`web/`)**：Botanical Paper（亮色）与 Deep Observatory（暗色）双主题，56px 侧边图标栏（按插件 `official` 属性自动归类官方模块，含声明式 `game_wiki`）+ 悬浮毛玻璃顶栏 + `Ctrl+K` 全局命令面板 + 审计日志抽屉 + 防误触安全锁（`SafetyLockBar` / `ConfirmDialog`）。
- **插件设置**统一编辑六个模块的全局参数。共 730 项定义，其中 353 项标为规划中，不进入设置列表或搜索。每个模块先展示 5 到 8 项常用设置，左侧分类可查看进阶项。搜索会跨模块匹配名称、参数名与说明，切换模块前请先保存草稿。
- **自主目标与成长（M1–M18，默认关闭）**。角色可在无人聊天时创作、回顾和探索，遇到新线索可提前回看旧目标。具体反馈、可变的口味和与不同群友的共同经历也能影响它是否接话。草稿默认私藏，群内材料限定原群，长期观点仍需审阅。见 [自主探索指南](docs/AUTONOMY_AGENCY.md) 和 [基础成长指南](docs/AUTONOMY_GROWTH.md)。
- **可复现决策快照、单变量反事实回放与一键标注**：持久化记录全部 `reply`、`wait`、`[SKIP]`（`ambient_self_skip`）及边界 `ignore` 回合的完整历史对话窗口、捕获引用对象、`vibe_mode`/`mpm` 与插件注入摘要；在面板中点击快照即可还原历史现场，支持单变量反事实覆写（切换引用对象/引用原文/@机器人/氛围）并排对比，并提供一键 5 态标注（`该接却没接` / `接错人` / `不该插嘴` / `接得对` / `沉默得对`）与 JSON 数据集导出。
- **引用回复记忆自纠错与反馈防污染闭环**：当群友引用机器人消息进行事实时纠错时，自动关联当次注入的记忆证据——本人事实立即高置信覆盖并更新索引（带可回滚审计记录），第三方转述内容自动降权标记并路由至冲突审阅队列，避免串记忆；同时将时机失误（`timing_miss`）与表达/内容失误严格分流，反哺 Core 决策层自适应调节。
- **全链路 Token 用量统计**：自动追踪 Core/Memory/World/Visual/Steam/Game Wiki 及第三方扩展的 `chat` / `decision` / `rerank` / `embed` 实测或估算消耗，提供按插件、模型、群组（UMO）及趋势柱状图分析。
- **现实生活舞台 & 对话反哺联动**：零首屏重渲染的 SVG/CSS 日夜气象舞台、现实城市坐标与周边真实 POI 日程、统一居家/外出位置状态机、按需分层对话注入与抉择模型感知、联动 `visual_media` 的生活随手拍（未安装自动降级纯文字实况），以及可选开启的园艺/料理爱好。
- **离线 v1 -> v2 无损迁移器 (`tools/migrate_v1_to_v2.py`)**：零运行时耦合，支持 `--dry-run`、`--astrbot-layout`、`--steam-supplement-only`、`--supplement-all`、自动备份与幂等重跑，完整迁移原 v1 全部核心/记忆/世界/视觉及 `dynamics_games` 中的 Steam 监控数据与配置。

---

## AstrBot 安装步骤（推荐）

从 [Releases](https://github.com/ysyhlly/astrbot-dynamics-v2/releases) 下载独立插件包（均为 `astrbot_plugin_<name>/` 根目录结构，可直接通过 AstrBot 面板上传安装或解压至 `data/plugins/`）：

1. **必须先安装核心**：`astrbot_plugin_chat_dynamics.zip`
2. 按需安装官方伴生扩展：
   - `astrbot_plugin_dynamics_memory.zip`
   - `astrbot_plugin_dynamics_world.zip`
   - `astrbot_plugin_visual_media.zip`
   - `astrbot_plugin_steam_monitor.zip`（可选）
   - `astrbot_plugin_game_wiki.zip`（可选）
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

源目录和目标目录应相互独立。先用相同参数加 `--dry-run --json` 核对报告。补充迁移只填缺失的配置键，保留明确保存的关闭、空列表和已清空的接口设置。世界书和角色卡的创建与更新时间支持 Unix 秒数和 ISO 8601。

- 群史按群和旧事件编号查找目标事件。`unresolved_event_hides` 表示无法核实归属的隐藏记录，例如旧迁移只留下导入标记。请在启用群史前用备份核对这些记录，工具不会猜测编号或自动撤销已有隐藏。
- `stickers` 统计新增索引。原件从旧视觉插件数据目录解析，复制到目标插件的 `stickers/`。`sticker_files_copied`、`sticker_files_missing` 和 `sticker_paths_repaired` 分别统计复制、缺件和修复的引用。缺件会保留索引，补齐源文件后可用相同参数重跑。
- 天气设置按角色保留。`unmatched_weather_snapshots` 统计缺少唯一归属或关联信息冲突的快照，这些快照不会写到其他角色名下。

在包含 `data/plugins/` 和 `data/plugin_data/` 的 AstrBot 根目录执行 `python -B <源码目录>/tools/replay_group_context.py`，可只读回放近 72 小时的群上下文选择。工具仅输出汇总计数，没有符合条件的记录时返回 `{"sent": 0}`。

---

## 开发与构建命令

```bash
# 在新的 Python 3.12 虚拟环境中验证普通安装，检查六个插件入口、配置、Steam 模板和面板资源
python -m pip install .
python -m pip check
python -I tools/check_installed_resources.py

# 安装开发依赖。独立插件兼容测试会在子进程中隔离整包，同时保留第三方依赖
python -m pip install ".[dev]"
python -m pytest tests/sdk/test_install_compat.py -q

# 与 CI 一致，在上述专用虚拟环境中卸载整包后测试源码。NumPy 为可选加速依赖
python -m pip uninstall -y astrbot-dynamics-v2
python -I -c "import importlib.util; assert importlib.util.find_spec('chat_dynamics') is None"
python -m pytest tests

# 运行架构护栏与 Ruff 静态检查（单文件 <=600L, main.py <=250L, 零跨插件私有导入）
python tools/check_guardrails.py

# 前端测试、类型检查与构建（输出至 packages/chat_dynamics/web_dist/）
npm --prefix web test
npm --prefix web run typecheck
npm --prefix web run build

# 打包全部 6 个独立 AstrBot 插件目录与 zip（输出至 release_dist/）
python tools/release_split.py --verify
```

## 上线前实机冒烟检查

1. 在 AstrBot 仪表盘打开 `群间 · 控制面板`（Plugin Page `pages/dynamics/`），确认通过 `window.AstrBotPluginPage` 正常加载 `/api/dynamics/capabilities` 与 `/api/dynamics/slots`（零 404/401）。
2. 检查全部 6 个官方页签（`群间核心`、`群间记忆`、`群间世界`、`视觉工坊`、`Steam 监控`、`游戏百科`）、`决策快照回放与标注`、`Token 用量` 及 `插件设置` 均可正常加载与预览。
3. 在 `群间世界` 配置现实城市锚点并刷新周边地点池，确认生活日程、随手拍画廊、礼物列表与可选爱好开关均可正常加载与交互。
4. 在群聊发送普通消息与指令（`/群间`、`/记忆`、`/关系图`、`/视觉帮助`、`/steam 列表`、`/wiki 列表`），确认 Filter-First 不阻断其他无关 AstrBot 插件。

## 文档

- [本地模型档案](docs/MODEL_PROFILES.md) 和 [工具、知识库与 MCP 权限](docs/TOOL_CAPABILITIES.md)
- [用量与预算说明](docs/USAGE_POLICY.md) 和 [语音、文档及视频输入](docs/MEDIA_INTAKE.md)
- [架构设计与 SDK v2 契约](docs/ARCHITECTURE_V2.md)
- [自主性系统实施契约（Autonomy）](docs/AUTONOMY.md)
- [自主生活与群间世界联动](docs/AUTONOMY_LIFE.md)
- [自主探索、相处方式与私人生活（M10.5–M18）](docs/AUTONOMY_AGENCY.md)
- [第三方扩展开发指南](docs/EXTENSION_GUIDE.md)
- [开源协议 (MIT)](LICENSE)
