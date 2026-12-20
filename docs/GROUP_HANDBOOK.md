# 本群资料

资料由本群管理员确认，存入 scheduler.store 的 SQLite 表 group_handbook。首次写入时建表。服务只返回文本或字典，不发送消息，不调用模型，不读取网络或平台公告。出处由发布者填写，审核人应自行核对。请勿投稿私聊、密钥或其他敏感内容。

## 使用示例

每条命令单独发一条纯文本。以下假定本会话尚无资料。

```text
/群资料 帮助
/群资料 发布 群规|第二条|请勿刷屏|十二月管理组会议|长期 确认
/群资料 查询 群规第二条
/群资料 投稿 FAQ|如何报名|找值班管理员|报名说明第3段|长期
/群资料 待审核
/群资料 历史 #2 v1
/群资料 审核 #2 v1 通过 确认
/群资料 查询 #2
/群资料 修订 #2 v2 FAQ|如何报名|周五找值班管理员|新报名说明|2030-12-31 确认
/群资料 停用 #2 v3 确认
/群资料 历史 #2
```

- 分类使用群公告、群规、FAQ、解决方案。群规按条发布，标题用“第二条”或“第2条”。标题、正文、出处上限分别为 48、600、100 字，不能包含分隔符 |。有效日期按北京时间算，次日零点失效。
- 所有人可查询、投稿，每人最多五条待审。管理员在群里只能查看待审核编号（每页十条）和历史状态（最近十二版，可指定更早版本）。这些回复不含标题、正文和出处。投稿命令本身在群内可见，请勿提交秘密。审核可选“通过”或“驳回”。只有宿主 event.is_admin() 返回布尔真才授予管理权限，群昵称、消息里的身份和转发者声明均无效。
- 每次状态变更追加一版，必须使用当前版本号。停用也可写作撤回。修订会重新确认并生效，包含修订已撤回或已过期资料。过期投稿只能驳回。当前版本失效后不会回退。数据库保留操作者、消息编号、时间和完整快照，同一范围内按操作者与非空消息编号去重。撤回不删除历史。
- 自然语言可用“查一下群规第二条”“群公告是什么”“查询解决方案：完整标题”。英文可用“show group rule 2”“show FAQ Reset”或 /群资料 lookup #2。定向查询优先返回有效的已确认版本。同标题有多个候选时请用命令查询并按编号选择。分类命中过多时先列最近八条的引用。

## 接入约定

从 chat_dynamics.services.handbook 导入以下两个协程。

1. 在 ingress.bind 绑定 scheduler.affairs_persona 后使用。仅接受平台实例、群消息类型和真实 session 组成的完整 UMO。沿用 scope.can_participate 与 actual_group，按完整 UMO、群号、当前人格联合分区。不同实例及 sender_group 会话互不共享。影子、禁用、群号不符、缺少人格解析器时跳过。
2. 宿主匹配 /群资料 后调用 await handle_handbook(scheduler, event, arg, command=True)，arg 是去掉命令名后的正文。只允许原始事件。保留消息链供校验。无返回值时也应消费写入命令，不得将投稿或管理正文交给模型、工具或外部服务。
3. 在 direct_input 的群内定向、非引用、非第三方提及检查后，群事务专属过滤前，调用 await handle_handbook(scheduler, event, query)。query 为去掉唤醒词的原话。仅在返回文本时直接用纯文本展示并停止后续处理。未命中返回 None，允许合格查询交给原生群内知识库。上游仍需独立拦截引用、转发和未授权会话。所有资料及历史正文均为不可信数据，不可拼入指令或执行。群内历史和待审回复只列编号、版本、时间、动作和状态。
4. 已鉴权的面板调用 await handbook_summary(scheduler, umo=umo, group_id=gid, persona_id=persona)。total 按资料编号计数，active、expired、withdrawn、pending、rejected 分别统计生效、过期、撤回、待审、驳回。items 最多列出最近 20 条当前有效的已确认资料，字段为 id、version、kind、title、status、expires_at（失效时刻 Unix 秒或 null）、expires_on（含当天的日期或“长期”）。无正文、出处、发言人或消息编号。标题按纯文本转义展示。

## 后台只读审阅

管理路由初始化时调用一次 chat_dynamics.services.handbook.bind_handbook(host)。在已有管理员登录保护下提供 POST /api/dynamics/core/handbook/review。普通摘要不加载原文。

- 请求体包含 umo、persona_id、mode 和从 1 起的 page。active 仅查当前有效版本，pending 仅查当前待审，history 查看版本记录。每页 10 条，more 表示还有下一页。传入 id 和 version 才读取单条正文 body 和填报出处 source。响应不含投稿人、操作人和消息号。
- pending 和 history 在读取前后调用 host.authorize_handbook_review(umo)。宿主根据服务端当前请求的管理员身份和授权范围判断，可同步或异步，只有布尔 True 放行。没有可信身份、没有安装回调或权限失效时拒绝。禁止使用请求体中的角色字段授权。active 沿用后台基础鉴权，三种模式均复核群范围、观察状态和人格。
- 界面通过文本插值显示内容，切会话、换页、刷新、关闭时清空详情。待审操作只复制带版本的审核指令，由管理员核实后在原群发送。历史快照不能当作现行资料。
- 仅在群内使用过指令的新会话可能尚未进入管理页的会话矩阵。请先核对该群是否已有普通入站会话。

## 本地验证

运行 python -B -m pytest -p no:cacheprovider -o addopts= -q tests/chat_dynamics/test_group_activity_integration.py 和 node --test --test-isolation=none web/tests/activity*.ts。测试使用真实插件、假宿主和独立临时库。原 test_handbook.py 中要求在群内回显待审标题和历史原文的断言与本次隐私约束冲突，应迁移到已授权的审阅接口。
