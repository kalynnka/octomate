---
title: 协作与发布
description: 方案编写规范、Conventional Commits PR 标题、Squash 合并、Release Please 三包独立发版与线协议兼容性约定。
---

Octomate 采用先落书面方案再分步评审的协作方式，并通过 Release Please 对三个 Python 包进行独立发版。

## 1. 方案拆解与可评审单元

较大的改动在动工前会先写清项目方案（包含 **TL;DR**、**Outcome**、**Not this**、**What already exists**、**Requirements**、**Direction** 及被否决的备选方案、**Units**、**Risks**、**Open questions** 与 **Acceptance**），再拆分为单个可一次读完的变更单元：

- **按阅读顺序分层**：跨层改动依次为 Schema 与 Model → Manager → 调用方。
- **方案修订留痕**：方案是决策记录而非覆写草稿 —— 新决策推翻旧结论时，用删除线保留旧句并在下方标注日期写明新结论，让后来者知道哪些方向已被评估过（仅已收敛的 Open questions 可删除）。
- **分支命名**：`<kind>/<slug>`，`kind` 取自 `feat`、`fix`、`docs`、`chore`、`refactor`、`test`、`perf`（不要以人名或 Agent 工具名作为前缀）。

## 2. Pull Request 与 Conventional Commits

仓库仅启用 **Squash and merge**（禁用 merge commit 与 rebase merge）。合并时请保留默认设置 —— Squash 标题与 PR 标题一致、Body 留空，使每个 PR 在 Changelog 中恰好对应一条清晰记录。

[PR 标题检查](https://github.com/kalynnka/octomate/blob/main/.github/workflows/pr-title.yml) 强制校验以下格式：

```text
<kind>: <lowercase description>
<kind>(<scope>): <lowercase description>
<kind>(<scope>)!: <breaking change description>
```

- **允许的 kind**：`feat`、`fix`、`docs`、`chore`、`refactor`、`test`、`perf`。
- **破坏性变更（`!`）**：在 `:` 前紧贴添加 `!`。由于 Squash Body 保持为空，PR 标题必须自带 `!`，并用 `scope` 指明受影响的包（`core`、`cli`、`protocol`，多包用逗号连接如 `core,cli`）。功能模块 Scope（如 `gateway`、`inkling`）或省略 Scope 默认归属 `octomate` 核心包。
- **同步依赖范围**：当 `protocol` 或 `cli` 的破坏性变更影响下游消费方时，在同一 PR 中同步更新其兼容版本范围。

## 3. 三包独立发版（Release Please）

三个 Python 发行包通过同一个 Release Please PR 按变更路径各自独立升级版本：

| 包名 | 源码范围 | Git Tag |
|---|---|---|
| `octomate` | `octomate/` 及根目录项目元数据 | `octomate-vX.Y.Z` |
| `octomate-cli` | `cli/` | `octomate-cli-vX.Y.Z` |
| `octomate-protocol` | `protocol/` | `octomate-protocol-vX.Y.Z` |

- Release Please 根据改动路径归类提交（`tests/`、`docs/`、`trunkline/`、CI 与编辑器配置均排除在服务端发版触发之外，见 `release-please-config.json`）。
- 在 `1.0.0` 之前，破坏性变更升级次版本号（minor），新功能与修复升级修订号（patch）。
- 发布分支更新时，工作流会自动运行 `uv lock` 并提交 lockfile 变更以触发完整 CI 检查。
- 合并发布 PR 后，Release Please 为发生变动的包创建 GitHub Release 与 Tag，CI 在 Python 3.12 与 3.13 上验证并在临时环境中安装测试客户端/服务端 Wheel，全部通过后由各包的 Trusted Publisher 任务推送到 PyPI。

## 4. 线协议兼容性

`octomate-cli` 无需服务端包即可独立安装，内部包依赖声明兼容范围而非锁死单一版本：

- 兼容的服务端升级**不需要**同步升级客户端。
- 原生 Transcript 流在握手阶段校验**线协议版本号**（而非包版本号），版本不匹配时会明确报出双方版本号并拒绝连接。
- 破坏性线协议变更需同步递增协议号并更新上下游兼容范围。
- Hook 路由与 `Octomate MCP` 接口对旧版客户端保持向后兼容。

发版至 PyPI 不会自动改动运行中的服务；运维升级步骤请查阅 [升级与备份](/zh/get-started/operations/upgrading/)。
