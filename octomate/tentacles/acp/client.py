"""Own installed ACP harness connections and their provider sessions.

The installed adapters speak ACP over stdio. The SDK owns framing, request IDs
and concurrent callbacks; the transport owns the local or habitat process.
A caller handles agent requests and notifications directly; the nerve is not
a request/reply transport.

This is the client foundation, not a registered agent or a public API. It neither
creates managed workspaces nor persists transcripts. Authentication, session
access checks and ledger projection belong to the caller that exposes a session.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal, Self

import acp
from acp import schema
from acp.connection import Connection
from acp.utils import request_model, serialize_params
from pydantic import HttpUrl, JsonValue, SecretStr

from octomate.config.acp import AcpProvider
from octomate.habitat.base import Habitat, ProxidCredential
from octomate.tentacles.acp.transport import stdio_connection
from octomate.types.permissions import PermissionMode
from octomate.types.providers import ApiFormat

if TYPE_CHECKING:
    from anthropic import AsyncAnthropic
    from openai import AsyncOpenAI
    from pydantic_ai.providers import Provider

type AcpClientHandler = Callable[
    [str, JsonValue | None, bool], Awaitable[JsonValue | None]
]


@dataclass(frozen=True)
class NativeAcpSession[
    ResponseT: schema.NewSessionResponse
    | schema.LoadSessionResponse
    | schema.ResumeSessionResponse
]:
    """A provider-owned session, retaining its ACP response and workspace.

    The session ID is opaque and scoped to its configured harness. This binding
    does not itself register an Octomate thread or grant access to one.
    """

    provider: AcpProvider
    cwd: str  # Canonical server workspace path.
    session_id: str  # Native identity supplied by creation or an authorized reopen.
    response: ResponseT  # Includes provider modes and extensions.

    @property
    def mode_option(self) -> schema.SessionConfigOptionSelect | None:
        """Prefer the mode config selector over the legacy session modes API."""
        return next(
            (
                option
                for option in self.response.config_options or []
                if isinstance(option, schema.SessionConfigOptionSelect)
                and option.category == "mode"
            ),
            None,
        )

    @property
    def permission_modes(self) -> tuple[PermissionMode, ...]:
        """Keep provider mode ids, labels, and scope descriptions intact."""
        if (option := self.mode_option) is not None:
            return tuple(
                PermissionMode(
                    value=value.value, name=value.name, description=value.description
                )
                for entry in option.options
                for value in (
                    entry.options
                    if isinstance(entry, schema.SessionConfigSelectGroup)
                    else [entry]
                )
            )
        return (
            tuple(
                PermissionMode(
                    value=mode.id, name=mode.name, description=mode.description
                )
                for mode in self.response.modes.available_modes
            )
            if self.response.modes is not None
            else ()
        )

    @property
    def permission_mode(self) -> str | None:
        if (option := self.mode_option) is not None:
            return option.current_value
        return self.response.modes.current_mode_id if self.response.modes else None

    async def select_mode(self, connection: Connection, mode: str | None) -> None:
        """Apply an explicit provider mode before prompting, including on reload."""
        if mode is None:
            return
        if mode not in {option.value for option in self.permission_modes}:
            raise ValueError(f"The ACP session does not offer mode {mode!r}")
        if mode == self.permission_mode:
            return
        if (option := self.mode_option) is not None:
            response = await request_model(
                connection,
                acp.AGENT_METHODS["session_set_config_option"],
                schema.SetSessionConfigOptionSelectRequest(
                    session_id=self.session_id, config_id=option.id, value=mode
                ),
                schema.SetSessionConfigOptionResponse,
            )
            self.response.config_options = response.config_options
            return
        await request_model(
            connection,
            acp.AGENT_METHODS["session_set_mode"],
            schema.SetSessionModeRequest(session_id=self.session_id, mode_id=mode),
            schema.SetSessionModeResponse,
        )
        assert self.response.modes is not None
        self.response.modes.current_mode_id = mode

    @property
    def model_option(self) -> schema.SessionConfigOptionSelect | None:
        """The first advertised model selector, including uncategorized `model`."""
        return next(
            (
                option
                for option in self.response.config_options or []
                if isinstance(option, schema.SessionConfigOptionSelect)
                and (option.category == "model" or option.id == "model")
            ),
            None,
        )

    @property
    def models(self) -> list[schema.SessionConfigSelectOption]:
        """Flatten the protocol's grouped or ungrouped model choices."""
        option = self.model_option
        return (
            [
                value
                for entry in option.options
                for value in (
                    entry.options
                    if isinstance(entry, schema.SessionConfigSelectGroup)
                    else [entry]
                )
            ]
            if option is not None
            else []
        )

    @property
    def effort_option(self) -> schema.SessionConfigOptionSelect | None:
        """The first advertised reasoning selector, using its semantic category."""
        return next(
            (
                option
                for option in self.response.config_options or []
                if isinstance(option, schema.SessionConfigOptionSelect)
                and option.category == "thought_level"
            ),
            None,
        )

    @property
    def efforts(self) -> tuple[str, ...]:
        """The current model's reasoning levels, in the provider's order."""
        option = self.effort_option
        return (
            tuple(
                value.value
                for entry in option.options
                for value in (
                    entry.options
                    if isinstance(entry, schema.SessionConfigSelectGroup)
                    else [entry]
                )
            )
            if option is not None
            else ()
        )

    @property
    def recommended_effort(self) -> str | None:
        """A session's current effort can carry over from the previous model."""
        option = self.effort_option
        if option is None:
            return None
        match option.field_meta:
            case {
                "jetbrains": {"air": {"version": 1, "recommendedValue": str(value)}}
            } if value in self.efforts:
                return value
        return None

    async def select_model(
        self, connection: Connection, model: str | None
    ) -> str | None:
        """Validate against this session's choices before changing its model."""
        option = self.model_option
        if option is None:
            if model not in (None, "default"):
                raise ValueError("The ACP provider has no model selector")
            return None
        if model is None:
            return option.current_value
        if model not in {value.value for value in self.models}:
            raise ValueError(f"The ACP session does not offer model {model!r}")
        if model != option.current_value:
            response = await request_model(
                connection,
                acp.AGENT_METHODS["session_set_config_option"],
                schema.SetSessionConfigOptionSelectRequest(
                    session_id=self.session_id, config_id=option.id, value=model
                ),
                schema.SetSessionConfigOptionResponse,
            )
            self.response.config_options = response.config_options
        return model

    async def select_effort(self, connection: Connection, effort: str | None) -> None:
        """Apply an explicit effort after model selection has refreshed its choices.

        Omitting effort preserves the provider session's current setting.
        """
        if effort is None:
            return
        option = self.effort_option
        if option is None or effort not in self.efforts:
            raise ValueError(f"The ACP session does not offer effort {effort!r}")
        if effort != option.current_value:
            response = await request_model(
                connection,
                acp.AGENT_METHODS["session_set_config_option"],
                schema.SetSessionConfigOptionSelectRequest(
                    session_id=self.session_id, config_id=option.id, value=effort
                ),
                schema.SetSessionConfigOptionResponse,
            )
            self.response.config_options = response.config_options


@dataclass(frozen=True)
class AcpProviderRoute:
    api_format: ApiFormat
    slot: str
    protocol: str
    id_field: Literal["id", "providerId"]


@dataclass(frozen=True)
class NativeAcpClient:
    """One initialized adapter connection, which may own several native sessions.

    Use the SDK connection for ACP requests and notifications. Keeping the typed
    request models at that boundary preserves `_meta` without flattening its keys
    into method arguments. The peer's initialization response remains available
    for capability negotiation before a caller exposes any optional operations.
    """

    provider: AcpProvider
    connection: Connection  # Live only inside the connect context.
    initialization: schema.InitializeResponse
    habitat: Habitat | None = None  # Owns provider execution and path interpretation.

    @classmethod
    @asynccontextmanager
    async def connect(
        cls,
        provider: AcpProvider,
        handler: AcpClientHandler,
        initialize: schema.InitializeRequest,
        *,
        env: dict[str, str] | None = None,
        habitat: Habitat | None = None,
        cwd: str | None = None,
        override: tuple[
            AcpProviderRoute, Provider[AsyncOpenAI] | Provider[AsyncAnthropic]
        ]
        | None = None,
    ) -> AsyncGenerator[Self]:
        """Start an installed adapter and negotiate ACP v1 before yielding.

        `handler` receives the method, JSON parameters and notification flag for
        agent-to-client traffic, including permissions. `initialize` declares
        only capabilities that handler implements. Local processes augment the
        SDK's minimal inherited environment; habitat processes receive explicit
        environment overrides. Local stderr is inherited; habitat failures retain
        their stderr through the habitat. Stdout is exclusively protocol traffic.

        Exiting closes this connection and its process, including on failed
        initialization or cancellation. It does not delete provider sessions.
        """
        if initialize.protocol_version != acp.PROTOCOL_VERSION:
            raise ValueError("The native ACP client requires protocol version 1")
        credential = None
        if override is not None and habitat is not None:
            route, selected = override
            key = selected.client.api_key
            if not key:
                raise ValueError("ACP provider requires an API key")
            base_url = selected.base_url.rstrip("/")
            match route.api_format:
                case "anthropic-messages":
                    paths = ("/v1/messages", "/v1/messages/count_tokens")
                case "openai-responses":
                    paths = ("/responses", "/responses/compact")
                case "openai-chat":
                    paths = ("/chat/completions",)
                case _:
                    raise ValueError(f"Unsupported ACP API format {route.api_format!r}")
            credential = ProxidCredential(
                endpoints=tuple(HttpUrl(base_url + path) for path in paths),
                key=SecretStr(key),
            )
        async with stdio_connection(
            handler,
            provider.command,
            *provider.args,
            env={
                **{
                    name: value.get_secret_value()
                    for name, value in provider.env.items()
                },
                **(env or {}),
            },
            habitat=habitat,
            credential=credential,
            cwd=cwd,
        ) as connection:
            response = await request_model(
                connection,
                acp.AGENT_METHODS["initialize"],
                initialize,
                schema.InitializeResponse,
            )
            if response.protocol_version != initialize.protocol_version:
                raise ValueError(
                    f"ACP agent selected unsupported protocol {response.protocol_version}"
                )
            if provider.auth_method is not None:
                if provider.auth_method not in {
                    method.id for method in response.auth_methods or []
                }:
                    raise ValueError(
                        "The ACP provider does not offer this authentication method"
                    )
                await request_model(
                    connection,
                    acp.AGENT_METHODS["authenticate"],
                    schema.AuthenticateRequest(method_id=provider.auth_method),
                    schema.AuthenticateResponse,
                )
            client = cls(provider, connection, response, habitat)
            if override is not None:
                await client.set_provider(*override, credential=credential)
            yield client

    async def provider_routes(self) -> dict[ApiFormat, AcpProviderRoute | None]:
        """Discover configurable routes without retaining the adapter's credentials."""
        capabilities = self.initialization.agent_capabilities
        if capabilities is None or capabilities.providers is None:
            return {}
        protocols: dict[str, ApiFormat] = {
            "openai-responses": "openai-responses",
            "openai-chat": "openai-chat",
            "anthropic-messages": "anthropic-messages",
            "anthropic": "anthropic-messages",
        }
        # ACP's "openai" alone does not distinguish Responses from Chat Completions.
        identity = self.initialization.agent_info
        if identity and identity.name == "@agentclientprotocol/codex-acp":
            protocols["openai"] = "openai-responses"
        result = await self.connection.send_request(
            acp.AGENT_METHODS["providers_list"], {}
        )
        routes: dict[ApiFormat, AcpProviderRoute | None] = {}
        for slot in result["providers"]:
            # The unstable SDK schema uses id, some adapters use providerId.
            field: Literal["id", "providerId"] = (
                "providerId" if "providerId" in slot else "id"
            )
            info = schema.ProviderInfo.model_validate({**slot, "id": slot[field]})
            for protocol in info.supported:
                if api_format := protocols.get(protocol):
                    routes[api_format] = (
                        None
                        if api_format in routes
                        else AcpProviderRoute(api_format, info.id, protocol, field)
                    )
        return routes

    async def set_provider(
        self,
        route: AcpProviderRoute,
        provider: Provider[AsyncOpenAI] | Provider[AsyncAnthropic],
        *,
        credential: ProxidCredential | None,
    ) -> None:
        if self.habitat is not None and credential is None:
            raise ValueError("Hosted ACP requires a proxied API key")
        key = credential.placeholder if credential else provider.client.api_key
        if not key:
            raise ValueError("ACP provider requires an API key")
        api_format = route.api_format
        if (await self.provider_routes()).get(api_format) != route:
            raise ValueError(
                f"ACP adapter no longer offers the same unique {api_format} route"
            )
        match api_format:
            case "anthropic-messages":
                headers = {"x-api-key": key}
            case "openai-responses" | "openai-chat":
                headers = {"Authorization": f"Bearer {key}"}
            case _:
                raise ValueError(f"Unsupported ACP API format {api_format!r}")
        params = serialize_params(
            schema.SetProviderRequest(
                id=route.slot,
                apiType=route.protocol,
                baseUrl=provider.base_url.rstrip("/"),
                headers=headers,
            )
        )
        if route.id_field == "providerId":
            params["providerId"] = params.pop("id")
        result = await self.connection.send_request(
            acp.AGENT_METHODS["providers_set"], params
        )
        schema.SetProviderResponse.model_validate(result)

    def additional_directories(
        self, directories: list[str] | None, *, required: bool = True
    ) -> list[str] | None:
        """Omit optional storage roots when unsupported, never selected projects."""
        capabilities = self.initialization.agent_capabilities
        if directories and (
            capabilities is None
            or capabilities.session_capabilities is None
            or capabilities.session_capabilities.additional_directories is None
        ):
            if required:
                raise ValueError(
                    "The ACP provider does not support additional workspace directories"
                )
            return None
        return directories

    async def new_session(
        self, request: schema.NewSessionRequest
    ) -> NativeAcpSession[schema.NewSessionResponse]:
        """Create a native session using the supplied workspace and MCP settings.

        The agent tentacle supplies the managed server workspace.
        HTTP MCP settings and extensions cross the SDK boundary intact, without
        mutating the caller's request. MCP process commands are refused.
        """
        if any(
            not isinstance(server, schema.HttpMcpServer)
            for server in request.mcp_servers
        ):
            raise ValueError("Only HTTP MCP servers are supported")
        self.additional_directories(request.additional_directories)
        if self.habitat is not None:
            if any(
                not PurePosixPath(path).is_absolute()
                for path in [request.cwd, *(request.additional_directories or [])]
            ):
                raise ValueError("ACP workspace paths must be absolute")
        else:
            cwd, additional_directories = await self.provider.resolve_workspace(
                request.cwd,
                request.additional_directories,
            )
            request = request.model_copy(
                update={"cwd": cwd, "additional_directories": additional_directories}
            )
        if request.additional_directories == []:
            request = request.model_copy(update={"additional_directories": None})
        response = await request_model(
            self.connection,
            acp.AGENT_METHODS["session_new"],
            request,
            schema.NewSessionResponse,
        )
        return NativeAcpSession(
            self.provider, request.cwd, response.session_id, response
        )
