"""ACP runtime session capabilities, client connections, and prompt RPCs."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, ClassVar

import acp
from acp import schema
from acp.helpers import ContentBlock
from acp.utils import notify_model, request_model
from pydantic import JsonValue
from pydantic_ai.messages import BinaryContent, TextContent, UserContent

from octomate.config.acp import AcpAgentConfig
from octomate.habitat import NativeHabitat
from octomate.habitat.base import Habitat
from octomate.tentacles.acp.client import (
    AcpClientHandler,
    AcpProviderRoute,
    NativeAcpClient,
    NativeAcpSession,
)
from octomate.tentacles.agent import AgentInk
from octomate.types.model import ModelCatalog, ModelMeta
from octomate.types.permissions import PermissionMode
from octomate.types.providers import ApiFormat

if TYPE_CHECKING:
    from anthropic import AsyncAnthropic
    from openai import AsyncOpenAI
    from pydantic_ai.providers import Provider


@dataclass(frozen=True)
class AcpDiscovery:
    """Catalog and capabilities advertised by an ACP provider during startup."""

    identity: str | None
    provider_routes: dict[ApiFormat, AcpProviderRoute | None]
    permission_modes: tuple[PermissionMode, ...]
    permission_mode: str | None
    catalog: ModelCatalog


class AcpInk(AgentInk):
    """Adapt content and protocol handshakes to the connected ACP harness."""

    supports_session_fork: ClassVar[bool] = False

    async def discover(
        self,
        config: AcpAgentConfig,
        *,
        fallback_description: str,
    ) -> AcpDiscovery:
        """Probe a provider's identity, models, efforts, modes, and provider routes."""

        async def handle(
            method: str, params: JsonValue | None, notification: bool
        ) -> JsonValue | None:
            if notification:
                return None
            raise acp.RequestError.method_not_found(method)

        # Request per-model recommendations only during discovery.
        discovery = schema.ClientCapabilities(
            field_meta={
                "jetbrains": {
                    "air": {"version": 1, "capabilities": ["recommendedValue"]}
                }
            }
        )
        profile = config.profile_path
        env = {config.host_profile_env: str(profile)} if profile else None
        with TemporaryDirectory(prefix="octomate-acp-") as cwd:
            async with NativeAcpClient.connect(
                config.provider,
                handle,
                schema.InitializeRequest(
                    protocol_version=acp.PROTOCOL_VERSION,
                    client_capabilities=discovery,
                ),
                env=env,
            ) as client:
                identity = (
                    client.initialization.agent_info.name
                    if client.initialization.agent_info
                    else None
                )
                provider_routes = await client.provider_routes()
                session = await client.new_session(
                    schema.NewSessionRequest(cwd=cwd, mcp_servers=[])
                )
                if session.model_option is None:
                    descriptions = {"default": fallback_description}
                    default = None
                else:
                    descriptions = {
                        option.value: option.description or option.name
                        for option in session.models
                    }
                    default = session.model_option.current_value
                models = {}
                for name, description in descriptions.items():
                    await session.select_model(client.connection, name)
                    models[name] = ModelMeta(
                        description,
                        efforts=session.efforts,
                        default_effort=session.recommended_effort,
                    )
                capabilities = client.initialization.agent_capabilities
                if (
                    capabilities is not None
                    and capabilities.session_capabilities is not None
                    and capabilities.session_capabilities.close is not None
                ):
                    # Stop background session updates before closing the transport.
                    await request_model(
                        client.connection,
                        acp.AGENT_METHODS["session_close"],
                        schema.CloseSessionRequest(session_id=session.session_id),
                        schema.CloseSessionResponse,
                    )
                return AcpDiscovery(
                    identity=identity,
                    provider_routes=provider_routes,
                    permission_modes=session.permission_modes,
                    permission_mode=session.permission_mode,
                    catalog=ModelCatalog(models, default_model=default),
                )

    @asynccontextmanager
    async def connect(
        self,
        config: AcpAgentConfig,
        handler: AcpClientHandler,
        *,
        agent_id: str,
        habitat: Habitat,
        has_workspace: bool,
        has_elicitation: bool,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        override: tuple[
            AcpProviderRoute, Provider[AsyncOpenAI] | Provider[AsyncAnthropic]
        ]
        | None = None,
    ) -> AsyncGenerator[NativeAcpClient]:
        """Connect to an ACP harness advertising only the negotiated client features."""
        env = dict(env) if env is not None else habitat.environment
        if isinstance(habitat, NativeHabitat) and (
            profile := habitat.host_profiles.get(agent_id)
        ):
            env[config.host_profile_env] = str(profile)
        if habitat.mode == "workspace":
            # The ACP adapter runs on the host. Only delegated tools use the sandbox PATH.
            env.pop("PATH", None)
        initialize = schema.InitializeRequest(
            protocol_version=acp.PROTOCOL_VERSION,
            client_capabilities=schema.ClientCapabilities(
                plan=schema.PlanCapabilities(),
                fs=schema.FileSystemCapabilities(
                    read_text_file=True, write_text_file=True
                )
                if has_workspace
                else None,
                terminal=has_workspace,
                elicitation=schema.ElicitationCapabilities(
                    form=schema.ElicitationFormCapabilities()
                )
                if has_elicitation
                else None,
            ),
        )
        async with NativeAcpClient.connect(
            config.provider,
            handler,
            initialize,
            habitat=habitat if habitat.mode == "hosted" else None,
            cwd=cwd,
            env=env,
            override=override,
        ) as client:
            yield client

    async def open_session(
        self,
        client: NativeAcpClient,
        *,
        cwd: str,
        additional_directories: list[str] | None,
        mcp_servers: list[schema.HttpMcpServer],
        session_id: str | None = None,
    ) -> (
        NativeAcpSession[schema.NewSessionResponse]
        | NativeAcpSession[schema.LoadSessionResponse]
        | NativeAcpSession[schema.ResumeSessionResponse]
    ):
        """Create a new ACP session or reopen an existing one via load or resume."""
        if session_id is None:
            return await client.new_session(
                schema.NewSessionRequest(
                    cwd=cwd,
                    additional_directories=additional_directories,
                    mcp_servers=[*mcp_servers],
                )
            )
        capabilities = client.initialization.agent_capabilities
        if capabilities is not None and capabilities.load_session:
            loaded = await request_model(
                client.connection,
                acp.AGENT_METHODS["session_load"],
                schema.LoadSessionRequest(
                    session_id=session_id,
                    cwd=cwd,
                    additional_directories=additional_directories,
                    mcp_servers=[*mcp_servers],
                ),
                schema.LoadSessionResponse,
            )
            return NativeAcpSession(client.provider, cwd, session_id, loaded)
        if (
            capabilities is not None
            and capabilities.session_capabilities is not None
            and capabilities.session_capabilities.resume is not None
        ):
            resumed = await request_model(
                client.connection,
                acp.AGENT_METHODS["session_resume"],
                schema.ResumeSessionRequest(
                    session_id=session_id,
                    cwd=cwd,
                    additional_directories=additional_directories,
                    mcp_servers=[*mcp_servers],
                ),
                schema.ResumeSessionResponse,
            )
            return NativeAcpSession(client.provider, cwd, session_id, resumed)
        raise ValueError("The ACP provider cannot reopen this conversation")

    async def prompt(
        self, client: NativeAcpClient, request: schema.PromptRequest
    ) -> schema.PromptResponse:
        return await request_model(
            client.connection,
            acp.AGENT_METHODS["session_prompt"],
            request,
            schema.PromptResponse,
        )

    async def cancel(self, client: NativeAcpClient, session_id: str) -> None:
        await notify_model(
            client.connection,
            acp.AGENT_METHODS["session_cancel"],
            schema.CancelNotification(session_id=session_id),
        )

    @staticmethod
    def prepare_prompt(
        prompt: str | Sequence[UserContent] | None,
        capabilities: schema.AgentCapabilities | None,
        *,
        context: str | None = None,
    ) -> list[ContentBlock]:
        blocks: list[ContentBlock] = []
        if context:
            blocks.append(acp.text_block(context))
        supported = (
            capabilities.prompt_capabilities if capabilities is not None else None
        )
        for part in [prompt] if isinstance(prompt, str) else prompt or []:
            if isinstance(part, str | TextContent):
                blocks.append(
                    acp.text_block(
                        part.content if isinstance(part, TextContent) else part
                    )
                )
            elif isinstance(part, BinaryContent) and part.is_image:
                if supported is None or not supported.image:
                    raise ValueError("This ACP agent does not support image prompts")
                blocks.append(
                    schema.ImageContentBlock(
                        type="image", data=part.base64, mime_type=part.media_type
                    )
                )
            else:
                raise ValueError("ACP accepts text and supported inline images")
        if not blocks:
            raise ValueError("ACP requires a non-empty prompt")
        return blocks
