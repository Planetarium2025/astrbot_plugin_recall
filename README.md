<p align="center"><img src="logo.png" width="180" alt="astrbot_plugin_recall"></p>

# 撤回 astrbot_plugin_recall

撤回机器人自己刚发的消息。只撤自己发的，且只在平台时限内，别人发的消息一条都不碰。

## 前置关系

本插件可独立运行，以下均为软依赖，缺失时自动降级：

| 插件 | 作用 |
| --- | --- |
| astrbot_plugin_core_auth | 提供管理员与超级管理员判定 |
| astrbot_plugin_human_reply | 分段补发的消息也会登记，同样可以撤回 |

## 安装

1. 将本目录放入 AstrBot 的 data/plugins/ 下。
2. 在管理面板重载插件，配置页会自动生成。
3. 确认 recall_enabled 已开启。

## 使用方法

### 指令撤回

发送 recall 指令，别名收回、撤销，默认撤回 1 条，也可以在指令后加条数，一次最多撤回 recall_max_count 条。

也可以引用某条机器人发的消息再发指令，只撤回那一条。被引用的消息若不是机器人自己发的，会直接拒绝。

### 自然语言撤回

- preset 模式（默认）：管理员说撤回、收回、当我没说等话时，由代码直接执行，不经过模型、不花 token。
- llm 模式：把判断权交给模型，模型认为该撤回时输出 [撤回:N] 标记，由插件执行。

普通用户的撤回请求一律静默忽略，不回应、不承认有此能力。

### 能力探测

指令加 probe 可以探测当前协议端支持的群历史与撤回接口，用于排查协议端兼容性。

## 配置说明

| 配置项 | 含义 |
| --- | --- |
| recall_enabled | 总开关 |
| recall_mode | preset 代码直接撤，llm 模型判断 |
| recall_window_seconds | 可撤回的时间窗，QQ 群约 120 秒 |
| recall_max_count | 一次最多撤回条数 |
| recall_preset_reply | 撤回后模型无其他内容时的回复 |
| recall_success_reply | 撤回成功回复，支持 {count} |
| recall_failed_reply | 撤回失败统一回复 |
| recall_reply_after | 撤回后是否回复 |
| recall_llm_prompt | llm 模式下给模型的判断说明 |
| wake_context_mark_temp | 注入内容标记为临时，不写历史 |

## 注意事项

- 撤回依赖协议端的群历史接口来定位消息 id，部分非标准协议端可能不支持，可用 probe 确认。
- 失败原因只写日志，对用户统一回复失败文案，不暴露机制细节。
