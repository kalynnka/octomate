---
title: Permission Modes
description: Control how much autonomy an agent has per conversation across Claude Code, Codex, DeepSeek Harness, Inkling, and ACP.
---

Permission modes control which actions an agent may execute automatically versus pausing for your approval. Start with each agent's conservative default and widen autonomy only for conversations that genuinely need it.

## Changing a conversation's mode

Open any driven conversation in `Trunkline` and pick a mode from its composer permission control. The chosen mode applies to subsequent work in that conversation (including runs triggered by slash commands).

- **Single action vs whole conversation:** To allow just one pending action, answer its [approval card](/en/usage/workflows/approvals/) rather than loosening the entire conversation's mode.
- **When a mode change takes effect:**
  - **`Claude Code` & `DeepSeek Harness`:** can apply mid-run.
  - **`Inkling`:** takes effect at the next tool deferral.
  - **`Codex`:** sent immediately when the thread is loaded and applied starting on subsequent turns.
  - **No retroactive effect:** changing modes never undoes tools that already ran and does not auto-answer an already-open approval card.
- **Native sessions:** managed directly inside your local agent's own UI. Octomate observes and records mode state without altering your local client.

## Modes by agent

| Agent | Starting mode | Other key modes to recognize |
|---|---|---|
| `Claude Code` | `default` | `plan` (planning/read-only), `acceptEdits` (auto-allows file edits), plus other modes offered by the installed Claude Code SDK |
| `Codex` | `user_review` | `auto_review` (delegates approval review automatically), `full_access` (removes usual sandbox and approval prompts) |
| `DeepSeek Harness` | `workspace-write` | Harness-supplied presets including `danger-full-access` |
| `Inkling` | `default` | `dontAsk` (skips prompts by **denying** approval-gated tools and documenting assumptions), `bypassPermissions` (auto-approves gated tools) |
| `ACP` | Provider-defined | Discovered dynamically from the connected `acp_agent` provider |

:::note[Fewer prompts does not always mean broader access]
Permission names do not carry identical semantics across agents. For instance, `Inkling`'s `dontAsk` avoids pausing for humans by **denying** approval-gated calls — which can leave steps unfinished. Always inspect its report for assumptions or skipped actions.
:::

## Choosing the right level of freedom

- Keep review enabled whenever an agent is running destructive shell commands, touching production credentials, or calling write-enabled MCP connectors.
- Even in a conservative mode, tools already permitted by that mode execute without showing a card.
- Use **Allow for session** on an approval card when you want to stop repeated prompts for one specific tool without switching the whole conversation into a permissive mode.
