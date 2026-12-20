# 群间自主性系统（Autonomy）· 实施契约

> 状态：2026-12-14 已批准的全周期计划落库版。本文是实现契约；随里程碑更新。总路线：M0 基线 → M1 自主底座（v0.1，对应阶段 1–3）→ M2 群感 → M3 持续生活 → M4 行动半径 → M5 长期人格（v1.0）。
> 2026-12-16 更新。本机 AstrBot 实例已有影子和正式周期记录，本次保留原有 live 设置。长期观察与分阶段发布门槛仍需单独验收。

## 自主目标与成长

基础成长见 [M5.5–M10 指南](AUTONOMY_GROWTH.md)，多步探索、反馈、相处方式和自我认识见 [M10.5–M18 指南](AUTONOMY_AGENCY.md)。下文保留早期契约。新安装时自主成长和自主探索均默认关闭。

## 这次更新如何影响使用

在「群间 · 控制面板」打开「群间自主」，可以查看角色下次考虑行动的时间、最近选择、候选、可用群和回应依据。下次考虑时间不是发言计划。当天没有主动消息也可以是正常结果。

- 关闭后停止新周期。影子模式只预演选择和可选草稿，既不发送，也不领取、放弃或推迟正式念头。标注与演练日志仍会保存。导出影子记录会自动过滤掉正式周期。
- 正式模式的「立即考虑」可能真的发言。已有群范围、日上限、同群间隔和世界作息都有效。已开始的新聊天、失效的回访、阅读撤审和模式切换都会阻止待发文案。跨午夜仍检查最短间隔。
- 新的主动开场和短时补充共用投递检查。只想翻一下群聊时可以只看不发。角色卡的喜好进入选择和起草，想做的事情不能写成已经发生。补充和追问须和原事有关，重复文案、明显跑题和模型选择跳过都会保持沉默。
- 多群选择只向模型提供受限话题的编号、类型和适用范围。回访原文留到选定目标群后使用。转述过的聊天片段不会进入角色全局见闻。重复群话题只能增强已有的独立兴趣。拒绝或同群连续未确认接话会降低打扰。
- 阅读只在存在相关未读候选时提供「续读」。匹配是对有限候选标题和摘要的本地文本比较，可能漏掉同义表达。真正阅读沿用间隔与日上限。只有审核通过且和所选资料相符的笔记才能推进线程，保留笔记编号和可见内容范围。
- 自主模型调用排在后台。后台最多等 110 秒获得额度，单次模型生成仍限 20 秒。额度不足或前台抢占时，同一角色 15 分钟最多两次短退避，之后恢复常规周期。只对本地指定 Qwen 的自主行动选择单独设置短输出，普通回复、普通参与抉择和全局提供商设置不变。
- 已送出后按实际发送时刻开启 30 分钟观察。优先认平台消息编号，缺少编号时可比对明确引用机器人原文。非引用只保守考虑前两分钟内首条点名且话题匹配的接话。明确拒绝单列，触发当日退避。未能归因不等于没人感兴趣。旧版仅有群活跃时间的记录保留，单独列示，不用于新回应率。
- 反馈、兴趣和主题核对不额外调用模型。任务可以在没有适合发言的群时选择自己的活动，仍须角色有接管群、处于可活动状态且保有行动额度。

### 如何核验

在项目根目录运行 `python -m pytest -o addopts= -q` 和 `python tools/check_guardrails.py`。前端使用 `npm --prefix web test` 和 `npm --prefix web run build`。跨插件隔离用例在 `tests/chat_dynamics/test_autonomy_live_regressions.py`，使用临时数据库和内存发送器，不连接群聊。

检查线上时先确认 `core_kv.full_config` 中的运行覆盖值，再看 `autonomy_cycles` 的模式、触发源、候选、调用数、结束时间和原因。结合 `autonomy_outcomes` 的信号与 `token_usage_log` 的调用记录核验。静态配置文件里的默认值不能单独代表当前运行模式。

## 1. 不变量

- 任何主动发送都必须经过：状态快照 → 候选/意愿 → 确定性门槛 → 决策（含 `stay/observe/defer/drop/rest`）→ 记录。不允许「群冷了就发」的独立触发器。
- 所有外发都调用 `CoreDialogueScheduler.send_proactive_outreach()`，沿用现有 scope / cooldown / 小时配额 / pacer / 中间件 / 审计。
- 单一意图账本：World 的 `outreach_intents` 原地演进；Memory 的 `followup_cues` 只是只读候选，不另建挂念表。
- 单一投递口；正常回复链路不加 await、不共享回复预算。
- 默认 `autonomy_mode=off`；`shadow` 模式发送数恒为 0；`live` 必须白名单 + 日配额 + 可一键回滚。
- 每个角色有自己的周期。主心跳经 `autonomy_service.kick()` 启动至多一个后台任务，内部按角色去重和检查到期时间。多群共用角色状态，私聊角色和未绑定群聊的默认角色不会额外空跑。
- 隐私硬过滤：Intent 的 `audience_scope` + `target_umos`。A 群专属来源的内容不能成为 B 群的候选。
- 生活事实必须能溯源：life_event / reading note / memory cue / message id；没有来源的主观感慨可以，但不能编造经历。

## 2. 归属与模块

| 模块 | 职责 |
|---|---|
| Dynamics World | `AutonomyState`（无聊/社交欲/好奇/专注，复用 `clock.body.energy` 与 `clock.mood`）；`IntentManager` 意图账本；`life_threads`（M3） |
| Dynamics Memory | 只读候选接口（`followup_cues` 等 + 隐私过滤）；长期人格学习（M5） |
| Horizons（World 内） | 阅读审核通过 → 创建/强化 Intent；兴趣热度与来源 |
| Chat Dynamics | `AutonomyService`（persona 级周期）、`ProactiveDecision`（门槛 + 轻量决策 + 选群）、文案生成、投递、结果回收、日志/配额/API/UI |
| WebUI | 新 official tab `autonomy`：状态、cycle 日志、意图、影子标注与导出、开关 |

新增核心能力命名：`AutonomyService`（core）、`IntentManager`（world）、`ProactiveDecision`（core）。

## 3. 数据模型

### 3.1 World DB schema v6（`dynamics_world/dynamics_world.db`）

新表 `autonomy_state(persona_id TEXT PK, state_json TEXT NOT NULL, updated_at REAL NOT NULL)`。
`state_json`: `boredom`, `social_drive`, `curiosity`, `focus` 各 0–100，`settled_at`, `reason_codes[]`。
精力复用 `clock.body.energy`，心情复用 `clock.mood`；`share_drive` / 挂念由活跃 Intent、`followup_cues` 的 heat 与到期时间派生，不重复存标量。
结算：纯函数、有上下限；惰性补算 + 最多每 5 分钟落库一次；睡眠/忙碌/专注/阅读/聊天各自影响增减；系数放 defaults.py。

`outreach_intents` 原地扩展（保留旧列）：`kind, source, source_ref, audience_scope, target_umos_json, payload_json, heat, dedupe_key, updated_at, defer_count, next_consider_after, last_considered_at, drop_reason, claimed_at, claimed_by, sent_at, sent_umo, fail_count`。
状态机：`pending → claimed → sent`；`pending/deferred → dropped|expired`；`deferred → pending`；`claimed → pending`（租约过期或失败 <3 次）/ `dropped`（≥3 次）。租约 5 分钟；`dedupe_key` 去重；`expires_at=0` 永不过期；旧 `cancelled` 保留给手动取消。
迁移：schema 5→6；旧 pending 未过期意图 → 严格的单目标意图（`target_umos_json=[target_umo]`，`source='reading'` 当有 `source_event_id`）；**改写 `save_outreach` 为显式列名**（旧 INSERT 无列名会被新列打断）。迁移前备份；回滚 = 恢复备份。

### 3.2 Core DB schema v4（`chat_dynamics.db`，经 `SessionStore._apply_schema` 引入 `store/autonomy_schema.py`）

- `autonomy_cycles(cycle_id PK, persona_id, started_at, finished_at, trigger, mode, state_json, candidates_json, action, intent_id, umo, reason, decision_json, llm_calls, tokens_in, tokens_out, latency_ms, label, label_note, created_at)`
- `autonomy_outcomes(cycle_id PK, umo, intent_id, sent_at, window_ends_at, outcome, outcome_at, detail_json)`，outcome: `replied|reacted|ignored|negative`
- `autonomy_quota(umo, day, sent, attempts, ignore_streak, last_attempt_at, PRIMARY KEY(umo,day))`
- `autonomy_runtime(persona_id PK, next_due_at, last_cycle_at, updated_at)`
- cycles 默认 30 天滚动保留（可配）；outcomes 长期保留。

### 3.3 Core 新配置（defaults.py / _conf_schema.json / config_schema.json）

| 键 | 默认 | 含义 |
|---|---|---|
| `autonomy_mode` | `off` | off / shadow / live |
| `autonomy_groups` | `[]` | 空 = 沿用接管范围 |
| `autonomy_daily_limit_per_group` | `3` | 单群每日主动开场上限（0 合法） |
| `autonomy_min_gap_minutes` | `120` | 同群两次主动的最小间隔 |
| `autonomy_interval_min_minutes` / `max` | `20` / `60` | 清醒时 person 级考虑的 jitter 区间 |
| `autonomy_ignore_streak_limit` | `2` | 连续冷场达到则当天不再主动开场 |
| `autonomy_allow_low_info` | `true` | 允许无明确话题的短句/冒泡 |
| `autonomy_shadow_generate_text` | `true` | 影子模式是否生成候选文案 |
| `autonomy_provider_id` | `''` | 留空走现有 provider 回退链 |
| `autonomy_quiet_hours_follow_world` | `true` | 跟随 world quiet_hours/timezone |
| `autonomy_journal_retention_days` | `30` | cycle 日志保留 |

算法系数（decay/阈值）放 `defaults.py`，不进 UI。

## 4. 周期与动作

```text
60s core 心跳 → step(now) → 该 persona 到期？
  → world 状态（惰性结算）→ 确定性门槛（开关/时间/群/配额/退避/正在聊天）
  → 候选池（意图账本 + memory cues + world 生活/阅读 + 新念头）
  → 无候选且驱动不过阈值：记 no_action 日志，结束（0 LLM）
  → ProactiveDecision（轻量 JSON 决策）：stay | observe | speak | defer | drop | rest
  → speak：生成文案 → 再校验 → send_proactive_outreach → mark intent sent
  → 记录 outcome 观察窗 30 分钟 → 有人回/被无视/负反馈 → 更新状态与退避
```

动作：`stay` 继续手头事；`observe` 看一眼群不发言；`speak` 主动开口；`defer` 以后再说；`drop` 算了；`rest` 休息。
来源分类：`reading` / `memory` / `life` / `group` / `spontaneous` / `manual`。

## 5. API 契约

- World: `GET /api/dynamics/world/autonomy/state?persona_id=`；`POST .../state`（reset/adjust）；`GET .../intents?persona_id=&status=`；`POST .../intents`（create/claim/defer/drop/restore）。旧 `/outreach` 保留。
- Memory: `GET /api/dynamics/memory/autonomy/candidates?umo=&persona_id=&limit=`（只读，按 umo/persona/隐私过滤）。
- Core: `GET /api/dynamics/core/autonomy/overview`；`GET .../cycles`；`GET .../cycles/{id}`；`POST .../run_now`；`POST .../label`；`GET .../export`；`POST .../mode`。
- 管理命令：`/dynamics autonomy status|off|shadow|live|now`（复用管理员守卫）。

## 6. 观测与发布门槛

- 每周期一行 journal，理由码：sleep / busy / quiet_hours / quota_full / ignored_twice / no_candidate / below_threshold / shadow / provider_error / bad_json … 面板可解释「为什么没说」。
- 指标：主动投递命中率（30 分钟内回应 ÷ 发送）、冷场率、负反馈率、每群每日主动数、autonomy token、普通回复 p95 首字延迟。
- 影子样本标注：该发 / 不该发 / 时机不对 / 内容不行；导出 JSONL。
- M1 门槛：影子 7 天 0 发送 + ≥20 条标注复盘 → 1 个白名单群 canary（日 ≤1，间隔 ≥4h）7 天 → 放宽到日 ≤3 / 2h。
- 每版先 shadow → canary → 放量；失败回 shadow。

## 7. 里程碑

| 里程碑 | 阶段 | 版本 | 结果 |
|---|---|---|---|
| M0 | 基线 | — | 护栏/CI/文档/基线 |
| M1 | 1–3 | v0.1 | 自主状态 + 意图 + 群聊主动消息 + 补充/延迟/追问 |
| M2 | 4 | v0.2 | 群感、反馈、疲劳、兴趣迁移 |
| M3 | 5 | v0.3 | 持续生活 threads、自主阅读 |
| M4 | 6 | v0.4 | action registry、工具、创作、跨天计划 |
| M5 | 7 | v1.0 | 反思、立场、人格成长（可回滚） |
| M5.5 | 反馈 | 扩展 | 行动结果、自动反思与正常对话 |
| M6 | 自主目标 | 扩展 | 提出、改写、合并、暂停和放弃 |
| M7 | 成果 | 扩展 | 组合行动、项目与私藏作品的版本 |
| M8 | 生活习惯 | 扩展 | 偶然联想、跨天重复和淡出 |
| M9 | 观点 | 扩展 | 新观点、变更、审阅与回滚 |
| M10 | 方法 | 扩展 | 根据已验证成果提炼方法，可选择不学习 |
| M10.5 | 决策与预算 | 扩展 | 本轮可用选项、成长预留及目标调度 |
| M11 | 注意力 | 扩展 | 根据意愿、线索和到期时间回顾，保留独处及各群轮换 |
| M12 | 具体反馈 | 扩展 | 关联投递版本、原群和可复核证据，尊重后续拒绝 |
| M13 | 参与抉择 | 扩展 | 本地关联可用经历，保留接话与沉默的选择 |
| M14 | 日常主见 | 扩展 | 可修改、可淡出、可放下的口味和短期倾向 |
| M15 | 共同经历 | 扩展 | 按本群同一成员的真实对话匹配相处方式 |
| M16 | 多步探索 | 扩展 | 逐步核验结果、组合能力、布置藏品、自选合适的群 |
| M17 | 私人生活 | 扩展 | 独处时可无目标随写、回看、改写或舍弃 |
| M18 | 自我认识 | 扩展 | 根据不同的实际成果形成、修正或放下行为倾向 |

## 8. 实现进度（随里程碑更新）

- M0：已完成。护栏、CI、契约文档、基线测试全绿。
- M1：代码与自动测试完成；已实现 autonomy_state / 意图账本（World schema v6）/ AutonomyService（Core schema v4、60s 心跳）/ 消息投递与 outcome / postscript / Memory 候选接口 / 群间自主面板 / /dynamics autonomy 管理子命令。本机实例已有影子与正式记录，观察期验收独立进行。
- M2：代码完成（待真实数据验收）。Core schema v5 的 `autonomy_group_profile`：近 14 天回应率、30 天活跃时段直方图、15 分钟活动量与社交疲劳；候选群按 readiness score 排序并跳过 fatigued 群；重复群话题可以增强已独立建立的 World 暂存兴趣并提升 curiosity；面板展示群感摘要。World 群间见闻的 staged_interests 会注入决策 prompt：有见闻兴趣时，有效好奇心驱动 = curiosity + min(30, 15 × 最高衰减热度)，即使低于基础阈值也会允许一次决策；面板显示前 5 个见闻兴趣。自主决策 LLM 使用 `decision_llm_provider`（不是 DecisionProvider 的 `decision_provider`）。
- M3：代码完成（待真实数据验收）。World schema v7 `life_threads`；`LifeThreadService` 与 `/api/dynamics/world/autonomy/threads`（create/advance/pause/resume/complete/drop）；Horizons 阅读自动登记并带 watch_mode/evidence；`LifeThreadService.decay` 热度衰减自动 paused；`pursue` 决策选择有后续资料的线程，阅读通过审核后凭笔记编号推进；面板展示持续生活线程。
- M4：代码完成（待线上灰度）。`autonomy_actions` 注册表与风险级/预算/每日上限；`act` 决策（action_name/action_query 严格校验）。行动：`read_horizons`、`wiki_search`（只读）；`take_snapshot`、`reflect`（72h 低频反思）、`continue_project`（续写创作项目）、`plan_tomorrow`（明日日程，写 World schedule）。写入类受 `autonomy_actions_write_enabled` 控制；成功动作写 core audit；面板有 act 标签。轻互动由 `speak` 的 `autonomy_allow_low_info` 承担（未新增平台表情反应 API）。可选第三方 action_source 槽位未做，保持仅注册表内动作。
- M5：代码完成（待 30 天观察）。Memory schema v7 `persona_stances` / `persona_stance_revisions` / `persona_reflections`；`persona_growth` 服务：立场、修订提案进入现有 review_queue（kind=persona_growth）、批准应用、版本历史与回滚、低频自动反思（72h 最小间隔）、证据必填、红线检查、7 天最多 2 次已批准修订。extraction 审核/回滚已分流；API `/api/dynamics/memory/persona_growth/*`；AutonomyView 展示长期人格卡。
