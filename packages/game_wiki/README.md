![群间 V2](./cover.png)

# 游戏百科 · Game Wiki

用游戏名、别名或 Steam AppID 查找攻略。可在游戏百科面板维护自定义 Wiki，支持缓存和章节精读。

## 2.7.0 升级说明

本扩展随群间系列同步到 2.7.0。本次功能更新集中在群间核心与群间记忆。升级时请先更新群间核心，再更新已安装的扩展，重启 AstrBot 并刷新面板。

## 2.6.3 升级说明

查询时优先匹配游戏正名，再匹配别名。修复游戏百科与全局设置同时保存时条目丢失的问题，缓存按词条大小写区分页面。

## 安装与使用

支持 AstrBot 4.29.4 及更高的 4.x 版本。请先安装并启用 [群间核心 v2](https://github.com/ysyhlly/astrbot_plugin_chat_dynamics)，再安装本扩展。在 AstrBot 插件市场按名称搜索，也可使用本仓库的 GitHub 地址安装。

- `/wiki 列表` 查看当前启用的数据源。
- `/wiki 鸭科夫 地窖钥匙` 按游戏和关键词检索条目。
- `/wiki 终末地 管理员` 查询另一个游戏的资料。

查询会请求对应的外部 Wiki。请勿在搜索词中填写私人信息、令牌或密码。自定义游戏可填写 Steam AppID，与 Steam 监控共用游戏识别。

[工具能力与权限](https://github.com/ysyhlly/astrbot-dynamics-v2/blob/main/docs/TOOL_CAPABILITIES.md) · [群间系列与升级说明](https://github.com/ysyhlly/astrbot-dynamics-v2#readme)
