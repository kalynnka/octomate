---
title: Native Hooks & Tailers
description: 将本地 CLI 会话接入 Octomate 的协议细节：hook_guard、Native Thread 注册、TranscriptState.next_turn、ExternalAgentRun 偏移量与本地历史 Teleport。
---

当用户在自己的终端直接运行 `Agent` CLI（`Claude Code`、`Codex`、`DeepSeek`）时，Octomate 依然能同步观察每一轮对话、汇总可检索的 `History`、向 `Trunkline` 推送实时进度，并在需要时把本地会话直接 `Teleport` 到服务端 `Habitat` —— 全程对本地运行时自己的 Transcript 文件保持只读。

## 1. 路由与鉴权

通过 `AgentTentacle.hook_router` 暴露运行时专属 Hook 路由（由 `routers()` 与 `transcript_router` 一并返回）：

- 所有 Hook 与 WebSocket 入口均须经 `hook_guard` 校验（要求 API Key 具备 `hooks` 权限），并通过 `hook_sender(..., self.id)` 解析发送者归属。
- 修改任何会话状态前先调用 `await self.authorize_native_session(session_id, sender, cwd=...)`，其内部会以 `ThreadManager.ensure(..., native=True, owner_id=sender.user_id)` 确保 `Thread` 归属当前用户。
- 驱动式运行与本地原生接入**共用同一个配置好的 Agent ID**（`self.id`）—— `Thread` 行上的 `native=True` 标记已独立区分来源，无需另起 ID。

## 2. Transcript 流与 `TranscriptState.next_turn`

校验完 WebSocket 握手消息（含线协议版本兼容性）并解析发送者后，在 `Tentacle` 中构造原生 `ChannelAddress`，并在连接整个生命周期内持有 `self.driving(hello.session_id, native=True)` 与 `Nerves.events` 发布器：

```python
address = ChannelAddress(
    channel_tentacle_id=self.id,
    chat_type="thread",
    chat_id=hello.session_id,
    user_id=sender.channel_user_id,
)
async with (
    self.driving(hello.session_id, native=True),
    self.nerve.publish(address) as impulses,
):
    await self.stream_attached(websocket, hello, sender, address, impulses)
```

在 `stream_attached` 中将 Tailer 事件流交给 `TranscriptState.next_turn(source)`：

```python
while not self.closing and (turn := await state.next_turn(source)):
    await self.sense(state.awake_signal, source=turn)
```

该循环保证了三项关键语义：

- **静默回放**：已落盘的旧轮次只通过连接发布器静默处理，不会唤醒 `Reflex` 或打扰渠道。空闲连接与纯回放均保持 `Thread` 休眠。
- **逐轮唤醒**：每个进行中或新产生的轮次唤醒一次 **Native `Reflex`**（`self.sense(state.awake_signal, source=turn)`）；必须等当前轮次收敛后再从同一条流读取下一轮。
- **断线不等于结束**：WebSocket 断开不能证明本地 CLI 已完成。务必在 Tailer 落盘提交并绑定账本行之后才报告成功。

## 3. Tailer 与 `ExternalAgentRun` 记账

所有运行时专属解析、轮次切分与游标偏移计算都应留在 Tailer 内部：

- 将 Transcript 行解码为与驱动式运行**完全一致的 `StreamEvents`**，让 `Trunkline`、`Feelers` 与 `History` 统一处理两类来源。
- 每完成一轮即落盘为一条 `ExternalAgentRun`，记录来源区间（字节偏移或事件序号），保证断线重连后从最后一条已提交轮次之后精准续传。
- 始终对运行时本地 Transcript 文件保持**只读**。
- 严格按 Transcript 内顺序排列消息，不依赖服务端收到时间或宿主机墙钟。
- 子 `Agent` 的 Transcript 独立保存为关联至父调用的子 `Conversation`，绝不混入父事件流。
- 仓库中现有三种参考形态：
  - `Claude Code` 与 `Codex`：Hook 预留空 `Run`，由 Transcript 持有消息与账本绑定。
  - `DeepSeek`：Hook 不携带轮次标识，因此 Tailer 直接从 Session 日志构建每个 `Run`。

## 4. 支持原生历史 `Teleport`

要让用户能把本地跟踪中的会话直接 `Teleport` 到服务端 `Habitat`，在 `AgentTentacle` 上实现两个方法：

1. **`read_fork_transcript`**：返回拥有者已上传的历史内容，截止到最后一个完整已提交轮次。
2. **`fork_transcript`**：将该 Transcript 导入目标 `Habitat` 中落地 `Thread` 的空 `Conversation`，生成可被运行时直接续跑的 Session。

基类的 `validate_fork` 与 `fork` 负责所有权校验、源 `Thread` 与 `Project` 解析以及落地 `Thread` 创建。校验阶段绝不能提前创建目标或运行时 Session（`Awake` 会在 `Teleport` 打开目标前调用它）；导入阶段仍需再次校验所消费的历史内容。

## 5. 配套 CLI 安装器

在 `cli/octomate_cli/tentacles/<runtime>/` 下实现本地 Hook 安装与流式推送客户端：

- 必须做到**不依赖 `octomate` 服务端包即可独立导入**（仅依赖 `octomate-protocol` 与 CLI 依赖）。
- 在对应运行时的 CLI 子命令组下提供安装、卸载与状态检查命令。

## 6. 测试原生接入

单元测试应同时覆盖带鉴权的 WebSocket 入口与 Tailer 折叠逻辑：

- 订阅 `Nerves.events`，验证父轮次准确送达原生 `Thread`，且仅在账本行落盘绑定**之后**才触发完成信号。
- 验证已提交轮次的静默回放（不触发 `AwakeSignal`）。
- 验证断线后未完成轮次的重启与续传。
- 验证提交失败时不发出完成信号。
- 验证子 `Agent` 轮次不会泄漏进父事件流。

参考接口定义：[API Reference: Hooks & Tailer](/zh/api/tentacles/hooks/) 与 [API Reference: Transcript Streaming](/zh/api/protocol/stream/)。
