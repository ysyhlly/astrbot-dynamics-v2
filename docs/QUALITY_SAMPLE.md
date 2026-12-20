# 每日参与抽查

管理员展开「每日参与抽查」，按北京时间选择决策日期。默认今天、12 条。先核对触发内容和回放，再点标签直接确认。证据不足用「下一条」跳过。已标项在这里只读，改标或清除沿用决策回放。等待、自弃都按当次未接话处理。只评估参与决策，不能据此推断消息已送达。

## 接入

- 在 CoreWebHost._register_routes 中与 bind_graph_review 同级调用 `bind_quality(self)`，从 `.services.quality_sample` 导入。现有回放标注方法、成员偏好和 SDK 路由保持可用。
- 在 CoreDecisionsGraphTab.vue 引入同目录的 QualitySample，在工作台顶部放置 `<QualitySample :api-prefix="apiPrefix" />`。组件默认折叠，展开自取，收起清空。外部已打开的回放需要刷新才能看到新标签。
- 也可在本地调用 `await quality_sample(host, {"date": "2026-12-20", "umo": "qq:GroupMessage:111", "limit": 12})`。无需定时任务、模型或新表。

## 接口

`GET /api/dynamics/core/quality-sample` 接受可选 date（YYYY-MM-DD）、精确 umo、limit（1 至 50）。省略 umo 时在接管范围内轮抽。响应包括 date、items、show_content、warning、sample（精选）、population（当天可审去重快照）。每项含 decision_id、room、time、action、direct、speaks、stratum、label。正文允许显示时另有 text。

`POST /api/dynamics/core/quality-sample/label` 使用相同日期和筛选条件，附加 decision_id、当前 action、label、布尔 confirmed。示例仅用于合成数据。

```json
{"date":"2026-12-20","decision_id":17,"action":"ignore","label":"should_have_replied","confirmed":true}
```

服务端重取样本并核验权限。仅允许首次确认，带备注的记录留给回放处理。调用现有 post_decision_snapshot_label 及其审计和归档触发器，只回传 ok、decision_id、label。失败后刷新核对。旧回放接口本身的权限行为不在本次变更内。

## 怎样读统计

| 线索 | 抽查重点 |
| --- | --- |
| miss | 被点名、明确回复机器人或路由指向机器人后沉默 |
| silence | 其他沉默，包括正常旁听 |
| target | 未明确点名机器人，有引用作者、提及或其他对象线索时接话 |
| interject | 其他未点名接话 |
| direct | 明确点名或回复机器人后接话 |

线索不预填结论。沉默可标该接没接或正确沉默，发言可标不该插嘴、接错人或接得对。sample 和 population 分别返回以下指标。

- total 为各自分母，reviewed 为已有人工标签的数量，coverage 为 reviewed / total。
- label_counts 分列五种标签。errors 合计 should_have_replied、should_not_reply、wrong_target。error_rate 为 errors / reviewed。分母为零时比率为 null。
- 同一 UMO 和消息 ID 只留一条，优先已有标注，再取最新决策 ID。无消息 ID 时按发送者、精确时间、触发文本合并。归档按 UMO 和决策 ID 关联，标签冲突跳过。轮转后只剩归档的记录缺日期与身份，无法复核当前隐私，不计入日统计。
- 每轮每个活跃 UMO 最多取一条，优先已选较少的层，再优先当天较稀缺的层，用日期、UMO、层和决策 ID 的稳定摘要打破平局。候选不变时顺序可复现，标注不换题。新消息、快照轮转、权限和决策变化可能改变名单。同群拆成多个 UMO 时按会话分别轮抽。
- **快照采集本身已有选择偏差，精选和人工挑选会进一步放大偏差。错误率只描述已核样本，不能代表全群。** 不混入记忆反馈自动评价，不自动训练或发布。

## 隐私与验证

仅处理可识别且当前接管的群聊，排除私聊、会话群号冲突及无法解析的参与者结构。按精确 UMO 复查 SDK remember 退出名单，覆盖发送者、引用作者、提及、路由对象和历史成员。记忆插件注册时通过 SDK 查询配置和该群隐私隐藏名单，查询失败拒绝抽查。插件缺席时只能核验核心偏好与群范围。

默认不传正文、原始 UMO、成员 ID、姓名、历史、引用正文、备注或原始决策。每日群代号只用于分辨会话，不能视为强匿名。仅 console_show_message_content 严格为 true 时显示最多 240 字触发文本，正文可能含自由输入的个人信息。切换日期或刷新会重新检查权限。

```powershell
python -B -m pytest -p no:cacheprovider -o addopts= -q tests/chat_dynamics/test_quality_sample.py tests/chat_dynamics/test_participation_archive.py
```
