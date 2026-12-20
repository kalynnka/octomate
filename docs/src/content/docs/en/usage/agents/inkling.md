---
title: Inkling
description: Octomate's built-in Pydantic AI agent with durable approvals, commission/whisper orchestration, todos, and oversized tool output spilling.
---

`Inkling` is Octomate's built-in, in-process [Pydantic AI](https://ai.pydantic.dev/) agent. It requires no external agent CLI, supports any provider Pydantic AI supports, and acts as an all-round coordinator across channels and other agents.

## Configuration

Add at least one model under `tentacles.inkling.models` (the first entry is the default route):

```yaml
tentacles:
  inkling:
    type: inkling
    habitat: native                 # or srt / sbx
    models:
      - name: anthropic:claude-sonnet-5
      - name: anthropic:claude-opus-5
        settings:
          thinking: high
    permission_mode: default        # default | dontAsk | bypassPermissions
    request_limit: 256
    naming_model:                   # optional; defaults to the turn's model
      name: anthropic:claude-haiku-4-5
```

Configure provider keys in `config/providers.yaml` (or omit to fall back to native env vars like `ANTHROPIC_API_KEY`):

```yaml
providers:
  anthropic:
    api_key: sk-ant-...
  openai:
    base_url: https://api.openai.com/v1
  vertex:
    project: my-gcp-project
    location: global
  bedrock:
    region_name: us-east-1
```

Supported provider prefixes: `openai`, `openai-chat`, `deepseek`, `google`, `google-cloud`, `anthropic`, and `bedrock`. Prompt caching is enabled by default for Anthropic, Bedrock, and OpenAI. Full schemas: [API Reference → Providers & Models](/en/api/config/providers/).

## Built-in capabilities

- **Rich chat replies:** streams text, supports quoting messages, mentions, and media rendered per channel capabilities.
- **`ask_questions`:** structured batched questions surfaced as interactive cards.
- **History & MCP Proxy:** searches cross-channel history and calls the user's authorized [MCP Proxy](/en/usage/workflows/mcp-proxy/) tools.
- **Gateway orchestration:** includes `commission` (delegate background work to another agent and receive its report) and `whisper` (follow up with that commissioned agent) alongside `summon`, `teleport`, `scheme`, and `send`. See [Gateway](/en/usage/workflows/gateway/).
- **Conversation todos:** linked accounts gain per-conversation todo tracking (`octomate.tentacles.inkling.capabilities.todos`).
- **Project workspace tools:** when bound to a [Project](/en/usage/workflows/workspaces/), Inkling receives approval-gated file, shell, and repository tools rooted in the workspace (with provider API keys stripped from shell environments). Without a project, Inkling has no filesystem access.
- **Automatic session naming:** updates conversation and thread titles asynchronously in parallel with replies (optionally using `naming_model`).

## Durable deferrals and postures

Unlike subprocess harnesses whose approval waits live in memory, Inkling persists deferrals directly through the `Reflex` graph — **pending Inkling approvals and questions survive server restarts**:

- `default` — asks a human for every approval and question.
- `dontAsk` — answers questions itself, denies approvals, and documents assumptions in its reply.
- `bypassPermissions` — auto-grants approvals while deciding questions itself.

`Teleport` carries `requires_approval` like any gated tool (`default` asks, `bypassPermissions` grants, `dontAsk` denies).

## Oversized tool output spilling

Large tool outputs are spilled or summarized before entering the model context so conversations stay compact:

```yaml
tentacles:
  inkling:
    tool_output:
      enabled: true
      over_tokens: false
      retention_hours: 6
      bands:
        - over: 10000
          action: {kind: spill, preview_chars: 1000}
        - over: 100000
          action: {kind: summarize}
```

By default, outputs over 10,000 characters spill to storage with a 1,000-character preview and a handle the model can read back on demand; outputs over 100,000 characters are summarized by the active model.
