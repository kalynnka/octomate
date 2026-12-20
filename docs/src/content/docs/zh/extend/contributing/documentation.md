---
title: 文档规范
description: Octomate 文档站的 5-Tab 结构、双语术语约定、Lonetrail 主题、静态 Griffe API 生成与构建验证流程。
---

Octomate 文档站基于 **Astro Starlight** 构建，样式直接复用 `Trunkline` 的 Lonetrail 设计 Token，Python API 参考页由 **Griffe** 静态生成，并通过 `.github/workflows/pages.yml` 从 `main` 自动发布。本页是任何人（或 Agent）维护文档时必须遵守的契约。

## 1. 五栏按角色分流的结构

每条事实只应归属**唯一一个**主标签页，其他页面通过链接引用，避免多处复制导致漂移。

| 标签页 | 回答的核心问题 | 目标读者 |
|---|---|---|
| **快速开始（Get Started）** | 如何快速启动、配置并接入客户端？ | 运维与首次部署者 |
| **使用指南（Usage）** | 如何启用各集成并在日常工作流中使用？ | 日常使用者 |
| **核心概念（Concepts）** | 为什么这样设计，各层协议不变量是什么？ | 阅读架构的开发者 |
| **扩展开发（Extend）** | 如何开发新 `Tentacle`、UI 客户端、`Habitat` 或参与贡献？ | 扩展作者与贡献者 |
| **API 参考（API Reference）** | 某个 Python 符号的准确签名与说明是什么？ | 从源码静态生成，严禁手改 |

- 每个标签页均以简短的总览页（`index.mdx`）开头，引导读者进入各子分区。
- 所有页面都必须注册在 `docs/astro.config.mjs` 的 `starlightSidebarTopics` 中，不保留未收录的孤立页面。
- 静态 REST API 参考文档在通用公共 Client API 定型前暂缓生成；实时接口请引导读者查看运行实例的 `/docs`。

## 2. 中英双语对称与术语保留规则

**快速开始**、**使用指南**、**核心概念**与**扩展开发**下的全部页面必须在 `docs/src/content/docs/en/` 与 `docs/src/content/docs/zh/` 保持路径完全一致的双语版本。

- **API 参考（`api/**/*.md`）**仅生成于 `en/api/`（由 `docs/scripts/generate_api.py` 产出），Starlight 会自动在 `/zh/api/...` 下回退展示英文符号页，无需复制 50 多份重复文件；仅 `api/index.mdx` 保留中英两份。
- **中文页面请不要翻译 Octomate 领域术语与技术名词**：`Tentacle`、`Agent`、`Channel`、`Nerve`、`Signal`、`Impulse`、`Chromo`、`Ink`、`Feeler`、`Siphon`、`Reflex`、`Habitat`、`Volume`、`Profile`、`Workspace`、`Trunkline`、`Gateway`、`Summon`、`Teleport`、`Scheme`、`Commission`、`Whisper`、`Tailer`、`REH`、`SRT`、`SBX`、`Session`、`Thread`、`Conversation`、`Worktree`、`MCP`、`ACP`、`OAuth`、`CLI`、`REST`、`WebSocket`、`SQLite`、`Docker`、`Diff`、`Sandbox` 等一律保留英文原文，外围使用自然、清晰、书面化的中文说明。
- **不要将产品限定在“编码 / coding”**：统一面向通用 AI `Agent` 与 `Workspace` 协作场景表述。
- **概念词典悬停提示（`docs/src/data/glossary.mjs`）：** 新增核心领域术语时在 `glossary.mjs` 中同步补充中英释义，Sätteri HAST 插件会自动在指南页每个 `##` 节首次出现处注入交互式悬停卡片；并保持 `concepts/architecture/vocabulary.md` 同步。
- **禁止出现工单号**（如 `OCTO-xxx`、`P-OCTO-xxx`）：直接写清原因本身。

## 3. 各类改动应更新的页面

| 你的代码改动 | 对应更新位置 |
|---|---|
| 新增或调整配置字段 | 在 Python 源码中完善 `Field(description=...)`，API 生成器会自动收录；仅当改变用户操作步骤时才在指南页补充。 |
| 新增或调整 CLI 选项 | 更新 CLI 的 Docstring / 帮助文案（API 生成器自动收录），并同步用到该命令的部署或客户端接入页。 |
| 修改某个 `Tentacle` 行为 | 更新对应的 `usage/agents/` 或 `usage/channels/` 页面（中英双语），若能力矩阵变化则同步总览页。 |
| 新增或调整 `Gateway` 能力 | 更新 `usage/workflows/gateway.md`（若工具名或可用性变更，同步 `usage/workflows/octomate-mcp.md`）。 |
| 修改 `Reflex` 状态图 | 更新 `concepts/architecture/nerve-and-reflex.md` 及其 Mermaid 图。 |
| 变更扩展契约 | 同步 `concepts/protocols/` 协议说明与 `extend/` 开发指南。 |
| 变更持久化表结构 | 仅在核心领域实体形态变化时更新 `concepts/architecture/persistence.md`。 |
| 仅修改 Python Docstring | 重新运行 `docs/scripts/generate_api.py`（或由 CI 自动刷新）。 |

## 4. 写作与格式规范

- **一切以代码为准**：落笔前核对实际 CLI `--help`、配置默认值、路由处理器与 Manager 方法；当旧文档与代码不一致时，以代码为准修正文档。
- **Starlight 语法约定**：
  - Frontmatter 的 `title:` 会直接渲染页面一级标题，正文**不要**再写重复的 `# H1`。
  - 提示框统一使用 Starlight 语法（`:::note[标题]`、`:::tip`、`:::caution`、`:::danger`）；选项卡使用 `.mdx` 中的 `<Tabs>` / `<TabItem>`。
  - 站内链接统一使用带语言前缀与尾斜杠的绝对路径（`/zh/.../` 与 `/en/.../`），禁止使用相对 `.md` 路径。
  - 指向 `docs/` 之外仓库文件的链接使用完整 GitHub URL。
- **使用虚构示例**：统一使用 `example.com`、占位 Token 与示例路径，严禁把真实域名、本机路径或凭据写入文档。
- **保持 `README.md` 与 `README.zh-CN.md` 精炼**：README 只做产品定位与导航入口，具体部署步骤与矩阵留在文档站并通过链接跳转，防止两处漂移。

## 5. 静态 API 参考生成（`docs/scripts/generate_api.py`）

`docs/scripts/generate_api.py` 使用 **Griffe** 以纯静态模式（`allow_inspection=False` + `griffe_pydantic`）解析 `octomate`、`octomate_protocol` 与 `octomate_cli`，不会导入服务端运行时，也无需安装平台 SDK 依赖：

```sh
uv run --no-sync python docs/scripts/generate_api.py          # 重新生成 en/api/**/*.md
uv run --no-sync python docs/scripts/generate_api.py --check  # 校验生成页面与源码一致
```

API 参考严格限定在**核心契约、Manager、Schema、Config、Habitat、Protocol 与 CLI** 范围；各具体平台/运行时实现（`claude`、`codex`、`slack`、`lark`、`discord`、`napcat`、`trunkline.routes`）刻意不纳入核心 API 参考，以维持清晰的模块边界。

## 6. 本地预览与构建检查

```sh
pnpm --dir docs dev       # http://127.0.0.1:4321/（或在 VS Code 运行 "Docs (reload)"）
pnpm --dir docs check     # Astro 与 TypeScript 严格检查
pnpm --dir docs build     # 生产构建 + Pagefind 搜索索引
```

如需在隔离环境验证 `docs` Python 依赖组（与 CI 一致）：

```sh
UV_PROJECT_ENVIRONMENT=/tmp/octomate-docs uv sync --locked --only-group docs
UV_PROJECT_ENVIRONMENT=/tmp/octomate-docs uv run --no-sync python docs/scripts/generate_api.py --check
```

切勿在主 `.venv/` 中运行 `--only-group docs`，否则 `uv sync` 会卸载该组之外的服务端依赖。

## 7. 自动发布

- `.github/workflows/docs.yml` 在每个指向 `main` 的 PR 与推送时触发：安装独立 `docs` Python 依赖组、执行 `generate_api.py`、运行 `pnpm --dir docs check` 并构建 `docs/dist`。
- `.github/workflows/pages.yml` 在推送到 `main` 后通过 GitHub Pages Actions 将 `docs/dist` 发布至 `https://kalynnka.github.io/octomate/`。
