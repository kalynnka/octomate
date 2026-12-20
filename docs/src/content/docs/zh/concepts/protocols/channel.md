---
title: Channel Tentacle Protocol
description: ChannelTentacle、Chromo、ChannelInk、Feelers、ChannelAddress 元数据、隐私不变量与 Gateway 发现协议规范。
---

本文定义所有 `ChannelTentacle` 必须遵守的规范协议。阅读前请先熟悉 [Tentacle Principles](/zh/concepts/protocols/principles/)；快速上手见 [开发 Channel Tentacle](/zh/extend/guides/channel-tentacle/)。

## 四层职责拆分

| 层级 | 基类 | 职责 |
|---|---|---|
| **配置** | `ChannelConfig` | 平台凭据、`agents`、`mention_only`、`stream`、`recap` |
| **编解码** | `Chromo[RawT, MessageT]` | `sip()` 入站转 `MessageEvent \| None`；`outbound_markdown()` / `outbound_segments()` 转按限切片的平台消息 |
| **传输** | `ChannelInk[MessageT]` | 平台 API I/O（`inspect`、`get_user_profile`、`get_group_name`、`upload_media`、`download_image`、`send_message`、`open_dm` 与 Gateway 地址方法） |
| **渲染** | `Feelers` | 消费 `Siphon` 推送的出站事件，绘制流式文本、卡片、Artifact 与 OAuth 链接 |

## 类能力声明与入站不变量

每个 `ChannelTentacle` 必须在类上显式声明平台能力：

- **`thread_strategy: ClassVar[ThreadStrategy]`** — 平台支持子 Thread 续接时设为 `"flat_thread"`。
- **`surfaces: ClassVar[ChannelSurfaces]`** — 准确声明 `sub_thread` 与 `direct_message`，供 `Gateway` 在执行前判断是否允许对应操作。
- **`Chromo.sip` 关键约束：**
  - 准确设置 `chat_type`（`"dm"`、`"group"` 或 `"thread"`）。
  - 严格依据**除发信人外是否还有他人可读**来设置 `shared: bool` —— 该字段同时驱动 Mention Gate 与 `Gateway` 隐私判定（`Teleport` 会拒绝 `shared=True` 的源会话）。
  - 若平台提供被回复消息的作者 `user_id`，务必填充以支持“回复机器人即触发”。
- **入站管线（`ingest`）：** 所有入站消息统一调用 `self.ingest(raw)`（若平台要求短时间内 Ack，可用异步任务解耦），切勿绕过幂等去重、账本落库与 Mention Gate。

## `ChannelAddress` 与 Gateway 发现协议

Gateway 全程统一使用 `ChannelAddress`（禁止引入自定义目标包装类）：

- 展示与层级导航元数据写入 `ChannelAddress.metadata`（共享键 `name`、`inside`、`barred`，或继承 `AddressMetadata` 扩展平台字段 —— 元数据不参与相等性与哈希计算）。
- **`ChannelInk.suggest_addresses(address, source_address)`** — 可选的轻量建议列表，绝不创建会话或发送消息。
- **`ChannelInk.list_addresses(address, inside)`** — 按级懒加载浏览目标（`inside=None` 为顶层，否则展开 `metadata["inside"]`）。仅返回已绑定用户可见的空间；无法开启 Thread 的位置应设置 `metadata["barred"]` 说明原因，而非静默隐藏。
- **`ChannelInk.prepare_address(address, source_address)`** — 创建前权威校验（父级类型、用户与机器人权限及 `shared` 可见性），无效地址直接拒绝且不发消息。
- **`ChannelTentacle.start_thread(address, hint)`** — 在校验通过的地址开启独立新 Thread；创建失败时必须抛出异常，禁止静默复用到无关旧会话。

## 出站渲染与交互卡片不变量

- **`Feelers` 绝不构造合成事件**，仅渲染 `Siphon` 从 `Nerves.events` 递交的事件。
- **遵守 `TimelineState` 轮转协议：** 产出正文回复的钩子标记 `noticed`；开启新条目（`thinking_start`、`tool_start`、`todo`）前先调 `begin_entry()`，确保中途插入的提示不会破坏工具卡。
- **OAuth 私密投递锁：** `OAuthFeeler.present` 在基类中强制路由至私聊，子类仅实现 `send()`，无权更改投递目标。
- **Deferred Batch 回调：** 仅在整批回答完整后向 `Nerves.signals` 发布 `DeferredActionBatchResponse`，并拒绝针对已结算 Batch 的重复点击。

## 能力矩阵模板

| 能力项 | 支持情况 | 说明 |
|---|---|---|
| 流式文本与自动切片 | | |
| 思考块、工具卡片与任务清单 | | |
| 交互审批与提问卡片 | | 按钮自带状态或查库重载 |
| 子 Thread 与私密 Thread | | |
| 私聊（DM）与 OAuth Profile 绑定 | | |
| Gateway `list_addresses` 与 `Teleport` 目标 | | |
| Artifact 预览 | | |

深入说明：[Channel Feelers & Gateway](/zh/extend/deep-dives/channel-feelers-gateway/)。API：[API 参考 → Base Contracts](/zh/api/tentacles/base/)。
