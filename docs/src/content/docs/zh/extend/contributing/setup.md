---
title: 开发环境搭建
description: 在本地运行 Octomate 后端、Trunkline 前端、Astro Starlight 文档站与 VS Code 调试任务。
---

本页说明如何在本地启动 Octomate 后端、`Trunkline` 前端与文档站开发预览。

## 1. Python 后端（`octomate`、`cli`、`protocol`）

在仓库根目录执行：

```sh
git clone https://github.com/kalynnka/octomate.git
cd octomate
uv sync --all-extras
uv run alembic upgrade head          # 在 .octomate/ 下初始化本地开发数据库
uv run octomate service serve --reload
```

- `uv sync --all-extras` 会将运行时、全部可选 Tentacle extras（`codex`、`claude`、`inkling`、`lark`、`discord`、`slack`）、开发与文档依赖组安装至 `.venv/`；也可以按需改用 `--extra <name>` 仅安装所需集成。
- 本地开发数据库位于仓库内的 `.octomate/octomate.db`。pytest 套件始终使用内存 SQLite，绝不会触碰 `.octomate/octomate.db`。

## 2. `Trunkline` 前端工作台

`Trunkline` 是位于 `trunkline/` 下的独立 React 19 + Vite 工程：

```sh
pnpm --dir trunkline install
pnpm --dir trunkline dev
```

Vite 开发服务器会自动将 `/api` 与 WebSocket 代理到本地 Octomate 服务。

## 3. 文档站（Astro Starlight）

双语文档站位于 `docs/`，并直接复用 `trunkline/` 中的 Lonetrail 设计 Token 与字体资源：

```sh
pnpm --dir docs install
pnpm --dir docs dev
```

访问 `http://127.0.0.1:4321/`（自动跳转到 `/en/`）。在 VS Code 中也可以直接从“运行和调试”面板启动 **`Docs (reload)`**。

修改 Python Docstring 或签名后，运行以下命令刷新静态 API 参考页：

```sh
uv run --no-sync python docs/scripts/generate_api.py
```

## 4. 调试本地原生 CLI 接入

仓库内置了两个 VS Code 任务 —— **Octomate: debug attachment on** 与 **Octomate: debug attachment off**，可一键将 `Codex` 与 `Claude Code` 的本地 Hook 及用户级 MCP 条目在本地开发服务与独立安装的 CLI 之间切换：

- **off** 任务会切回独立安装的 `octomate` CLI（可用 `octomate upgrade` 单独升级）。
- 切换后需重启对应 Agent 运行时以重新加载 MCP 条目。
- 若曾以 `local` 或 `project` 作用域安装过 `Claude Code` 的 MCP 条目，它会覆盖用户级条目；如需跟随调试开关，请在该项目目录下用对应作用域执行 `octomate claude mcp uninstall`。
