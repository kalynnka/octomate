---
title: 协作与发布
description: 了解方案评审、Conventional Commits、Python 包和应用的发布流程，以及如何将 Mac 应用从 Beta 推进到 RC。
---

Octomate 在同一个 Release Please PR 中评审三个 Python 包、Web 应用和 Mac 应用的下一个版本。每个组件都有独立的版本号和 Changelog。

## 1. 方案拆解与可评审单元

较大的改动在动工前会先写清项目方案（包含 **TL;DR**、**Outcome**、**Not this**、**What already exists**、**Requirements**、**Direction** 及被否决的备选方案、**Units**、**Risks**、**Open questions** 与 **Acceptance**），再拆分为单个可一次读完的变更单元：

- **按阅读顺序分层**：跨层改动依次为 Schema 与 Model → Manager → 调用方。
- **方案修订留痕**：方案是决策记录而非覆写草稿 —— 新决策推翻旧结论时，用删除线保留旧句并在下方标注日期写明新结论，让后来者知道哪些方向已被评估过（仅已收敛的 Open questions 可删除）。
- **分支命名**：`<kind>/<slug>`，`kind` 取自 `feat`、`fix`、`docs`、`chore`、`refactor`、`test`、`perf`（不要以人名或 Agent 工具名作为前缀）。

## 2. Pull Request 与 Conventional Commits

使用 **Squash and merge** 合并 PR。保留 PR 标题作为 Squash commit 的标题，正文通常留空。需要指定版本时，请确保最终合入 `main` 的 commit 正文保留 `Release-As` 尾注。

[PR 标题检查](https://github.com/kalynnka/octomate/blob/main/.github/workflows/pr-title.yml) 强制校验以下格式：

```text
<kind>: <lowercase description>
<kind>(<scope>): <lowercase description>
<kind>(<scope>)!: <breaking change description>
```

- **允许的 kind**：`feat`、`fix`、`docs`、`chore`、`refactor`、`test`、`perf`。
- **破坏性变更**需要在 `:` 前紧贴添加 `!`。对于 Python 包，用 `core`、`cli`、`protocol` 或 `core,cli` 这样的组合标明受影响的组件。使用 `gateway`、`inkling` 等功能模块 Scope 或省略 Scope 时，默认归属 `octomate` 核心包。
- **同步依赖范围**：当 `protocol` 或 `cli` 的破坏性变更影响下游消费方时，在同一 PR 中同步更新其兼容版本范围。

## 3. 评审与发布版本

[Release 工作流](https://github.com/kalynnka/octomate/blob/main/.github/workflows/release.yml) 会把 `main` 上可发布的变更汇总到一个发布 PR 中。逐项检查版本号和 Changelog，**准备好发布所列组件时再合并发布 PR**。可以先积累多次变更，再统一发布。

| 组件 | 源码范围 | Git Tag 示例 |
|---|---|---|
| 服务端 | `octomate/`、`tentacles/` 及根目录项目元数据 | `octomate-v0.2.0` |
| CLI | `cli/` | `octomate-cli-v0.0.8` |
| Protocol | `protocol/` | `octomate-protocol-v0.0.6` |
| Web 应用 | `app/` | `octomate-web-v0.1.0` |
| Mac 应用 | `desktop/`、内置 Web UI 和 Python 核心服务 | `octomate-app-v0.1.0-beta.1` |

在 `1.0.0` 之前，Python 包和 Web 应用遇到破坏性变更时递增次版本号，遇到新功能或修复时递增修订号。

Web 修复以及 `octomate/`、`tentacles/`、`pyproject.toml` 或 `uv.lock` 中的核心服务变更也会触发 Mac 应用发布。仅修改 Mac 应用时，Web 和核心服务版本保持不变。每个 commit 在每份 Changelog 中只出现一次。内置组件的 `Release-As` 尾注只影响该组件的版本。

工作流在发布 PR 上运行 `uv lock`。合并后，Release Please 创建 Git Tag 和 GitHub Release。检查通过后，CI 将本次发布的 Python 包上传到 PyPI，并将 Web 应用的 `.tar.gz` 和 Apple 芯片版 Mac 应用的 `.dmg` 分别上传到对应的 [GitHub Release](https://github.com/kalynnka/octomate/releases)，每个文件都附带 `.sha256` 校验文件。

### 将 Mac 应用从 Beta 推进到 RC

[应用发布配置](https://github.com/kalynnka/octomate/blob/main/release-please-config.json) 将首个版本设为 `0.1.0-beta.1`。之后每次发布应用时，后缀中的序号自动递增。GitHub 会将这些版本标记为预发布版本。

1. 选择一个仅修改 `desktop/` 的 PR。在 Squash 合并对话框中，将目标版本写入 commit 正文，保留下例中的空行。

   ```text
   chore(app): prepare the first release candidate

   Release-As: 0.1.0-rc.1
   ```

2. 检查**接下来的发布 PR**，确认 Mac 应用版本为 `0.1.0-rc.1`。合并该 PR 即可发布 `octomate-app-v0.1.0-rc.1`。后续版本会自动递增至 `rc.2`、`rc.3`，无需再写尾注。
3. 准备发布 `0.1.0` 时，将 `packages.desktop.prerelease` 设为 `false`，并保留 `versioning` 的值 `prerelease`。同步更新[发布测试](https://github.com/kalynnka/octomate/blob/main/.github/release/bundled-web.test.cjs)中的预期值。等到有待发布的应用变更后，确认发布 PR 中的版本号已去掉后缀，再合并。

:::tip[构建供测试的草稿版本]
在 **Actions → Release app → Run workflow** 中输入尚未使用的 RC 版本号，即可构建供评审的 DMG。[手动工作流](https://github.com/kalynnka/octomate/blob/main/.github/workflows/release-app.yml)会创建未公开的草稿，Release Please 的 manifest 保持不变。请为自动发布预留另一个版本号。
:::

## 4. 线协议兼容性

`octomate-cli` 无需服务端包即可独立安装，内部包依赖声明兼容范围而非锁死单一版本：

- 兼容的服务端升级**不需要**同步升级客户端。
- 原生 Transcript 流在握手阶段校验**线协议版本号**（而非包版本号），版本不匹配时会明确报出双方版本号并拒绝连接。
- 破坏性线协议变更需同步递增协议号并更新上下游兼容范围。
- Hook 路由与 `Octomate MCP` 接口对旧版客户端保持向后兼容。

发版至 PyPI 不会自动改动运行中的服务；运维升级步骤请查阅 [升级与备份](/zh/get-started/operations/upgrading/)。
