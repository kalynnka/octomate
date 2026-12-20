---
title: Skill Packs
description: 通过 GitHub、Vercel npx skills add、ZIP 或文件映射安装用户私有的标准 Agent Skill Packs，并经 Octomate MCP 暴露给所有 Agent。
---

**Skill Pack** 是一份经过完整校验的标准 Agent Skills 快照（包含 `SKILL.md` 及相对路径附属资源），保存在你的个人账号存储中，并通过 `Octomate MCP`（FastMCP `SkillManifestProvider`）按需暴露给本地与远端 Agent 发现和读取。

## 支持的安装来源

你可以通过 `Trunkline` 的 **Settings → Skills** 面板安装，或直接让 Agent 调用 `skill_install`：

| 来源 | 使用方式 | 说明与安全约束 |
|---|---|---|
| **GitHub URL** | 传入公开仓库或技能子目录 URL | 通过受限 Git 在固定 Commit 拉取静态快照，绝不执行仓库内脚本 |
| **Vercel `npx skills add`** | 直接粘贴 `npx skills add ...` 命令（`source: vercel`） | 仅解析命令指向的来源，绝不执行 `npx`；携带 `--skill <name>` 仅装指定技能，省略则整包安装 |
| **ZIP 上传** | 在 `Trunkline` 上传标准技能 ZIP 压缩包 | 最多 512 个未加密常规文件、总大小上限 16 MiB，全程在内存校验 |
| **直接传入文件映射** | 向 `skill_install` 传入含 `SKILL.md` 的路径到内容映射（`utf-8` 或 `base64`） | 整包通过 FastMCP 校验后再原子持久化 |

> 安装这个 GitHub 技能目录到我的账号下，然后确认 `SKILL.md` 已可读取。

## 管理与隔离规则

- **按用户严格隔离：** 每个 Skill Pack 归属当前 Octomate 用户账号，不同用户互不可见；同一用户跨 `Trunkline`、各 IM Channel 与本地接入的 Agent 共享同一份技能库。
- **细粒度卸载（`skill_remove`）：** 按单个技能 ID 卸载即可（或在 `Trunkline` 中删除）。同一 Pack 中的其他技能不受影响；当移除 Pack 中的最后一个技能时，系统自动清理空 Pack。
- **不可变快照语义：** 安装时即完成校验与入库，Agent 读取时无需访问外部网络或重新拉取远端仓库。
