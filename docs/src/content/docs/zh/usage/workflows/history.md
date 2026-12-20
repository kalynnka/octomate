---
title: 跨端历史检索
description: 借助中英文全文索引跨所有已绑定 Channel 与本地 Native 会话检索历史讨论，并在 Trunkline 时间线内快速定位消息。
---

随时让任意 Agent 帮你找回之前聊过的结论、方案权衡或排障记录 —— 无论那次对话发生在 `Trunkline`、`Slack`、`Lark / Feishu`、`Discord`、`NapCat`，还是你本机的 Native 会话里。

> 帮我搜一下之前聊「发布检查清单」的那段对话，读一下前后上下文，总结还有哪些没收尾。

Octomate 使用 SQLite FTS5（`thread_messages_fts`）索引所有可见对话文本，同时支持 **英文词干匹配（Porter）** 与 **中文分词索引**，中英文与混合查询开箱即用。

## 让 Agent 检索并回读上下文（`history_search`）

1. 给 Agent 几个有辨识度的关键词。
2. 明确让它结合 `history_read_before` / `history_read_after` 回读命中消息的上下文，避免只看单条搜索结果就误当最终结论。
3. 若搜索结果带回了消息引用句柄（如 `#msg:<platform_id>`），后续可以直接拿该句柄让 Agent 精确定位并向前后展开阅读。

- **检索技巧：** 空格分隔的多个词默认按 `AND`（全部命中）匹配；搜不到结果时，减少关键词数量往往立竿见影。
- **中文与混合检索：** 中文词组已自动做字符切分索引，无需手动在汉字之间加空格。

## 在 `Trunkline` 长对话内直接定位消息

自己翻阅超长 Thread 时，可直接使用 `Trunkline` 内的时间线搜索栏（`POST /api/trunkline/threads/{thread_id}/messages/search`）一键跳到匹配的用户提问或 Agent 回复 —— 即使更早的历史消息尚未滚动分页加载出来也能精准跳转。

## 跨 Channel 可见范围与隐私边界

- **先绑定各端 Profile：** 将各聊天平台的身份[绑定到同一个 Octomate 账号](/zh/get-started/operations/accounts/#绑定聊天平台-profile)，Agent 才能打通 `Trunkline`、各 IM 平台与本地 Native 会话联合检索；未绑定的渠道身份只能看到该渠道自己的历史。
- **参与即权限原则：** 只有你的已绑定 Profile 实际发过言的 Thread 才会被纳入检索范围（包含该线程内其他参与者的回复）。仅仅加入过某个 `Group Chat` 并**不会**把你未参与的群内历史暴露给你的账号，分叉继承的历史也不会越权授予其他线程的访问权限。
- **索引范围：** 仅索引可见的用户提问与 Agent 回复正文（`message_text`）；上传的附件内容、原始工具调用参数与私有思考（Reasoning）过程不进入全文检索。

## 搜不到历史记录时如何排查

- 先到 `Trunkline` 确认该会话已归属到你的账号下（本地会话未入库时请参阅 [会话模式 → 本地会话未出现](/zh/usage/workflows/sessions/#本地会话未出现在-trunkline-怎么办)）。
- 在 `Trunkline → Profile` 核对发起那段对话的聊天平台身份是否已绑定。
- 换成 1–2 个当时明确出现在对话正文里的短词重试（避免搜附件内部或工具输出里的文字）。
