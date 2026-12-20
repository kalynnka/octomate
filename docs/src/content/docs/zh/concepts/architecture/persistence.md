---
title: 持久化与数据模型
description: 基于 Arcanus、SQLAlchemy 与 SQLite WAL 的双层持久化架构、核心数据表、ThreadCursor 游标、命令回执、文件前缀快照、中英文 FTS5 索引与 Alembic 规范。
---

Octomate 通过 [Arcanus](https://kalynnka.github.io/arcanus/) 在 SQLite（同时保持未来向 Postgres 平滑迁移的兼容约束）上存储结构化状态，将 Pydantic 校验与 SQLAlchemy ORM 映射统一在强类型 Transmuter 对象上。

## 两层分离设计

- **ORM 模型（`octomate/models/`）：** SQLAlchemy 声明式表结构，定义字段、索引、外键约束及列文档（`comment=`）。
- **Schema（`octomate/schemas/`）：** 映射到 ORM 表的 Arcanus Transmuter。Manager 与全部业务代码只操作 Schema —— 直接修改已加载 Transmuter 的强类型字段并提交，不手工拼写零散 SQL `update()`，也不在业务层直接导入 ORM 模型。

每条 SQLite 连接都在 `octomate/database.py` 启用四条 Pragma：`journal_mode=WAL`、`synchronous=NORMAL`、`busy_timeout=5000`、`foreign_keys=ON`（测试环境执行相同约束）。

## `octomate/models/` 核心表结构

```text
Thread (threads)                          连续 DM、群聊主面或独立任务 Thread
 ├─ parent_thread_id                      可选单层父群聊关联
 ├─ project_id + thread_additional_projects  主 Project 与附加 Project 绑定
 ├─ ThreadCursor (thread_cursors)         分离的 Agent 已读位点与用户目标位点
 ├─ ThreadLedger (thread_ledgers)         含分叉截断点的继承/自有账本视图
 ├─ ThreadMessage (thread_messages)       可见对话账本（+ thread_messages_fts 全文索引）
 │   ├─ ThreadCommand                     幂等显式命令回执与执行结果
 │   ├─ ThreadArtifact                    指向用户所属 Artifact 的引用
 │   └─ MessageBinding ──▶ ModelMessage
 ├─ Handoff (channel_handoffs)            追加式 Agent 主导权移交记录
 ├─ Kick (kicks)                          Reflex 执行耗时与结果记录
 └─ Conversation (conversations)          线程内每个 (agent, subagent) 独立会话
      ├─ AgentRun (agent_runs, conversation_runs)      多态 Driven / Native 轮次
      ├─ Compaction (compactions, compaction_memberships, conversation_compactions)
      ├─ ModelMessage (model_messages)    模型侧对话记录
      └─ Todo (todos)                     Inkling 按会话持久化的任务清单

Projects 与文件存储
 ├─ Project (projects) ──▶ Volume (volumes)  归属用户的持久 Project / tree / slot / profile Volume
 └─ File (files)                             用户上传文件与持久化媒体缩略图

产物、集成与执行状态
 ├─ Artifact (artifacts)                  FileArtifact | HtmlArtifact | McpAppArtifact
 ├─ SkillPack / Skill / SkillFile         归属用户的 Agent Skill 快照
 ├─ Mcp / McpCatalog                      按用户隔离的 MCP 安装与工具目录缓存
 ├─ DeferredActionBatch / DeferredAction  待处理与已答复的审批 / 提问批次
 ├─ StepEvent / Snapshot / ToolEffect     Inkling Harness 步骤状态与超长工具输出 Spill
 └─ Users、Auth 与 OAuth                  users, user_profiles, user_invitations, user_sessions,
                                          profile_binding_sessions, api_keys（用户与运行时）,
                                          oauth_clients/grants/authorizations/tokens,
                                          oauth_operations, oauth_connections
```

`AgentRun` 按 `kind` 做多态映射：由 Transcript 重放的 Native Turn 除了共享字段外，还记录字节区间、末行号与运行时 Turn ID。

## 聊天室、账本、读游标与命令回执

- **聊天室与任务 Thread：** 群聊主面与独立任务 Thread 共用 `Thread` 表。群聊消息触发时新建带近期 Recap 的子线程，Agent 归属通过追加式 `Handoff` 记录，而群聊主面永不锁定归属，防止一次对话接管全群后续消息。
- **可见账本与私有模型上下文：** `ThreadMessage` 保存可见对话，`Conversation` 隔离各 Agent 各自的模型上下文（`ModelMessage`）。历史检索与移交简报基于可见账本，而非直接复制另一个 Agent 的私有上下文。消息引用句柄（`#msg:<platform_id>`）支持工具精确定位上下文。
- **分离读游标（`ThreadCursor`）：** `thread_cursors` 为每条线程维护两个独立消息位点 —— `position`（运行中 Agent 已受理的最后一条消息 ID）与 `target`（用户要求 Agent 读取到的最后一条消息 ID，闭区间），借此在不丢未读消息的前提下解耦运行中 `Steer` / `NudgeSignal` 与轮次执行。
- **幂等命令回执（`ThreadCommand`）：** 按 `delivery_id` 唯一键化的账本消息变体，保存目标会话、原始命令与可选终态结果。Command Manager 在调用运行时**之前**先提交回执并在事后补录结果；重复投递相同 `delivery_id` 直接返回既有回执，杜绝重复副作用。命令回执在历史中可见，但自动排除在待读聊天消息之外且不推进 `ThreadCursor`。

## 持久化文件拷贝与缩略图

文件元数据与可复用缩略图（图片、视频、PDF）存入 SQLite（`files`），原始字节存入 OpenDAL 存储后端：

- `FileManager.copy` 在确认目标键无冲突后整份复制对象并分配新 ID 与存储键。
- `FileManager.partial_copy` 在持有源文件锁期间精确截取至指定字节偏移的前缀快照 —— Native `Codex` 分叉借此只保留已完成 Turn 的 Transcript 前缀，不受后续本机追加写入影响。
- 调用方在自身事务中提交返回元数据；事务失败时自动清理已拷贝字节。

## 中英文 FTS5 检索与超长输出 Spill

- **全文检索（`thread_messages_fts`）：** 仅索引可见的 `ThreadMessage.message_text`，在派生 SQLite FTS5 虚表中结合 Porter 英文词干提取与中文字符切分（`separate_zh_chars`），由同事务内的增删改触发器维护。因属于派生索引，重建不丢失任何历史；触发器 SQL 在 Alembic 迁移脚本中手工维护。
- **超长工具输出 Spill：** 超过上下文阈值的工具返回值会整份压缩存入数据库并签发引用句柄，超过保留期自动清理 —— 存入数据库而非宿主机临时文件，确保后续无论由哪一进程恢复会话都能可靠读取。

## Alembic 迁移规范

- **绝不手写表结构 DDL：** 所有迁移都必须针对数据库**副本**执行 `uv run alembic revision --autogenerate -m "..."` 生成（先核实 `OCTOMATE_DB_URL` 指向副本），再补充 docstring、数据回填或剔除多余变更。
- **字段注释单一事实来源：** ORM 模型列的 `comment=` 由 autogenerate 自动同步进迁移脚本，避免文档与库结构漂移。
- **Batch 模式与 Postgres 兼容：** `alembic/env.py` 与服务端共用 `OCTOMATE_DB_URL` 解析顺序，以 Batch 模式兼容 SQLite 的 `ALTER` 限制，忽略 FTS5 虚表比对，并将 SQLite Pragma 严格隔离在 SQLite 连接钩子内以保持 `postgresql+asyncpg://` 迁移路径畅通。

详见 [API 参考 → Managers](/zh/api/managers/) 与 [API 参考 → Schemas & Types](/zh/api/schemas/)。
