# 本地模型能力档案

核心启动时调用同步函数 `chat_dynamics.sdk.model_profiles.bind_profiles(handle, store)`。使用当前 SDK hub 和 SessionStore 的 core_kv 键 `model_profiles`。面板读取 `get_profiles() -> list[dict]`，保存时调用 `set_profiles(profiles) -> list[dict]`。两个返回值均为自定义列表副本。保存全量替换，传空数组恢复内置名单，非法输入抛 ValueError，未绑定写入抛 RuntimeError。面板可包装成 `{"profiles": [...]}`，SDK 接收数组本身。

```json
[
  {"provider_id":"lab/reader","model":"reader-v2","port":9191,"provider_source_id":"lab","capabilities":["text","structured","vision","closure"]},
  {"provider_id":"lab/decision","model":"decision-v2","port":9192,"capabilities":["jev"]}
]
```

每个 ID 只能登记一次，不能覆盖内置 ID。provider_source_id 可省略，默认 localhost。能力列表非空且不可重复。text 用于群聊采样、短评和本地文本，structured 用于结构化任务，vision 用于本地图片和角色审核，closure 用于收尾确认，jev 用于 BGE 决策输入预处理。可选 backend 为 llama.cpp（默认）或 strata，用于选择兼容的采样、结构化输出及空闲检测协议。

登记档案后，在 [模型中心](MODEL_CENTER.md) 选择主聊天、后台或本地识图并确认。未接管的任务仍可用原插件配置。AstrBot 的实际模型、来源、端口须与档案一致。聊天要求本机 HTTP /v1，无代理，视觉还要求 image 模态及原有隐私开关。档案不接受 URL、密钥或任意主机。内置 Gemma、旧 Qwen、原有 8081 收尾路径和 JEV 预处理保留。

## 集成注意事项

- 在共享 SDK hub 的核心 handle 就绪且 store.init() 完成后绑定，在加载可选收尾确认器前完成。handle 释放后自定义档案失效。保存成功后聊天任务按下一次调用获取新档案。启动时先绑定模型档案，再加载收尾确认器。在面板保存本机档案时会重新读取收尾确认器配置。
- 面板只保存自定义项，内置 provider 为 `localhost/gemma-4-12b-it-qat`，同一 ID 兼容 `gemma-4-12b-it-qat` 和 `qwen4-35b-a3b-unbound-v1.4-rco-iq3-xxs`，端口 8085。默认名单不可覆盖。最多 128 项，端口必须为 1 到 65535 的整数。
- 可用主机为 127.0.0.1、localhost、::1、host.docker.internal。结构化任务单独勾选 structured。作为群聊回复模型还要勾选 text。图片审核使用 visual_media 的 vision_provider_id，若核心有 vision_provider 设置，两处必须一致。队列中途更换 ID 会取消原审核。
- jev 仅用于宿主决策 provider 的输入处理。原有独立收尾服务的原始 HTTP 协议不使用聊天档案，二次确认模型使用 closure。注册档案不会创建宿主 provider，也不会更改接入地址、代理、密钥或任务的隐私设置。
