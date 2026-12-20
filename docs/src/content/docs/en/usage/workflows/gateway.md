---
title: Gateway
description: Teleport active local sessions onto your server asynchronously, Summon other agents, Scheme into DMs, Commission background tasks, and Send results across channels.
---

`Gateway` is the routing layer connecting your local agents, your server, and every linked chat channel. You do not need to memorize tool names — describe where you want the work to go in plain language, use `Trunkline`'s `/` slash finder or header split button, or let an agent call `Octomate MCP` tools directly.

> Where can we continue this conversation, and which agents are available there?

## Teleport

**`Teleport`** (`gateway_teleport`) moves a private conversation — **including an active local `Claude Code` or `Codex` session** — onto your server or into another connected channel with its full conversation history, model, effort, permission mode, and project workspace snapshot.

> Continue this in my private conversation on Slack and pick up from step 3.

### Local-to-server asynchronous continuity

Start work on your laptop in `Claude Code` or `Codex`, then Teleport it to `Trunkline`, `Slack`, `Lark / Feishu`, or a private `Discord` thread so it keeps running asynchronously on your server inside an isolated `Habitat` — even after you close your laptop. Your original local session stays intact and usable.

- **How native Teleport identifies the session:** `Codex` names its thread on every MCP call, and `Claude Code` stamps its session ID automatically through the `PreToolUse` hook installed by `octomate claude hooks install`.
- **Pre-flight validation:** Native Teleport verifies transcript ownership, the latest fully uploaded completed turn, its permission mode, model compatibility on the target route, and import metadata before creating or announcing any destination thread. Missing history or an unavailable model is refused cleanly without creating a dangling thread.
- **Same-runtime rule:** The destination channel must expose an agent of the same runtime; its first compatible route handles the import and continues the history in a driven session.

### Approvals, continuation, and destination rules

- **Tool approval:** When triggered by an agent, `Teleport` goes through that harness's normal tool approval policy before Gateway validates the destination (so a denied approval stops the move, and a rejected destination goes back to the agent to fix). `Trunkline`'s own Teleport button is already your explicit request, asks nothing extra, and warns before submitting if a private thread would land in a shared channel.
- **Immediate vs paused landing:** An agent-triggered Teleport decides whether to continue immediately at the destination or pause there; `Trunkline`'s UI Teleport opens the landed thread ready for your next message (or runs your optional prompt right away).
- **Per-channel destinations:**
  - **`Trunkline`:** always opens a new private thread (including when Teleporting from another `Trunkline` thread).
  - **`Slack` & `Lark / Feishu`:** opens a sub-thread under your linked DM or any channel/group you and the bot both share. Existing sub-threads cannot nest another sub-thread.
  - **`Discord`:** accepts eligible text and forum channels (`chat_type="group"`, channel ID in `chat_id`) after checking membership and thread permissions. Private source conversations land in private threads; forum posts are always public (indicated by `shared` on the returned address). Discord DMs cannot host isolated threads.
  - **`NapCat`:** has no thread primitive; `Inspect` marks it with `metadata.barred` and `Teleport` refuses it.
- **Privacy boundary:** Only private conversations (native sessions, `Trunkline` threads, Slack DM threads, Lark 1:1 chats, Discord private threads) can Teleport across destinations. For a task that began in a shared `Group Chat`, use [Scheme](#scheme) to continue privately with a brief.

### Carrying or attaching a `Project`

- **Carrying an existing project:** Teleporting out of a project-bound thread lands on the same project with an independent workspace snapshot (including uncommitted changes and ignored files such as `.env`), leaving the source workspace undisturbed. Teleport never switches projects.
- **Attaching a project mid-conversation:** In a thread with no project yet, you can ask Teleport to bind a project before file work begins — the agent automatically continues once the workspace is ready:

> Continue this task in the website project and check the open failing tests.

- **Supported agents:** Driven `Claude Code`, `Codex`, and `Inkling`, plus native `Claude Code` and `Codex` sessions. `DeepSeek Harness` does not support Teleport yet.

## Summon

**`Summon`** (`gateway_summon`) brings another agent into play starting from a structured brief (goal, relevant context, key decisions, and next step). It does **not** copy raw local files or transfer a running OS process.

### In-place handoff (no destination)

Hand ownership of the current thread to a different agent configured on the same channel:

> Hand this to Codex for implementation. Include the plan we agreed on and ask it to show me the diff before committing.

- The receiver owns follow-up replies in the thread going forward.
- A group's main room and native sessions cannot be handed over in place.

### Parallel independent work (with destination)

Supply a destination to spin up another agent in its own visible thread while your current conversation continues uninterrupted — works from both driven threads and local native sessions:

> Start a separate thread for Codex in Trunkline to investigate the failing test in the website project. Give it our reproduction steps while we continue planning here.

- Optionally specify a registered `Project` (and starting branch when using worktree mode).
- Returns immediately with the new thread's address without blocking for completion; reply in that thread for follow-ups.
- Each call launches a fresh task — do not repeat `Summon` to check progress.

## Scheme

**`Scheme`** (`gateway_scheme`) pulls a shared `Group Chat` discussion into a private direct message with a curated brief, without leaking the full group transcript.

> Let's discuss the sensitive deployment details in my direct messages.

- Destination can be `{"kind": "dm"}` (the current channel's DM) or `{"kind": "dm", "channel": "discord"}` (your linked account on another channel).
- Moving into the current channel's DM requires a shared source; crossing to another channel's linked DM also works from a private conversation.
- Requires linked channel profiles (`oauth_link_profile` or `Trunkline → Profile`) and a platform with private DM support.

## Commission & Whisper (Inkling)

Available when working with `Inkling`:

> Ask Codex to review this RFC and compare its findings with your own.

- **`Commission`** (`gateway_commission`) delegates a self-contained background task to another available agent and brings the report back while `Inkling` remains your primary contact.
- **`Whisper`** (`gateway_whisper`) sends follow-up instructions to that commissioned agent.
- **Non-interactive constraint:** Commissioned runs cannot pause to ask a human for approvals or answers — any approval-gated action is declined. Give enough context and a task executable under existing permissions; if human involvement is needed, use [Summon](#summon) instead.

## Send, Inspect, and Dismiss

- **`Send`** (`gateway_send`) delivers a progress update, summary, or file to the current conversation (`{"kind": "here"}`) or a linked DM (`{"kind": "dm", "channel": "..."}`) without moving the conversation:

  > Send me the release summary privately on Slack, then keep working on the next item here.

  Native sessions without an active server thread must specify the target `channel` explicitly.
- **`Inspect`** (`gateway_inspect`) is read-only (runs without prompting on harnesses like `Codex`):
  - `reveal="routes"` lists reachable `(agent, model)` pairs.
  - `reveal="destinations"` browses a channel's destinations one level at a time (`metadata.inside` marks a container to drill into; `metadata.barred` explains why an address cannot host a new thread).
- **`Dismiss`** releases a finished workspace after saving its final state while preserving full thread history. Use it when a task is done rather than for ordinary pauses (see [Projects & Workspaces](/en/usage/workflows/workspaces/)).

## Using Gateway from a local native session

With [Octomate MCP](/en/usage/workflows/octomate-mcp/) connected, your local `Claude Code` or `Codex` session can `Inspect` routes, `Teleport` itself onto your server, `Summon` parallel work into any linked channel, or `Send` results to your DMs. Remember that local uncommitted files stay on your machine unless the target agent works in a registered server `Project`.
