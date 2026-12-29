---
title: Build a Channel Tentacle
description: Step-by-step quick guide to implementing a new ChannelTentacle — config, Chromo, ChannelInk, Tentacle class, registration, Feelers, and tests.
---

A `ChannelTentacle` is a config model, a `Chromo`, a `ChannelInk`, a tentacle class, and one branch of registration. Nothing in the `Reflex` graph or any `AgentTentacle` needs to change. `tentacles/discord/` is the cleanest worked example to read alongside this guide.

Before writing code, review the [Tentacle Principles](/en/concepts/protocols/principles/) and [Channel Tentacle Protocol](/en/concepts/protocols/channel/).

## 1. Define the config model

Add a `ChannelConfig` subclass in `octomate/config/channels.py` with a unique `type` literal and platform credentials, add it to `ChannelConfigVariant`, and export it from `octomate/config/__init__.py`:

```python
class MyChannelConfig(ChannelConfig):
    """One connection to My Platform."""

    type: Literal["mychannel"] = "mychannel"
    bot_token: SecretStr
    stream: MyStreamConfig = Field(default_factory=MyStreamConfig)
```

If your platform supports live message editing, subclass `StreamConfig` (setting `enabled = True` and a suitable `flush_interval`) and annotate `stream` with that subclass so partial YAML overrides keep your defaults.

## 2. Implement the `Chromo`

`Chromo[RawT, MessageT]` is pure translation with no network I/O. `sip` converts a raw platform payload into a `MessageEvent` (or returns `None` for non-message events); `outbound_markdown` turns reply text into chunked platform payloads:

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

Three fields set here govern everything downstream:

- **`chat_type`** (`"dm"`, `"group"`, or `"thread"`): a `thread` keeps one durable conversation; a `dm` or `group` is a chat room that opens a sub-thread per kick (see [Threads & Chat Rooms](/en/usage/workflows/threads/)).
- **`shared`**: whether anyone other than the sender can read the surface, independent of `chat_type`. Drives the mention gate and every privacy decision in `Gateway`.
- **Reply author `user_id`**: when the platform tells you who a message replies to, populate it so replying to the bot satisfies the mention gate.

Override `outbound_segments` only if the platform supports native image attachments or typed mentions; the default flattens segments to text.

## 3. Implement the `ChannelInk`

`ChannelInk[MessageT]` owns the platform SDK client and all I/O. Open pooled clients in `__aenter__` and close them in `__aexit__`:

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

`channel_thread_id` is the platform's destination ID (the thread on a thread surface, otherwise the chat), and `reply_to` names a message inside it. Return `None` from `open_dm` if the platform has no private DM surface — `Gateway` will refuse sensitive operations like `Scheme` instead of leaking links into a shared room.

## 4. Implement the `ChannelTentacle`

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
        await super().__aenter__()  # enters ink and resolves bot profile
        # open the platform event stream; feed every inbound payload to self.ingest(raw)
        return self

    async def start_sub_thread(
        self, address: ChannelAddress, hint_text: str
    ) -> ChannelAddress:
        # post hint_text, create a thread under it, return its ChannelAddress
        ...
```

Key lifecycle points:

- **`self.ingest(raw)`** handles decoding, redelivery suppression, mention gating, and publishing an `AwakeSignal` to the selected `AgentTentacle` over `Nerves.signals`.
- **Ack deadlines:** if your platform enforces a tight webhook or socket ack deadline, run `self.ingest(raw)` in a detached task so a turn waiting on human approval never blocks the platform's ack.
- **Log attribution:** list the SDK's logger names in `log_names` so log lines carry your tentacle's color and prefix.
- **Command discovery:** when exposing an agent's runtime commands on a channel, authenticate the user, verify the agent is enabled on the channel, build a `CommandContext` from the observed surface and server-owned session, and call `agent.discover_commands(context, prefix=...)` — rendering only standard `CommandDescriptor` fields.

## 5. Register it

1. Add a `case MyChannelConfig():` branch to `build_tentacle` in `octomate/app.py`, importing your module inside the case to avoid eager SDK imports.
2. Declare `type: mychannel` in `tentacles.yaml`, restart the server, and send a message.

At this point the channel works end-to-end with the default `Feelers` (single final message, plain-text approval/question/OAuth/artifact fallbacks).

## 6. Upgrade `Feelers` and `Gateway` destinations

Replace only the `Feelers` your platform can render natively by assigning a new `Feelers` instance in `__init__` after `super().__init__(...)`, and add `suggest_addresses` / `list_addresses` / `prepare_address` / `start_thread` on `ChannelInk` if the channel can host `Gateway` moves.

See [Channel Feelers & Gateway Deep-Dive](/en/extend/deep-dives/channel-feelers-gateway/) for the full `TimelineState`, `StreamFlusher`, `ApprovalFeeler`, `QuestionFeeler`, `ArtifactFeeler`, and `ChannelAddress` contracts.

## 7. Verify with tests

1. **Replay unit tests:** run the canonical scenarios in `tests/support/scenarios.py` through your `TimelineState` using `tests.support.channels.drive` and assert on what your recording ink emitted.
2. **Live trigger check:** add a replay under `tests/trigger/test_mychannel.py` marked `@pytest.mark.trigger` for platform-specific rendering that mocks cannot verify.
3. **Documentation:** add a channel usage page under `docs/src/content/docs/{en,zh}/usage/channels/` and add its row to the render matrix in the channels overview and the threads table.

See [API Reference: Base Contracts](/en/api/tentacles/base/) and [API Reference: Feelers](/en/api/tentacles/feelers/).
