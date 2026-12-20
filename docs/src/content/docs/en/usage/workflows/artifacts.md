---
title: Artifacts
description: Create, search, and manage owner-scoped File, HTML, and interactive MCP App Artifacts with isolated browser sandboxing and native Codex/Claude app capture.
---

An **Artifact** is an owner-scoped, persisted deliverable that lives independently of any single thread. Whether an agent produces a standalone HTML report, uploads a structured deliverable file, or returns an interactive **`MCP App`**, Octomate stores it under your account so you can reference, search, and inspect it safely behind authentication.

## Three Artifact types

| Type | Source | Presentation |
|---|---|---|
| **`FileArtifact`** | Text or binary files uploaded via `artifact_create` (UTF-8 / Base64) | Authenticated preview and download card in `Trunkline` |
| **`HtmlArtifact`** | Standalone HTML uploaded via `artifact_create`, or `Codex` HTML visualizations (for native capture, set `attachments.upload_html_snapshots = true` in user CLI config) | Rendered inside an isolated sandbox iframe with Fold, Open (full-screen), and Reload controls |
| **`McpAppArtifact`** | Interactive UI returned by a proxied upstream MCP tool, or **native apps captured from local `Codex` / `Claude Code` runs** | Replayed inline in `Trunkline` with proxied callbacks; overview card with authenticated viewer link on IM channels |

## Viewing in `Trunkline` and IM channels

- **`Trunkline`:** Artifacts and `MCP Apps` render inline alongside tool output with **Fold**, **Open** (standalone viewer), and **Reload** controls. Saved deliverables remain accessible to their owner after the run completes.
- **IM channels (`Slack`, `Lark / Feishu`, `Discord`, `NapCat`):** The `artifacts` feeler sends an overview card with title, provider, and an authenticated viewer URL (requires `artifacts.viewer_origin`).

## Managing Artifacts via `Octomate MCP`

Driven and local agents connected to `Octomate MCP` can manage owner-scoped artifacts directly:

| Tool | Purpose |
|---|---|
| `artifact_create` | Persist explicit UTF-8 or Base64 file/HTML content (never reads host filesystem paths) and return an authenticated link |
| `artifact_list` | Paginate through artifacts owned by the caller |
| `artifact_search` | Search saved artifacts by title and metadata |
| `artifact_get` | Fetch metadata and viewer details for one artifact |
| `artifact_update` | Update title, metadata, or content of an existing artifact |
| `artifact_delete` | Delete an unreferenced artifact |

> Turn these benchmark results into a self-contained HTML report, save it as an Artifact, and share the link here.

## Viewer and sandbox isolation (`config/octomate.yaml`)

Configure viewer and sandbox origins under `artifacts:`:

```yaml
artifacts:
  path: /artifacts
  viewer_origin: https://octomate.example.com
  sandbox_origin: https://sandbox.octomate.example.com
```

- **`viewer_origin`:** browser-reachable origin hosting the viewer (no path or credentials). Required to build absolute viewer links in IM channel overview cards.
- **`sandbox_origin`:** separate HTTP(S) origin (distinct hostname or port) that executes artifact HTML and `MCP Apps`. **Must differ from `viewer_origin`** so artifact scripts can never read console session cookies or call same-origin console APIs.
- **Owner-scoped access:** every artifact download, viewer route, and proxied MCP App callback verifies the authenticated owner.

Full schema details: [API Reference → Artifacts Config](/en/api/config/artifacts/).
