---
title: Threads & Chat Rooms
description: Continuous DMs, isolated Group Chat task Threads, quoted continuations, mid-turn Steering, and platform routing differences.
---

Use a **Thread** for one focused piece of work and keep replying inside it to preserve context. A **chat room** (a `Group Chat` or a platform DM surface) is the broader space where many unrelated topics arrive.

## Start in a room, continue in a thread

Mention the bot in a shared `Group Chat` to open an isolated task `Thread`. Octomate seeds that new thread with a bounded recap of recent room messages (`recap.messages`, default `16`; `recap.characters`, default `1000`), and from then on every reply inside the thread goes directly to the owning agent — no `@`-mention or recap needed.

> Help me plan the launch. Start with the key decisions we need to make this week.

Then, inside the reply thread:

> Turn those decisions into a checklist and flag what still needs my input.

- **Continuous `DM` (default):** on `Lark / Feishu`, `Discord`, `NapCat`, and `Trunkline`, top-level `DM`s follow `dm_strategy: "continuous"` — messages stay in one continuous session with full conversation history rather than opening a sub-thread per message.
- **Threaded `DM` (`Slack`):** `Slack` defaults to `dm_strategy: "thread"`, opening a clean sub-thread under each top-level DM message so independent topics stay separated.
- **Quoted task continuation:** in a `Group Chat`, quoting or replying to a message belonging to an earlier task continues that task (on platforms without native sub-threads such as `NapCat`) or forks cleanly into a task sub-thread instead of starting cold.

:::note[Registered owner required]
Starting an agent task requires a linked Octomate account (`owner_id`). Link your channel `Profile` first (see [Accounts & Tokens](/en/get-started/operations/accounts/#link-channel-profiles)).
:::

## Mid-turn follow-ups and Steering

**Steering works across every connected channel** — you do not have to wait for a long-running turn to finish before adding context or correcting course:

- **All channels supported:** in `Trunkline`, `Slack`, `Lark / Feishu`, `Discord`, or `NapCat`, sending a follow-up inside an active `Thread` (or continuous `DM`) advances `ThreadCursor` and dispatches a `NudgeSignal` to the running invocation without aborting the turn.
- **Dedicated `Trunkline` controls:** while a turn is active and the harness is ready, `Trunkline`'s composer exposes both **Stop (`■`)** and **Steer (`↵`)** (configured under **Settings → Preferences → Composer**). Press `Enter` (or `⌘↵` / `Ctrl+↵` in the expanded composer) to send follow-up text, attachments, or inline diff review comments immediately.
- **How each runtime handles a follow-up:**
  - **`Codex`:** injects the follow-up directly into the live running turn (`turn.steer`) and advances the thread cursor immediately.
  - **`Claude Code`, `Inkling`, `DeepSeek Harness`, and `ACP`:** records the follow-up on the thread cursor (`ThreadCursor.target`) and automatically starts the next turn with all pending follow-ups as soon as the active turn finishes cleanly.
- **What still waits for the turn to settle:** changing `model`, `projects`, `worktree`, `permission_mode`, or `effort` — or sending a follow-up while an interrupt is already in flight — is refused while the thread is still awake.

## Where each platform continues

| Where you start | DM strategy | Where Group Chat tasks run |
|---|---|---|
| `Trunkline` | Continuous private threads (one per conversation) | — (every thread is private) |
| `Slack` | Sub-thread per top-level DM (`thread`) | Sub-thread rooted at your opening message |
| `Lark / Feishu` | Continuous 1:1 session (`continuous`) | Sub-thread opened by the bot |
| `Discord` | Continuous 1:1 session (`continuous`) | Public sub-thread opened by the bot |
| `NapCat` | Continuous 1:1 session (`continuous`) | Tracked task thread inside the same group (no native sub-threads) |
| Local Native Session | Local CLI/IDE session (tailed into `Trunkline`) | — |

## Channel differences & ownership

- **`Slack` & `Lark / Feishu`:** mention the bot to start a new task in a shared room when `mention_only` is enabled. Simply replying to a bot message outside an active task thread does not count as a mention.
- **`Discord`:** either `@`-mentioning the bot or replying directly to its message addresses it. New server task threads are public — use a DM or a private thread for sensitive work.
- **`NapCat`:** mention the bot for each group request when `mention_only: true`; DMs need no mention. Quoted replies stay inside the same chat without creating native sub-threads.
- **`Trunkline`:** every conversation is already an isolated private thread — no mention required.
- **Switching agents or channels:** keep the same agent by replying in-thread, hand off to a different agent with [Summon](/en/usage/workflows/gateway/#summon), move private work across channels with [Teleport](/en/usage/workflows/gateway/#teleport), or pull a `Group Chat` topic private with [Scheme](/en/usage/workflows/gateway/#scheme).
- **Visibility & history:** your accessible history covers conversations you participated in across your linked profiles — joining a group chat does not expose unrelated past group threads to your account (see [History](/en/usage/workflows/history/)).
