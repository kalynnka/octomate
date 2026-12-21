"""Channel tentacle configuration: one variant per platform, the streaming and
chat-recap settings they share, and the OAuth clients a channel authorizes users
with."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    Field,
    SecretStr,
    model_validator,
)

from octomate.config.agents import AgentRouteModelName, ConfigPath


class AgentModelConfig(BaseModel):
    """An agent id paired with a model selection."""

    agent: str
    model: AgentRouteModelName | None = Field(
        description="Selected model, or null to use the harness's native default."
    )


class ChannelStreamConfig(BaseModel):
    """How a channel paces streamed text: whether it streams, the flush cadence,
    the size bounds, and when a block folds."""

    enabled: bool = False
    flush_interval: float = 0.5
    min_chars: int = 20
    max_chars: int = 1000
    fold_threshold: int = 1500


class SlackStreamConfig(ChannelStreamConfig):
    """Streaming defaults for Slack."""

    # Slack streams via `chat.appendStream`, one API call per flush. `flush_interval`
    # alone paces the edits (~2/s) — keep `min_chars` low so short answers stream on
    # that cadence instead of being held until they reach 120 chars.
    enabled: bool = True
    flush_interval: float = 0.2
    min_chars: int = 20


class LarkStreamConfig(ChannelStreamConfig):
    """Streaming defaults for Lark."""

    enabled: bool = True
    flush_interval: float = 0.2
    min_chars: int = 20


class DiscordStreamConfig(ChannelStreamConfig):
    """Streaming defaults for Discord."""

    # discord.py follows Discord's dynamic route buckets; this only coalesces edits.
    flush_interval: float = 0.2


class NapcatStreamConfig(ChannelStreamConfig):
    """Streaming defaults for NapCat: off."""

    enabled: bool = False


class ChatRecapConfig(BaseModel):
    """The group-main context window supplied when an agent task starts.

    DMs and platform subthreads retain their conversation history and include
    all pending messages as input; these limits do not apply to them.
    """

    messages: int = Field(
        default=16,
        ge=0,
        description=(
            "How many of the chat's recent messages go in front of the prompt. "
            "0 shows none, which leaves a kick with only what woke it."
        ),
    )
    characters: int = Field(
        default=1000,
        ge=0,
        description=(
            "Where each of those messages is cut. They are context, not the thing "
            "being answered, and one pasted log would otherwise be the whole slice. "
            "0 leaves them whole."
        ),
    )


class ChannelConfig(BaseModel):
    """What every channel tentacle's block declares: its type, the agents bound to
    it, and how it streams and recaps."""

    type: str
    enabled: bool = True
    stream: ChannelStreamConfig = Field(default_factory=ChannelStreamConfig)
    recap: ChatRecapConfig = Field(default_factory=ChatRecapConfig)
    agents: list[str] = Field(
        min_length=1,
        description=(
            "Bound agent ids, in entry order. The first agent handles new "
            "conversations using its native default; every bound agent exposes "
            "its full model catalog."
        ),
    )
    mcp: bool = Field(
        default=False,
        description=(
            "Whether this channel offers its own MCP tools to the agents driven on "
            "it. The server is one per channel type, so the flag decides what a "
            "call may do here, never which tools an agent sees."
        ),
    )

    mention_only: bool = True
    attachment_policy: Literal["never", "addressed", "all"] = Field(
        default="addressed",
        description=(
            "When to download incoming IM attachments. 'addressed' follows the "
            "channel's mention and reply rules, 'all' includes ignored messages, "
            "and 'never' skips every download. Only linked senders qualify. "
            "In owned DMs and threads, only the owner qualifies. All modes "
            "respect the per-message attachment limit."
        ),
    )


# Every user-token scope Slack's MCP server advertises in its authorization-server
# metadata. A literal catches misspelled scopes before the consent screen.
type SlackUserScope = Literal[
    "canvases:read",
    "canvases:write",
    "channels:history",
    "channels:read",
    "channels:write",
    "chat:write",
    "emoji:read",
    "files:read",
    "files:write",
    "groups:history",
    "groups:read",
    "groups:write",
    "im:history",
    "im:read",
    "im:write",
    "lists:read",
    "lists:write",
    "mpim:history",
    "mpim:read",
    "mpim:write",
    "reactions:read",
    "reactions:write",
    "search:read.files",
    "search:read.im",
    "search:read.mpim",
    "search:read.private",
    "search:read.public",
    "search:read.users",
    "users:read",
    "users:read.email",
]

# What the tools Octomate forwards need, from Slack's own table: the searches,
# reading channels, threads and profiles, drafting, and canvases. No `chat:write`:
# the tools that post as the person are not forwarded.
SLACK_MCP_SCOPES: list[SlackUserScope] = [
    "search:read.public",
    "search:read.private",
    "search:read.mpim",
    "search:read.im",
    "search:read.files",
    "search:read.users",
    "channels:history",
    "groups:history",
    "mpim:history",
    "im:history",
    "channels:read",
    "groups:read",
    "im:read",
    "mpim:read",
    "users:read",
    "users:read.email",
    "canvases:read",
    "canvases:write",
]


class SlackOAuthClientConfig(BaseModel):
    """The Slack app as the OAuth client its MCP server takes user tokens from.

    Slack's MCP server acts as a person, never as the bot, so a channel that offers
    it has each user authorize once; the app's client id and secret are what make
    that authorization a confidential one. The app is the one `app_id` names, with
    the "Slack Model Context Protocol (MCP) Server" feature switched on under
    Agents in its settings.
    """

    client_id: str = Field(
        description="The app's client id, from Basic Information → App Credentials."
    )
    client_secret: SecretStr = Field(
        description="The app's client secret, from the same page. Prefer the "
        "environment over YAML."
    )
    callback_base_uri: AnyHttpUrl = Field(
        default=AnyHttpUrl("http://localhost:8000"),
        description="Where the authorizing BROWSER reaches this deployment — not "
        "where the internet does, since Slack only redirects the user agent and "
        "never connects here. `<this>/oauth/<channel key>/callback` is the redirect "
        "URL the app must register under OAuth & Permissions, character for "
        "character.",
    )
    scopes: list[SlackUserScope] = Field(
        default_factory=lambda: list(SLACK_MCP_SCOPES),
        description="The user-token scopes each person is asked for when they "
        "connect; the app lists the same under User Token Scopes. Fixed at "
        "authorization: widening this later means every connected user reconnects.",
    )


class SlackChannelConfig(ChannelConfig):
    """A Slack app, selected by `type: slack`."""

    type: Literal["slack"] = "slack"  # ty: ignore[incompatible-mutable-override]
    app_id: str
    bot_token: SecretStr
    app_token: SecretStr
    stream: SlackStreamConfig = Field(default_factory=SlackStreamConfig)  # ty: ignore[incompatible-mutable-override]
    oauth: SlackOAuthClientConfig | None = Field(
        default=None,
        description="The app as an OAuth client, which its own MCP tools need: "
        "they act as the person who authorized them, so every user connects once. "
        "Required when `mcp` is on.",
    )

    @model_validator(mode="after")
    def validate_mcp_has_a_client(self) -> Self:
        if self.mcp and self.oauth is None:
            raise ValueError(
                "a Slack channel with `mcp: true` needs an `oauth` block: its MCP "
                "tools act as the person who authorized them, and the app's client "
                "id and secret are what that authorization takes"
            )
        return self


class LarkOAuthClientConfig(BaseModel):
    """User authorization through the channel's existing Feishu app credentials."""

    callback_base_uri: AnyHttpUrl = Field(
        default=AnyHttpUrl("http://localhost:8000"),
        description="Browser-reachable origin. Register <origin>/oauth/<channel key>/callback "
        "under the app's Security Settings → Redirect URLs.",
    )
    scopes: list[str] = Field(
        default_factory=lambda: [
            "offline_access",
            "contact:contact.base:readonly",
            "contact:user.base:readonly",
        ],
        description="User permissions requested during authorization. Enable these in the "
        "app's User Identity Permissions; reconnect after widening them. The defaults "
        "allow get-user and token refresh.",
    )


class LarkChannelConfig(ChannelConfig):
    """A Lark app, selected by `type: lark`."""

    type: Literal["lark"] = "lark"  # ty: ignore[incompatible-mutable-override]
    app_id: str
    app_secret: SecretStr
    stream: LarkStreamConfig = Field(default_factory=LarkStreamConfig)  # ty: ignore[incompatible-mutable-override]
    oauth: LarkOAuthClientConfig | None = Field(
        default=None,
        description="User OAuth settings, using this channel's app_id and app_secret. "
        "Required when mcp is enabled; also allows profile linking from Trunkline.",
    )
    mcp_tools: list[str] = Field(
        default_factory=lambda: ["get-user"],
        min_length=1,
        description="Feishu remote MCP tool names sent in X-Lark-MCP-Allowed-Tools. "
        "Their required user permissions must also be listed in oauth.scopes.",
    )

    @model_validator(mode="after")
    def validate_mcp_has_a_client(self) -> Self:
        if self.mcp and self.oauth is None:
            raise ValueError("a Lark channel with `mcp: true` needs an `oauth` block")
        return self


class DiscordOAuthClientConfig(BaseModel):
    """The Discord application's OAuth2 client, used to link profiles by identity."""

    client_id: str = Field(
        min_length=1, description="The Discord application's OAuth2 client id."
    )
    client_secret: SecretStr = Field(
        min_length=1,
        description="The application's OAuth2 client secret, not its bot token.",
    )


class DiscordChannelConfig(ChannelConfig):
    """A Discord bot, selected by `type: discord`."""

    type: Literal["discord"] = "discord"  # ty: ignore[incompatible-mutable-override]
    bot_token: SecretStr
    stream: DiscordStreamConfig = Field(default_factory=DiscordStreamConfig)  # ty: ignore[incompatible-mutable-override]
    oauth: DiscordOAuthClientConfig | None = Field(
        default=None,
        description="Optional user authorization for profile linking; requests identify only.",
    )


class VercelStreamConfig(ChannelStreamConfig):
    # The dev UI renders tokens as they arrive; stream every event straight
    # through (the timeline feeler forwards raw events, so batching is moot).
    enabled: bool = True
    flush_interval: float = 0.0


class VercelChannelConfig(ChannelConfig):
    type: Literal["vercel"] = "vercel"  # ty: ignore[incompatible-mutable-override]
    mention_only: Literal[False] = False  # ty: ignore[incompatible-mutable-override]  # The dev UI is always mention-free.
    stream: ChannelStreamConfig = Field(default_factory=VercelStreamConfig)


class TrunklineStreamConfig(ChannelStreamConfig):
    """Streaming defaults for the console: every event straight through."""

    # The console renders tokens as it receives them; stream every event
    # straight through (the timeline feeler forwards raw events, so batching
    # is moot). The stream is the console's only delivery, so it cannot be off.
    enabled: Literal[True] = True  # ty: ignore[incompatible-mutable-override]
    flush_interval: float = 0.0


class TrunklineChannelConfig(ChannelConfig):
    """The console has no group surface, so the base `mention_only` never
    applies to it (there is nothing to be mentioned in). Configured agents set
    entry order; every registered agent's models are available in the console."""

    type: Literal["trunkline"] = "trunkline"  # ty: ignore[incompatible-mutable-override]
    static_dir: ConfigPath | None = Field(
        default=None,
        description=(
            "Directory containing the compiled UI, served at /. Unset disables "
            "static serving without disabling the console API. Expands ~; relative "
            "paths use the server's working directory. The directory must exist."
        ),
    )
    # Validate YAML overrides with the console defaults, including mandatory streaming.
    stream: TrunklineStreamConfig = Field(default_factory=TrunklineStreamConfig)  # ty: ignore[incompatible-mutable-override]


class NapcatChannelConfig(ChannelConfig):
    """A NapCat connection over WebSocket and HTTP, selected by `type: napcat`."""

    type: Literal["napcat"] = "napcat"  # ty: ignore[incompatible-mutable-override]
    stream: NapcatStreamConfig = Field(default_factory=NapcatStreamConfig)  # ty: ignore[incompatible-mutable-override]
    ws_url: str
    http_url: str
    access_token: SecretStr | None = None
    backoff_base: float = 1.0
    backoff_max: float = 60.0
    backoff_factor: float = 2.0


# One variant per platform, selected by `type`. Keyed by instance id rather than by
# platform, so a deployment can run two Lark apps — or two consoles — by naming them
# apart; the key is the channel tentacle id everywhere downstream, which is what
# `UserProfile.channel_tentacle_id` and `Thread.channel_tentacle_id` already mean by it.
type ChannelConfigVariant = Annotated[
    SlackChannelConfig
    | LarkChannelConfig
    | DiscordChannelConfig
    | NapcatChannelConfig
    | TrunklineChannelConfig,
    Field(discriminator="type"),
]
