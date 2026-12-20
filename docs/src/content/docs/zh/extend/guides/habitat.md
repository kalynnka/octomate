---
title: 开发 Habitat Provider
description: 实现新 Habitat Provider 的指南：ManagedHabitat、WorkspaceHabitat 与 HostedHabitat、Volume 挂载、Profile 隔离、进程执行与 REH 支持。
---

`Habitat` 是 `Agent` 远端运行的执行环境：对 `Agent` 提供持久化 `Project Volume` 与隔离 `Sandbox`，对人提供 `REH`（Remote Extension Host）用于远程文件浏览与本机 IDE 接入。

动手前建议先阅读 [Habitats & Volumes](/zh/concepts/architecture/habitats-and-volumes/)，了解存储布局与凭据隔离不变量。

## 1. 选择合适的基类

`octomate/habitat/base.py` 划分了三层抽象：

| 基类 | `HabitatType` | 适用场景 |
|---|---|---|
| `Habitat` | — | 核心抽象契约（`Volume` 挂载、`REH` 生命周期、`bootstrap`、`run`、`stop`） |
| `WorkspaceHabitat`（继承 `ManagedHabitat`） | `workspace` | 宿主机内按单个 `Workspace` 调用收窄边界的隔离（如 `native`、`SRT`） |
| `HostedHabitat`（继承 `ManagedHabitat`） | `hosted` | 独立容器或 microVM，可在内部托管完整 `Agent` Harness（如 `SBX`） |

`WorkspaceHabitat` 与 `HostedHabitat` 均继承自 `ManagedHabitat`，后者已经通过 `REH` RPC 自动实现了 `prepare`（区分私有 Profile `Volume` 与共享 `Volume`）、`workspace_backend`、`mkdir`、`resident`、`run` 与 `realpath`。

## 2. 必须守住的核心不变量

1. **`Volume` 独立于 Core 宿主机**：不要假设 Core 进程总能直接读写 `Habitat` 内的文件系统。跨边界传递数据应使用存储引用或 `REH` RPC，并在 `Habitat` 内部解析目标路径。
2. **强制执行 `profiles/` 隔离**：`Habitat.mount_key(volume)` 会拒绝 `provider` 与当前 `self.config.provider` 不一致的 Profile `Volume`（抛出 `HabitatError`）。`ManagedHabitat.prepare_profile` 会校验 Profile 归属 `self.user_id` 且不包含符号链接逃逸。像 `SBX` 这类托管型 Provider **绝不能**挂载其他 `Habitat` 的 `profiles/` 目录。
3. **`stop()` 保留持久化数据**：停止 `Habitat` 仅释放运行中进程、Socket 与 `REH` 任务，必须完好保留 `Project`、`Home`、`Environment` 与 `Attachment` 等持久化 `Volume`。

## 3. 需要实现的成员

### 通用成员（`ManagedHabitat` 子类）

| 成员 | 职责 |
|---|---|
| `id`（property） | 当前 `Habitat` 实例的稳定标识符 |
| `start_runtime()` | 在挂载 `Volume` 与启动 `REH` 之前启动或校验底层运行时 |
| `reh_directory`（property） | `Habitat` 内部存放 `REH` 二进制与 `node` 的 `PurePosixPath` |
| `prepare_reh()` | 在 `Habitat` 内就绪 `REH` 并返回 `RehPaths`（启动命令及可选 Unix Socket 路径） |
| `bootstrap(*command, workdir, env)` | 异步上下文管理器，将双工 stdio 直连到 `Habitat` 内进程（用于启动 `REH` 与挂载脚本） |
| `stop()` | 关闭 `REH`（`await self.stop_reh()`）并回收运行时资源，不删除持久化 `Volume` |

### `WorkspaceHabitat` 专属接口

- `scope(cwd, *, additional_dirs=(), read_only=False, read_paths=(), state_paths=(), required_credentials=frozenset())`：异步上下文管理器，为单次调用建立 `Workspace` 级边界，并在退出时回收所有子进程。须强制执行 `protected_paths`（除非经 `required_credentials` 显式授权，否则拒绝访问私有 Profile）。
- `command_prefix()`：返回供宿主机侧 Harness（如 `Codex`、`DeepSeek`）启动受限命令的 argv 前缀。启动失败时的输出必须包含 `'habitat-execution-start:'` 标记。

### `HostedHabitat` 专属接口

- `remove()`：永久删除托管 VM 或容器实例，同时保留宿主机侧持久化 `Volume`。
- `publish(port)`：异步上下文管理器，将 Guest 内部 TCP 端口暴露给 Core（当没有共享 Unix Socket 时，`Habitat` 基类会自动通过它将 `REH` 桥接为 WebSocket）。

## 4. 开箱即用的 `REH` 生命周期

`Habitat` 基类已经封装好 `REH` 启动、监听输出解析（`Extension host agent listening on ...`）、按需 RPC 客户端复用（`await self.rpc()`）以及屏蔽取消信号的优雅关闭（`stop_reh()`）。Provider 只需提供 `prepare_reh()`、`reh_directory`、`bootstrap(...)`，以及（对 `HostedHabitat`）`publish(port)`。

`REH` 就绪后，`ManagedHabitat` 自动获得三项能力：

- `workspace_backend(cwd)` → `RehWorkspaceBackend`，支撑 `Trunkline` 的远程文件浏览、搜索与 Git Diff。
- `run(command, workdir=...)` → `RemoteCommands`，内置超时/输出截断与取消时的前台进程树清理。
- `resident(*command, workdir=...)` → 经由 `REH` 转发的双工 stdio 通道，供常驻 `Agent` Harness 使用。

## 5. 注册与隔离验证

1. 在 `octomate/config/habitat.py` 中新增配置变体并指定唯一 `provider` 字面量。
2. 在 `HabitatManager`（`octomate/managers/habitat.py`）中接入构造逻辑。
3. 编写隔离测试确认：
   - `Workspace` 内读写正常。
   - 越界读写与符号链接逃逸被拒绝。
   - 跨用户或跨 `provider` 的 `profiles/` 挂载抛出 `HabitatError`。
   - `stop()` 清理 `REH` 与子进程后，`Volume` 数据依然完整。

接口详情见 [API Reference: Habitats & Volumes](/zh/api/habitats/) 与 [API Reference: Providers](/zh/api/habitats/providers/)。
