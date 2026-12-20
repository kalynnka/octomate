---
title: Agent Commands & Skills
description: 实现 probe_commands、不可变 CommandDescriptor 子类、execute_command、Turn Guard 校验与幂等 Delivery Receipt 的协议规范。
---

Octomate 将**命令发现**（`probe_commands`）与**受保护的命令执行**（`execute_command`）彻底分离，让 `Channel` 与前端界面能够准确展示运行时的斜杠命令与 Skill，而不必拼装斜杠文本或伪造提示词。

## 1. 命令发现（`probe_commands` 与 `CommandCatalog`）

`AgentTentacle` 提供 `discover_commands(context, *, refresh=False, prefix="")`，底层由 `CommandManager`（`octomate.commands`）负责缓存与并发去重。适配器只需覆写 `probe_commands(context) -> CommandCatalog`：

- **只读不变量**：发现阶段绝不能发送模型提示、创建 `Thread`、创建 `Workspace` 目录或静默建立 `Session`。若运行时必须先有 `Session` 才能探测目录，应返回 `status="unavailable"` 并写明前置条件。
- **状态取值**：`"ready"`、`"loading"`、`"unsupported"`、`"unavailable"` 或 `"failed"`。仅 `"ready"` 允许携带 `descriptors`；成功发现但没有条目时返回空的 `"ready"` 目录。其余非就绪状态必须附带 `message`。
- **缓存机制**：`CommandManager` 维护容量上限 256 的 LRU 缓存，键为 `CommandCatalogKey(user_id, agent_id, conversation_id)`，单次探测超时 10 秒。同一键的并发请求共享一次探测；上下文变化会取消并排空旧探测。
- **主动失效**：重连、权限模式变更或运行时发出目录变更事件时，调用 `self.commands.invalidate(agent_id=self.id, conversation_id=...)`。

```python
return CommandCatalog(
    context=context,
    descriptors=descriptors,
    status="ready",
)
```

### 标准 `CommandDescriptor` 字段

`Channel` **仅读取**以下标准字段：

| 字段 | Channel 侧契约 |
|---|---|
| `id` | 传回归属 `Tentacle` 的不透明选择标识（同一目录内唯一；`name` 可以重复）。 |
| `name` | 上游命令或 Skill 名称，用于展示及不区分大小写的 `prefix` 过滤。 |
| `description` | 上游描述文本。 |
| `argument_hint` | 自由文本参数提示，绝不可解析为结构化参数 Schema。 |
| `accepts_attachments` | 仅在为 `True` 时开放附件（`False` 表示不支持，`None` 表示未声明）。 |
| `requires_conversation` | 默认为 `True`；仅在无 `Conversation` 也可返回直接只读结果时显式设为 `False`。 |
| `unavailable_reason` | 展示已知但当前不可用命令的原因；服务端会在派发和写入回执前直接拒绝。 |
| `unavailable_kind` | 区分“缺少上下文前置条件”与“适配器未实现”。 |

### 扩展 `CommandDescriptor`

在各 `Tentacle` 自己的 Schema 模块中以 `frozen=True` 继承 `CommandDescriptor`，保存运行时专属调用元数据（所有扩展字段必须可哈希，如 `tuple`、`frozenset` 或 frozen 模型）：

```python
class CodexCommandDescriptor(CommandDescriptor, frozen=True):
    path: Path = Field(description="The upstream skill path used for invocation.")
```

`CommandCatalog.descriptors` 是集合类型，序列化时通过 Pydantic `SerializeAsAny` 保留子类属性，同时渠道侧仍可按基类 `CommandDescriptor` 解析。适配器需要反序列化元数据时会用自己的具体子类校验。

## 2. 审计命令归属

在启用任何运行时特殊命令前，务必先核对无头 SDK 的实际能力面（不要想当然认为终端、桌面端和 SDK 的命令集一致），并按类别逐项对照：

| 类别 | 实现要求 |
|---|---|
| 原生查询或状态变更 | 直接调用原生控制 API，产出 `CommandResult`，不创建模型 `Run`。仅返回“已入队”不算完成。 |
| 触发 `Agent` 执行 | 走 `Reflex` 命令入口产出标准 `StreamEvents` 并以 `AgentRunResultEvent` 结束，保留审批与 `Gateway` 能力。 |
| Octomate 持有的状态 | Model、Effort、Permission Mode、`Project`、`Thread`、`Conversation` 必须经由 Octomate 自身所有者更新，确保下一轮不会被覆写。 |
| `Channel` 侧交互控制 | 保持 Descriptor 中性（只报告身份与可用性），由各 `Channel` 决定是否弹出自有选择器。按内置定义 ID 匹配，切勿按显示名称匹配。 |
| 暂不支持的客户端功能 | 保留可见条目并填写清晰的 `unavailable_reason`，不要静默失败或回退成普通对话。 |

:::caution[禁止回退为普通提示词]
绝不能把无法识别的斜杠文本当作普通聊天消息发给模型。自动续跑类的 Goal 命令在拥有完整续跑生命周期前也由 `CommandManager` 统一排除。
:::

## 3. 执行协议（`execute_command`）、Turn Guard 与幂等回执

`execute_command` 是一个惰性异步生成器，接收显式 `CommandIntent` 与原始参数字符串：

- 直接控制命令产出单条 `CommandResult`（含消息段）或 `CommandError`。
- 触发 `Agent` 活动的命令产出标准 `StreamEvents` 并以 `AgentRunResultEvent` 结束。若某条命令同时产生控制反馈和一次 `Agent` 执行（例如 `DeepSeek` 的 `/plan <message>`），控制反馈以 `MessageSentEvent` 发出，随后接正常执行流。
- 生成器被关闭时（哪怕消费方提前中断）必须释放全部 SDK 资源。

### 两阶段受保护派发

调用方通过 `Nerves.signals` 派发 `CommandSignal(context, intent, delivery_id)`，或调用 HTTP 接口 `POST /api/commands/execute`：

1. **`commands.validate(agent, context, invocation, delivery_id=...)`**：
   - 校验用户身份、渠道是否启用该 `Agent`、是否已绑定 Profile（对 IM 或已有 `Conversation`）、`Agent` 归属权，并拒绝以子 `Agent` `Conversation` 为目标。
   - 刷新目录并校验成员关系与附件支持，同时获取 **Turn Guard**（会话忙碌时立即拒绝，绝不排队重试）。
   - 产出直接拒绝/重放结果，或 `ValidatedCommand(surface, profile, descriptor)`。
2. **`commands.execute(agent, context, invocation, validated, delivery_id=...)`**（必须在 `validate` 上下文内部进入，共用同一把 Turn Guard）：
   - 对已有 `Conversation`，在派发给运行时之前先在目标 `Surface` 上提交按 `delivery_id` 唯一的 **Command Receipt**。
   - 同一 `delivery_id` 重试时会直接返回已落盘的 `CommandOutcome`（仅重新展示保存的直接反馈，不重放 `Agent` 活动）。若该 ID 属于其他发送者/会话/调用，或回执尚无终态结果，则拒绝以防重复产生副作用。
   - 无论成功或失败，清理结束后都会使对应 `Conversation` 的命令目录缓存失效。

参考接口定义：[API Reference: Commands Schema](/zh/api/schemas/commands/) 与 [API Reference: CommandManager](/zh/api/managers/commands/)。
