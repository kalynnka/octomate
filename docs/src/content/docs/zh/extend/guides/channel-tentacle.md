---
title: 开发 Channel Tentacle
description: 从零实现新 ChannelTentacle 的快速指南：配置模型、Chromo、ChannelInk、Tentacle 主体、注册、Feelers 与测试。
---

实现一个新的 `ChannelTentacle` 只需要五样东西：配置模型、`Chromo`、`ChannelInk`、`Tentacle` 类以及一处注册分支。`Reflex` 图与所有 `AgentTentacle` 都无需改动。开发时建议对照 `tentacles/discord/` 阅读本指南。

动工前建议先读一遍 [Tentacle Principles](/zh/concepts/protocols/principles/) 与 [Channel Tentacle Protocol](/zh/concepts/protocols/channel/)。

## 1. 定义配置模型

在 `octomate/config/channels.py` 中新增继承自 `ChannelConfig` 的配置类，声明唯一的 `type` 字面量与平台凭据，将其加入 `ChannelConfigVariant`，并从 `octomate/config/__init__.py` 导出：

```python
class MyChannelConfig(ChannelConfig):
    """One connection to My Platform."""

    type: Literal["mychannel"] = "mychannel"
    bot_token: SecretStr
    stream: MyStreamConfig = Field(default_factory=MyStreamConfig)
```

如果目标平台支持编辑消息流式更新，可为它单独继承 `StreamConfig`（开启 `enabled = True` 并设定合适的 `flush_interval`），并将 `stream` 字段标注为该子类，这样 YAML 部分覆写时仍会保留平台默认值。

## 2. 实现 `Chromo`

`Chromo[RawT, MessageT]` 只负责纯数据翻译，不做网络 I/O：`sip` 将平台原始事件转为 `MessageEvent`（非消息事件返回 `None`）；`outbound_markdown` 将回复文本切分并封装为平台出站载荷：

```python
class MyChromo(Chromo[MyRawEvent, MyOutboundMessage]):
    async def sip(self, raw: MyRawEvent) -> MessageEvent | None:
        return MessageEvent(
            message_id=raw.id,
            channel_thread_id=raw.thread_id,
            reply_id="",
            timestamp=raw.timestamp,
            user_id=raw.author_id,
            chat_id=raw.room_id,
            chat_name=raw.room_name,
            chat_type="thread" if raw.thread_id else "group",
            shared=True,
            segments=[TextSegment(data={"text": raw.body})],
            raw=raw.model_dump_json(),
        )

    def outbound_markdown(self, text: str) -> list[MyOutboundMessage]:
        return [MyOutboundMessage(content=chunk) for chunk in MY_CHUNKER.chunk(text)]
```

此处有三项关键字段会直接决定下游行为：

- **`chat_type`**（`"dm"`、`"group"` 或 `"thread"`）：`thread` 对应持续存在的任务线程；`dm` 和 `group` 属于聊天室，每次触发会创建子线程（见 [Threads & Chat Rooms](/zh/usage/workflows/threads/)）。
- **`shared`**：除发送者外是否还有他人能看到该界面，独立于 `chat_type`，同时决定 `@` 提及门控以及 `Gateway` 中所有隐私判定。
- **被回复消息的 `user_id`**：若平台提供被回复人信息，应如实填入，这样“直接回复机器人消息”也能通过提及门控。

仅在平台支持原生图片附件或结构化 `@` 提及时覆写 `outbound_segments`；默认实现会将各段展平为纯文本。

## 3. 实现 `ChannelInk`

`ChannelInk[MessageT]` 持有平台 SDK 客户端并封装全部网络 I/O。它本身是异步上下文管理器，请在 `__aenter__` 中建立连接池、在 `__aexit__` 中释放：

```python
class MyInk(ChannelInk[MyOutboundMessage]):
    async def inspect(self) -> UserProfile: ...
    async def get_user_profile(self, user_id: str) -> UserProfile: ...
    async def get_group_name(self, chat_id: str) -> str | None: ...
    async def upload_media(self, data: bytes) -> str | None: ...
    async def download_image(
        self, seg: ImageSegment, message_id: str
    ) -> DownloadedImage | None: ...
    async def send_message(
        self,
        chat_id: str,
        chat_type: str,
        messages: list[MyOutboundMessage],
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> IMMessageID | None: ...
    async def open_dm(self, user_id: str, opener: str | None = None) -> str | None: ...
```

`channel_thread_id` 表示平台侧的目标容器 ID（线程界面传线程 ID，否则传会话 ID），`reply_to` 指向其中的具体消息。若平台没有私聊界面，请让 `open_dm` 返回 `None` —— `Gateway` 会据此拒绝 `Scheme` 等敏感操作，避免把一次性链接发进群聊。

## 4. 实现 `ChannelTentacle`

```python
class MyTentacle(ChannelTentacle[MyRawEvent, MyOutboundMessage]):
    """My Platform over its bot API."""

    brand_color: ClassVar[Style | None] = Style(color="#123456", bold=True)
    thread_strategy: ClassVar[ThreadStrategy] = "flat_thread"
    surfaces: ClassVar[ChannelSurfaces] = ChannelSurfaces(
        sub_thread=True, direct_message=True
    )

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        managers: AgentDeps,
        config: MyChannelConfig,
    ) -> None:
        self.ink = MyInk(config.bot_token)
        self.chromo = MyChromo()
        super().__init__(
            id=id,
            octomate=octomate,
            managers=managers,
            ink=self.ink,
            chromo=self.chromo,
            config=config,
        )

    async def __aenter__(self) -> Self:
        await super().__aenter__()  # 进入 ink 并解析机器人自身 Profile
        # 打开平台事件流；每条入站载荷直接交给 self.ingest(raw)
        return self

    async def start_sub_thread(
        self, address: ChannelAddress, hint_text: str
    ) -> ChannelAddress:
        # 发送 hint_text，在其下开启子线程并返回新的 ChannelAddress
        ...
```

关键生命周期要点：

- **`self.ingest(raw)`**：由基类实现，串联解码、重复投递去重、提及门控，并直接通过 `Nerves.signals` 向目标 `AgentTentacle` 发送 `AwakeSignal`。
- **平台 ACK 时限**：若平台要求事件回调在短时间内返回 ACK，请将 `self.ingest(raw)` 放入独立后台任务，避免因等待人工审批而阻塞 ACK。
- **日志归属**：通过 `log_names` 声明平台 SDK 的 logger 名称，使日志带上该 `Tentacle` 的标识配色。
- **命令发现**：如果渠道需要展示 `Agent` 的运行时命令目录，须先鉴权用户、校验该 `Channel` 已启用对应 `Agent`、基于当前界面与服务端持有的 `Session` 构造 `CommandContext`，再调用 `agent.discover_commands(context, prefix=...)`，且仅展示标准 `CommandDescriptor` 字段。

## 5. 注册接入

1. 在 `octomate/app.py` 的 `build_tentacle` 中新增 `case MyChannelConfig():` 分支，并在分支内延迟导入模块，避免未启用时拉起平台 SDK。
2. 在 `tentacles.yaml` 中配置 `type: mychannel`，重启服务并发送测试消息。

完成这一步后，渠道已经能用默认的 `Feelers` 完整跑通（结束时发一条最终消息，审批/提问/OAuth/产物以纯文本回退渲染）。

## 6. 定制 `Feelers` 与 `Gateway` 目标能力

在 `__init__` 调用 `super().__init__(...)` 之后，为 `self.feelers` 赋值新的 `Feelers` 实例，仅替换平台能做得更好的部分；若该渠道支持作为 `Gateway` 迁移落点，则在 `ChannelInk` 上实现 `suggest_addresses`、`list_addresses`、`prepare_address` 与 `start_thread`。

完整契约见 [Channel Feelers & Gateway 深入说明](/zh/extend/deep-dives/channel-feelers-gateway/)。

## 7. 补齐测试与文档

1. **回放单元测试**：用 `tests.support.channels.drive` 将 `tests/support/scenarios.py` 中的标准场景灌入你的 `TimelineState`，断言录制型 Ink 发出的平台调用序列。
2. **真机触发测试**：在 `tests/trigger/test_mychannel.py` 中添加 `@pytest.mark.trigger` 标记的真实平台渲染验证。
3. **补充文档**：在 `docs/src/content/docs/{en,zh}/usage/channels/` 新增渠道说明页，并在 Channels 总览的渲染矩阵与 Threads 表格中补充对应行。

参考接口定义：[API Reference: Base Contracts](/zh/api/tentacles/base/) 与 [API Reference: Feelers](/zh/api/tentacles/feelers/)。
