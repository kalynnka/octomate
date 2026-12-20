---
title: 测试与检查
description: 运行 pytest、ruff、ty、Trunkline 测试、真机 trigger 校验与原生 Sandbox 边界集成测试。
---

Octomate 在 Python 三个包（`octomate`、`cli`、`protocol`）、`Trunkline` 前端以及文档站上保持快速的本地反馈与严格的 CI 门禁。

## 1. Python 检查（`pytest`、`ruff`、`ty`）

日常开发仅运行改动影响到的测试；提交 PR 前再跑一次全量套件：

```sh
uv run pytest tests/path/to/test_module.py              # 定向测试
uv run pytest -n 2 --dist worksteal --durations=25      # 与 CI 对齐的双进程并行跑法
uv run ruff format <paths> && uv run ruff check <paths> # 务必显式指定改动路径
uvx ty==1.0.0 check --python .venv/bin/python <paths>   # 必填类型检查器
```

核心规范：

- **`ruff` 显式传路径**：不要在功能变更中顺手格式化整棵仓库，只传改动涉及的文件路径。
- **`ty` 类型检查**：优先修正真实类型标注，不使用 `cast` 或无错误码的 `# type: ignore`。仅在与 ruff 规则冲突、工具误判运行时或测试故意传入非法参数时使用行内 `# type: ignore[ty:<rule>]`。
- **内存隔离数据库**：pytest 默认绑定开启 `PRAGMA foreign_keys=ON` 的内存 SQLite 以及每用例独立临时工作目录。需要持久化数据时使用 `in_memory_engine` Fixture 与父实体工厂（`tests.support.managers.a_thread`、`a_user`、`a_project`），不要凭空伪造父 ID。
- **公共测试桩**：`tests/support/` 提供录制型 `ChannelInk`、Tentacle 与 Model 两级脚本化 Agent、内存 Manager 桩，以及所有渲染测试复用的标准场景（`tests/support/scenarios.py`）。
- **超时保护**：每个用例限时 180 秒（含 setup/teardown），超时自动打印线程堆栈，避免阻塞 CI。

## 2. 真机触发校验（`tests/trigger/`）

调用真实模型或向真实 IM 渠道回放卡片的测试放在 `tests/trigger/` 下并标记 `@pytest.mark.trigger`，普通 `pytest` 不会执行。

- 渠道回放读取仓库根目录下被 git 忽略的 `trigger.yaml`（配合部署用的 `tentacles.yaml`）：

```yaml
trigger:
  napcat:
    chat_id: "123456789"
    user_id: "123456789"
  artifact:
    artifact_id: "019a0000-0000-7000-8000-000000000001"
    title: "Architecture diagram"
    provider_name: "Diagrams"
    viewer_url: "https://console.example.com/artifacts/019a0000-0000-7000-8000-000000000001"
```

- 执行 `uv run pytest tests/trigger -k artifact` 向每个已配置渠道发送已保存产物的预览卡片。
- 执行 `uv run pytest tests/trigger/test_inkling.py` 验证结构化回复与 `@` 提及（不会向任何聊天平台发送真实消息）。

## 3. 原生 Sandbox 边界集成测试

如需实测各 Agent Harness 原生 Sandbox（`Claude Code`、`Codex`、`DeepSeek`、`Inkling`）的文件系统与环境变量边界，请在未嵌套其他沙箱的普通终端中手动运行：

```sh
uv run --no-sync pytest tests/integration/native_sandbox --native-sandbox -ra --junitxml=/tmp/native-sandbox.xml
```

- 普通 pytest 收集会自动跳过该套件；可用 `-k claude`、`-k codex`、`-k deepseek` 或 `-k inkling` 单独运行某一个 Harness。
- `DeepSeek` 需要设置 `DSH_TEST_EXECUTABLE` 指向支持 Remote API 与 `--no-open` 的 CLI 可执行文件。
- 所有模型响应均由本地脚本模拟，不调用付费 API 或聊天平台。每项 Shell 探测都会先验证金丝雀文件在沙箱外可读写，防止损坏的测试环境产生“假通过”。
- 在 GitHub Actions 中可手动触发 **Actions → Checks → Run workflow** 并勾选 `integration_tests`，并行在 macOS 上跑完全部 Harness 并上传 JUnit 报告。

## 4. `Trunkline` 前端与文档站检查

```sh
pnpm --dir trunkline test            # Node 单元测试（CI 门禁）
pnpm --dir trunkline test:browser    # Headless Playwright Chrome 布局与交互测试
```

```sh
uv run --no-sync python docs/scripts/generate_api.py --check
pnpm --dir docs check                # Astro / TypeScript 检查
pnpm --dir docs build                # Starlight 生产构建 + Pagefind 搜索索引
```

## 5. CI 流水线分工

| Workflow | 触发范围 | 检查内容 |
|---|---|---|
| `checks.yml` | Python（`octomate/`、`cli/`、`protocol/`、tests） | Ruff、`ty`、Python 3.12 / 3.13 并行 pytest，并构建全部 3 个 Wheel 在隔离环境中验证安装 |
| `trunkline.yml` | `trunkline/` 变更 | Lint、类型检查、Node 单元测试与生产构建 |
| `docs.yml` | 所有指向 `main` 的 PR 与推送 | 静态刷新 Griffe API 页面、运行 `astro check` 并构建 Starlight 站点 |
| `pr-title.yml` | 所有 PR | 校验 PR 标题符合 Conventional Commits 规范 |
