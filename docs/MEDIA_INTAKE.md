# 群间 v2 跨媒体输入

入口为 `chat_dynamics.services.media_intake`。核心已接入消息处理和回复流程。仅处理当前事件，不更改宿主配置。正式启用前请核实所在平台能否提供事件所属文件和本地转写能力。

## 运行参数

| scheduler.runtime_tuning | 行为 |
| --- | --- |
| media_input_mode | 默认 off。local 仅做本地处理。host 额外允许将截取的 WAV 交给当前 UMO 的宿主 STT，该提供商可能在远端。其他值按 off 处理。 |
| media_video_vision | 新增布尔开关，默认 false。只有显式 true 才允许视频帧交给已注册、经 local_endpoint 校验的 vision_provider。缺省使用仓库内建本地模型。 |
| media_privacy_strict / media_understand_reply_enabled | 严格隐私开启或理解明确关闭时，仅保留正文或类别占位，禁止解析和 STT。 |

## 处理流程和权限

1. `ingress.ingest` 在范围、自身、影子判断后，空消息过滤前调用下方函数。已有同名调用时勿重复。按原方式把同一事件对象传给 scheduler。不要把 extra 展开写入 metadata。纯文字和单独图片仍由原路径处理。
2. 在 `direct_input`、偏好和群事务等任何可能产生操作的命令处理前，若 `media_intake.has_media(event)` 为真，跳过这些操作入口。已经展开成 Plain 的语音可能出现在 message_str，不能直接拿它做动作。插件无法撤销上游已执行的宿主命令、下载或转写。建议禁用上游自动转写并保留 Record，让本模块按模式处理。原始语音标记和 Record 都丢失时无法区分 Plain 的来源。
3. `scheduler_delivery` 在 resolve_reply_context 返回、取消检查通过后立即调用 `media_intake.inject(ctx)`。它校验事件对象、UMO、群、发送者和消息 ID，在 ctx.extra 设置 `_untrusted_media=True` 和不显示内容的 `_media_transient`。没有注入到系统块、发言、决策、历史或训练提示词。不要将该对象序列化。
4. `reply_tools._subset` 优先拒绝所有工具。还要在工具选择的非分层快捷路径和 `host_adapter._generate_prepared` 禁用 Agent、外部检索和工具降级。避免将空工具集解释为宿主全部工具。禁止把生成结果再次解析为命令或有副作用的操作。
5. 在 `_generate_prepared` 的无工具 `llm.chat` 分支，完成 `_rl_rollout` 和工具指标记录之后，按下方示例注入。只有通过本地校验的最终提供商能取得摘录。必须固定相同 pid、禁用远程回退，不能把资料用于日志、回放、记忆或工具参数。若提前返回了单独的看图答案，该分支不会看到语音，应让图文混合轮次通过本地无工具最终生成。普通识图流程无需改动。

```python
from . import media_intake

text, fields = await media_intake.prepare(
    self.context, self.scheduler, event, fields, text,
    umo=umo, group_id=group_id, user_id=user_id,
)

# 在 scheduler_delivery 内
media_intake.inject(ctx)

# 在 host_adapter 的最终无工具本地调用前
if ctx.extra.get("_untrusted_media") and not allow_agent_tools:
    if note := media_intake.transient(ctx, prov):
        extra_kw["local_only"] = True
        user_prompt += note
```

## 输入来源与限制

- 只读取消息组件已有的 bytes、严格 base64:// 或当前事件 _temporary_local_files 清单内且位于 AstrBot 临时目录直属层的近期普通文件。拒绝硬链接、符号链接、重解析点、路径穿越及超限文件。不会读 File.file 属性、解析 URL、按消息 ID 拉取转发或调用下载转换方法。仅有链接、未登记的本地路径或未展开的转发只能给出占位。适配器应在可信下载阶段登记本事件独占的临时文件，不能拿消息里自报的路径直接登记。
- 支持 Share、Json 卡片、已展开 Node/Nodes 的文字。只提取标题、摘要及有限正文。受信本地插件可以在 prepare 前调用 `attach_local_render(event, title=..., summary=..., text=...)` 传递本事件已有渲染文本。不要传 HTML、路径或完整 URL。渲染文本仍是不可信资料。裸链接不抓取。
- 最多检查 64 个顶层组件，保留 8 个媒体组件，解码前 2 个二进制对象。转发最多 4 层、40 个节点、10 段，不展开引用及嵌套文件。正文之外的资料合计最多 3200 字。图片关联只认同一事件的当前图片，不借用历史、引用或其他群图片。
- 附件上限 3 MiB。UTF-8 文本最多 256 KiB，支持 txt、md、csv、tsv、log、json、rst、srt。PDF 需要当前 Python 环境安装 pypdf，独立解释器最多读前 4 页，限时 3 秒，Linux 额外限制地址空间和 CPU。无 OCR，不解密。Windows 不提供相同的进程内存硬限制。
- 语音 6 MiB，视频 16 MiB。PCM WAV 可直接处理。视频及其他音频需要本机 FFmpeg 或 imageio-ffmpeg，固定参数及管道输入，不经 shell，禁止网络和文件协议。视频前 12 秒最多取 3 帧，默认只分析亮度。音轨最多取前 45 秒，host 模式使用 get_using_stt_provider_async(umo=...) 或旧同步选择器，再调用 get_text(audio_url=临时WAV)，结束后清理。无模型时不猜测语音语义。
- 最多两路并发，满载直接降级。单事件解码总预算 12 秒，FFmpeg 单次 4 秒，本地视觉 4 秒，STT 6 秒。宿主协程需支持取消，已启动的解码线程可能运行到子进程超时。缺少可选依赖、解析失败或资源不足时保留原文和可用资料。

## 面板与验收

`platform_capabilities(context)` 同步返回实例列表，读取 platform_manager.platform_insts 或 get_insts()。每行含 id、name、label、status、running、streaming、proactive、capabilities、verified。后两项宿主发送能力来自 meta() 声明。capabilities 按 image、record、video、file、nodes、share 区分 conditional 和 unknown。OneBot 可有展开的转发与卡片，QQ 官方、Discord、Telegram 和微信不同适配器按宿主组件区别声明。running 只代表适配器状态，verified 始终为 false。空实例列表返回 []。

```powershell
python -B -m pytest -p no:cacheprovider -o addopts= -q tests/chat_dynamics/test_media_intake.py
```

视频和 PDF 用真实生成的测试数据，缺少相应依赖时跳过。STT、视觉网络调用和平台实例均使用替身。上线前需单独验收命令隔离、同轮图音回复、本地提供商故障不外发、日志和训练数据不含摘录。
