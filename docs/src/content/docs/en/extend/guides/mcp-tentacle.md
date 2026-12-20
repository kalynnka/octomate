---
title: Build an MCP Connector
description: When to declare an MCP server in YAML versus writing a bespoke McpTentacle or dual Channel + MCP tentacle.
---

Most remote MCP servers need **no Python code at all**. Declaring a `bare`, `oauth`, or `oauth_discovery` block in `tentacles.yaml` lets `build_mcp` construct an `McpTentacle` that users can install and authorize automatically. See [Presets & YAML](/en/usage/mcp/presets/) and [MCP Proxy](/en/usage/workflows/mcp-proxy/).

Write a bespoke `McpTentacle` only when the connector requires behavior a generic declaration cannot express — for example, Slack's connector needs its tools to act as the same person chatting on the Slack channel and ships domain-specific instructions alongside the tool catalog.

## 1. Choose your base class

`McpTentacle` is a declarative descriptor exposing:

- `auth_kind` — `"bare"` or `"oauth"`.
- `token` — optional operator credential (for bare connectors).
- `label` — human-readable connector name shown in `Trunkline` and chat prompts.
- `upstream` — upstream MCP server URL.
- `instructions` — guidance surfaced to the model alongside the connector's tool catalog.
- `serving` — whether the connector is currently active as an offering.

Two concrete bases ship in `octomate/tentacles/mcp.py`:

| Base class | Credential model | Use when |
|---|---|---|
| `BareMcpTentacle` | Single operator token | Internal or shared read-only services with no per-user OAuth |
| `OAuthMcpTentacle` | Per-user OAuth grants via `OAuthManager` | External tools that must act on behalf of the authenticated user |

## 2. Implement a bespoke `OAuthMcpTentacle`

```python
class MyServiceTentacle(OAuthMcpTentacle):
    """My Service's MCP server, acting as the person who connected it."""

    label = "My Service"
    upstream = "https://mcp.myservice.example/mcp"
    instructions = "Tools act as the connected person. Resource IDs use ..."

    def __init__(self, id: str, octomate: Octomate, *, config: MyServiceConfig) -> None:
        super().__init__(id=id, octomate=octomate)
        octomate.oauth.register(
            OAuthConnector(
                id=id,
                mcp_url=self.upstream,
                flows=[AuthorizationCodeFlow(...)],
                callback_transport=DirectHttpOAuthCallbackTransport(
                    config.callback_base_uri
                ),
            )
        )

    @property
    def serving(self) -> bool:
        return self.config.mcp
```

`OAuthManager` uses the registered `OAuthConnector` to start browser authorization, handle callbacks, store encrypted per-user tokens, and refresh them transparently on upstream calls.

### Profile linking (`resolve_profile`)

Supply the optional `resolve_profile` callback on `OAuthConnector` if a successful OAuth grant can also identify the user on an associated IM channel (this is how Slack and Discord automatically link a channel profile when a user connects the service).

## 3. Dual `ChannelTentacle` + `McpTentacle`

A single tentacle can serve both a chat channel and an MCP connector by inheriting from both `ChannelTentacle` and `OAuthMcpTentacle` (see `octomate/tentacles/slack/`). Gate the MCP offering on a config flag (such as `config.mcp`) in the `serving` property so operators can enable the chat bot without exposing the MCP tools.

## 4. Register it

1. Add your config class to `McpConfigVariant` in `octomate/config/mcp.py`.
2. Add a `case` branch to `build_mcp` in `octomate/tentacles/mcp.py` (importing your module inside the case).
3. `Octomate.connect` registers every `McpTentacle` with `McpManager`, making it immediately available in `Trunkline` and through the `Octomate MCP` management tools.

See [MCP & OAuth Architecture](/en/concepts/architecture/mcp/) and [API Reference: MCP & OAuth](/en/api/mcp/oauth/).
