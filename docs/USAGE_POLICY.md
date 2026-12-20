# 群间 v2 用量接口

Core 创建 UsagePolicy(token_store, context)，在实际 handle.hub.llm 上调用 policy.bind(gateway)，退出时 policy.close()。保留原有 set_usage_listener(token_store.record) 也只写一次。入站校验后、抉择前调用 policy.note_message(umo, msg_id)，同一 UMO 同一天按平台消息 ID 摘要去重，不传原文，缺 ID 跳过。所有方法同步，report 建议转线程。

## settings() 和 configure(payload)

返回完整配置。提交顶层部分更新，各字段整体替换，非法输入抛 ValueError。以下为默认值。

```json
{
  "global": {"tokens": 0, "cost": 0},
  "per_umo": {"tokens": 0, "cost": 0},
  "overrides": {},
  "near_ratio": 0.8,
  "cooldown_seconds": 300,
  "prices": []
}
```

- global 为全局后台日限额，per_umo 为每个 UMO 的独立后台日限额，overrides 形如 {"平台:类型:群号":{"tokens":50000,"cost":2.5}}，替换该 UMO 的默认值。0 表示不限。cost 全部以人民币元计。near_ratio 大于 0 且小于 1，cooldown_seconds 为正整数秒。
- prices 每项形如 {"provider_id":"p","model":"m","input":2,"cached":0.5,"output":8}，精确匹配，单价为元/百万 Token。cached 可省略，其他单价必填。修改只影响新记录。费用全部是按配置推算的估值，无法对账外部账单。未知费用为 null，不按免费处理。

## report(umo="")

返回 {day, start_at, end_at, umo, currency, summary, by_umo, by_model, budgets, settings}。day 为服务进程本地 YYYY-MM-DD，起止为 Unix 秒，左闭右开，currency 固定 CNY。空串查询全局，指定 UMO 时筛选统计，仍保留全局预算。

summary 为下列字段的对象。by_umo 为数组，每项增加 umo 和 budget，包含只有入站消息的群。by_model 为数组，每项增加 provider_id、model、call_type、locality、background，无消息指标。locality 取 local、remote 或 unknown，表示直接连接的端点，代理上游未知。background 为 true、false 或 null（历史未分类）。

- calls、success_calls、error_calls、estimated_calls、unknown_usage_calls、legacy_calls 均为次数。
- prompt_tokens 包含 cached_tokens，completion_tokens 为输出，total_tokens 包含报告的额外用量。estimated_tokens 为其中的估算量，reported_tokens 为提供方报告量。cache_known_calls 为明确提供缓存计数的次数，cache_hit_ratio 为这些调用的缓存输入占输入比例，0 到 1，无分母为 null。
- estimated_cost 是已知估算费用之和，无已知费用为 null。unknown_cost_calls 为无法定价次数。background_tokens、background_cost、background_unknown_cost_calls 为后台子集。
- messages 为已去重入口消息数，message_coverage 为 partial 或 tracked。旧记录无入口数据时不回填。tokens_per_1k_messages、cost_per_1k_messages 为每千消息用量和估算元，分母缺失或覆盖不完整时为 null，费用不全时费用指标也为 null。

budgets.global 和 budgets.umo（全局查询时后者为 null）及 by_umo[].budget 均为 {tokens, cost, used_tokens, used_cost, unknown_cost_calls, ratio, state}。ratio 取启用的两项使用比例最大值，可超过 1，未启用为 0。state 取 unlimited、normal、near、paused。任一作用域达到限额即暂停可延后任务。未知金额不参与金额比较，建议同时配置 Token 限额。

## 准入和统计边界

- 按 SDK 后台执行上下文归类，另计 Core 自主调用。抉择和接话对象分类始终归前台。后台用量可包含 embed、rerank 和自定义调用，缓存复用未调用模型时不增加调用数。直写的 JEV 记录也走同一计价逻辑。独立调用可使用 gateway.record_usage(background=True, cached_tokens=..., ...)；已由网关跟踪的后端请用 capture_provider_id / capture_raw_response，避免再次手动记账。
- 仅在可延期工厂启动前检查。内置项目包括 dynamics_memory 的 memory-extract、feedback、impression，dynamics_world 的 world_idle_read、world_schedule 和 visual_media 的 persona_review、persona_retry。世界空闲阅读和视觉档案任务会传入所属会话，同时检查全局与会话预算。世界作息排程及无会话来源的任务只查全局。新任务可显式调用 submit_background(..., deferrable_umo=umo, on_drop=release)，传空串表示仅检查全局。勿给显式请求、纯 I/O 或投递任务传此参数。缺 UMO 的账目在 by_umo 中以空串和 budget=null 标识。
- near 时每个触发阈值的作用域在冷却窗口内最多启动一次。暂停或限频调用一次 on_drop 清理占位，计入 gateway.stats().bg_deferred，等待业务下次调度，不伪造响应或失败。已启动的任务、批内多次调用及并发在途请求可越过阈值。数据库准入异常时记录警告并放行。账本重置会同时清空入口分母和冷却，保留设置。
- 按网关可见的一次逻辑调用和宿主回传用量统计，无法拆分宿主内部重试或工具循环。仅有总量时不猜输入输出。总量与分项不符、缓存差价未知且影响金额、失败无用量时费用未知。未配置 cached 且缺缓存数据时按统一输入价估算，明确有缓存且未配置缓存单价时金额未知。调用来源 usage_source 为 reported、estimated、unknown 或 legacy。历史查询 query_stats().recent 增加 usage_source、cached_tokens、estimated_cost、locality、background。
- local 表示回环地址、host.docker.internal 或已知本机重排服务，其他可解析主机（包括局域网其他机器）为 remote。无法确定时为 unknown，不保存 URL。记录的是服务进程所见端点。按入口接入后可观察的消息计算，tracked 不保证服务离线期间或接入前的消息完整。
