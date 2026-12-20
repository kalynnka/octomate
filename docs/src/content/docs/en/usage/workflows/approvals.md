---
title: Approvals & Questions
description: Approve or deny tool calls, submit batched questions from any channel or Trunkline, and understand expiry and server-restart behavior.
---

When a driven agent reaches a permission-gated tool call or needs your input to make a decision, Octomate creates a typed **action batch** and renders interactive cards in the active channel — and simultaneously inside `Trunkline`.

A pending approval or question does not necessarily freeze the entire agent loop, and multiple requests can arrive in a single batch that the task waits on before continuing.

## Approving or denying a tool call

1. Inspect the tool name, target files, shell command, or MCP arguments shown on the card.
2. Select **Approve** to run that single call, or **Deny** to refuse it.
3. When offered, select **Allow for session** only if you want later calls to that same tool within the current conversation to proceed without asking again.

Denying a request feeds the refusal back to the agent so it can change course — you can immediately follow up with an alternative, such as asking it to draft a plan or show a diff first.

## Answering a question card

Select one or more suggested options, or type a custom response. When a batch contains multiple questions, complete every question before submitting — typing into an unfinished card does not deliver your answer until you click **Submit**.

> Use the shorter version, keep the migration examples, and leave the introduction as it is.

Concrete answers save an extra round-trip of clarification.

## Finding and resolving cards across channels

- Look in the thread where the task is running, or open that same thread in `Trunkline` to resolve pending cards even if the work started in `Slack`, `Lark / Feishu`, `Discord`, or `NapCat`.
- On `NapCat` (which has no native interactive buttons), `Trunkline` is where interactive approval and question decisions are submitted.
- A batch can only be resolved **once**. If you already answered on one surface, wait for the conversation to advance rather than clicking again.

## Expiry and server restarts

- **Timeout:** Unanswered requests expire after the agent's `approval_timeout` (default: **1 hour**). The gated call is denied and the agent receives the timeout; return to the thread to tell it whether to retry or take another path.
- **Live harnesses (`Claude Code`, `Codex`, `DeepSeek Harness`, `ACP`):** A live wait is held in memory by the running process. If the server restarts or the process exits, the pending live batch expires cleanly — clicking an old card later fails with a clear message instead of silently starting a duplicate run. Send a follow-up message in the thread to continue (check side effects first if an action may already have completed).
- **Suspended graph runs (`Inkling`):** `Inkling` persists its deferred batches through the `Reflex` graph and **can resume cleanly across server restarts** once you submit your answers.

To adjust how often an agent pauses to ask, see [Permission Modes](/en/usage/workflows/permissions/).
