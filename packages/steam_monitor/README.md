![群间 V2](./cover.png)

# Steam 监控 · Steam Monitor

在群内查询已绑定成员的游戏状态、成就和游玩时长。管理员可以按群控制上线、下线等状态推送。

## 2.7.0 升级说明

本扩展随群间系列同步到 2.7.0。本次功能更新集中在群间核心与群间记忆。升级时请先更新群间核心，再更新已安装的扩展，重启 AstrBot 并刷新面板。

## 2.6.3 升级说明

修复手动轮询导致后续开局通知遗漏的问题。Steam 返回的玩家状态不完整时，监控会暂停下线判断。榜单和统计命令读取同一时点的记录，避免归档时重复或漏算时长。

## 安装与使用

支持 AstrBot 4.29.4 及更高的 4.x 版本。请先安装并启用 [群间核心 v2](https://github.com/ysyhlly/astrbot_plugin_chat_dynamics)，再安装本扩展。在 AstrBot 插件市场按名称搜索，也可使用本仓库的 GitHub 地址安装。

在 Steam 监控设置中配置 Steam Web API 密钥。可见数据取决于玩家的 Steam 隐私设置。请只绑定自己的账号，按群确认是否需要通知。

- `/steam 帮助` 查看所有命令。
- `/steam 绑定 <SteamID>` 绑定本人账号。
- `/steam 状态` 查看自己的当前状态。
- `/steam 统计 本周` 查看本周统计。
- `/steam 解绑` 解除绑定。

搭配游戏百科可以按 Steam AppID 查找对应 Wiki。

[成员与游戏通知偏好](https://github.com/ysyhlly/astrbot-dynamics-v2/blob/main/docs/MEMBER_CONTROLS.md) · [群间系列与升级说明](https://github.com/ysyhlly/astrbot-dynamics-v2#readme)
