# 工具声明、发现和群内检索

## 面板接入

在 Core 的面板处理函数中调用同步函数。传入 AstrBot Context 即可。

```python
from .services.reply_tools import list_tool_capabilities

rows = list_tool_capabilities(self.context)
```

返回可直接序列化的列表。每行包含公开工具标识 `name`、`source`（host / extension / mcp）、`active`、`access`、`egress`、`cost`、`requires_authorization`。范围包括知识库、记忆、当前网页搜索和 SDK 声明。active 只表示注册或检索接口存在，不代表特定用户获准、知识库已绑定或操作一定成功。未声明的任意工具不展示。清单不运行授权回调，不返回会话、服务地址、资源键、密钥、描述、例句、参数或召回内容。工具名应为公开稳定标识，禁止嵌入私密数据。在「接入向导」中查看，数据来自 GET /api/dynamics/core/launch 的 tools 字段。

## 第三方与 MCP

扩展先在宿主注册工具，再通过现有 ExtensionHandle 声明语义和策略。一个资源对应一种操作，读写混合工具按写操作处理。以下示例假设扩展已有同步本地权限表 acl，并且宿主工具只接受 ticket 一个参数。

```python
from chat_dynamics.sdk import ToolCapability

def authorize(scope, args):
    if not acl.can_close(scope.umo, scope.sender_id):
        return False
    if args is None:
        return True
    ticket = args.get("ticket")
    return (set(args) == {"ticket"} and isinstance(ticket, str)
            and scope.request == "关闭工单" + ticket
            and acl.owns(scope.umo, scope.sender_id, ticket))

remove = handle.register_tool(ToolCapability(
    name="close_ticket", purpose="关闭本人提交的工单",
    keywords=("工单",), description="仅关闭本人在当前会话的指定工单",
    examples=("关闭工单123",), operations=("关闭",),
    access="write", egress="local", cost="low",
    resource_key="plugin/tickets/tools/close_ticket",
    available=lambda scope: acl.enabled(scope.umo), authorize=authorize,
))
```

- `resource_key` 必须匹配宿主权限代理的 `resource_ref.key`。MCP 使用宿主给出的 `mcp_servers/<源标识>/tools/<原始工具名>`，name 使用模型可见名。仅无资源键的旧宿主可省略该键。需要受信任扩展代为声明 MCP，宿主描述本身没有授权效力。
- 默认 read、local、low。cost 可取 low / medium / high。write 必须声明 operations。write、external 均需明确请求、发言人和 authorize。external 还要求同一子句明确要求联网或外部查询。扩展必须如实声明外发和写入，校验全部实参、目标、所有权及会话，不能依赖模型填写的身份。
- available 和 authorize 是同步本地回调。authorize 在候选阶段接收 None，调用阶段接收实参副本，只有 True 放行。异常、异步回调、停用、原始 handler、后台任务及资源不匹配均拒绝。宿主权限代理保留，调用前再次检查，单轮写入至多尝试一次。
- 按当前发言人的肯定请求判定。停止、撤回、转述、引用、图片内容、系统唤醒、旁听不授予扩展。先匹配操作和领域词，再用本地同义词与用途、描述、示例的相邻字词重合度排序，平分时优先低成本，最多选一个扩展。无向量服务调用。识别范围受词表限制。
- remove() 可重复调用。handle.dispose()、同插件重新注册和 hub.reset() 清除声明。已生成的工具调用也检查原声明是否仍然有效。扩展请复用现有 handle，重复注册同一插件会卸载旧句柄。

## 知识库与边界

群规、群公告、入群须知优先检索当前会话知识库，群记忆使用记忆及群史工具，日报沿用专用读取工具。补课、事件线和群内提及等请求禁止网页搜索或第三方扩展。命令处理由对应模块负责。引文中的群内主题可阻止外发，不能单独授予查询。

AstrBot 4.30.5 的 tool_loop_agent 不自动执行主代理知识库流程。适配层通过 get_config(umo=ctx.umo) 获取 kb_names，按宿主融合、最终条数和稠密权重调用 kb_manager.retrieve。只采用 results 中匹配绑定名称或 ID 的片段，最多三条，每条 600 字，按本次请求编号。忽略混合 context_text，不向模型附带路径、库标识或原始配置，不写入历史或训练提示快照。无绑定、无匹配来源、异常、超时、事件来源不符时不扩大检索范围。没有 kb_manager 的兼容宿主可使用已注册的 astr_kb_search。

真实宿主的群内查询需要可核验的本地回复服务，远端或无法识别的回复服务会得到固定提示。检查宿主知识库的嵌入和重排端点，跳过远端后端。部署方应确保各 UMO 绑定正确，宿主共享同一库意味着共享其中资料。该限制只覆盖这里的回复适配和工具选择，其他插件、上游决策和既有记忆工具的内部网络行为需分别审计。
