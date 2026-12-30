"""Generate static Starlight Python API reference pages using Griffe.

Reads `octomate`, `octomate_protocol`, and `octomate_cli` statically via `griffe`
and `griffe-pydantic` without importing runtime dependencies or opening a database.
Writes Markdown files under `docs/src/content/docs/en/api/`.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import griffe
from griffe import (
    Alias,
    Attribute,
    Class,
    DocstringAdmonition,
    DocstringAttribute,
    DocstringParameter,
    DocstringRaise,
    DocstringReturn,
    DocstringSection,
    DocstringSectionAdmonition,
    DocstringSectionAttributes,
    DocstringSectionExamples,
    DocstringSectionKind,
    DocstringSectionParameters,
    DocstringSectionRaises,
    DocstringSectionReturns,
    DocstringSectionText,
    Expr,
    Extensions,
    Function,
    Module,
    Object,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
API_OUT_DIR = REPO_ROOT / "docs" / "src" / "content" / "docs" / "en" / "api"

IGNORED_CLASS_ATTRS = frozenset(
    {
        "model_config",
        "model_fields",
        "model_computed_fields",
        "model_extra",
        "model_fields_set",
    }
)

RAW_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9_.:|-]*)>")
CODE_SPAN_RE = re.compile(r"(`+[^`]*`+)")
HEADING_RE = re.compile(r"^(#{1,6})\s+", re.MULTILINE)


@dataclass(frozen=True)
class ModuleTarget:
    """One module or symbol target to render on an API page."""

    path: str
    members: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApiPageSpec:
    """Definition of one generated API reference page."""

    rel_path: str
    title: str
    description: str
    targets: tuple[ModuleTarget, ...] = ()
    intro: str = ""
    children: tuple[tuple[str, str, str], ...] = ()


def m(path: str, *members: str) -> ModuleTarget:
    """Shorthand constructor for a ModuleTarget."""
    return ModuleTarget(path=path, members=members)


API_PAGES: tuple[ApiPageSpec, ...] = (
    ApiPageSpec(
        rel_path="core.md",
        title="Core",
        description="Core Octomate application container, dependency providers, and database engine configuration.",
        intro="Core host primitives: the `Octomate` coordinator, FastAPI dependency helpers, and `Arcanus` / SQLAlchemy database engine setup.",
        targets=(
            m("octomate.base"),
            m("octomate.dependencies"),
            m("octomate.database"),
        ),
    ),
    ApiPageSpec(
        rel_path="nerve.md",
        title="Nerve & Events",
        description="One-way inbound signals, outbound event streams, fiber execution, and Siphon dispatch.",
        intro="The two one-way nerves (`Nerves.signals` inbound and `Nerves.events` outbound), event envelopes, fiber helpers, and `Siphon` per-thread delivery.",
        targets=(
            m("octomate.nerve"),
            m("octomate.signals"),
            m("octomate.events"),
            m("octomate.fibers"),
            m("octomate.tentacles.siphon"),
        ),
    ),
    # Tentacle Contracts
    ApiPageSpec(
        rel_path="tentacles/index.md",
        title="Tentacle Contracts",
        description="Shared Tentacle base contracts, Feelers, Hooks, Tailers, and ACP bridge modules.",
        intro="Shared base classes and contracts implemented by concrete Agent, Channel, MCP, and ACP tentacles. Concrete vendor integrations live outside this shared reference.",
        children=(
            (
                "Base Contracts",
                "/en/api/tentacles/base/",
                "`Tentacle`, `AgentTentacle`, `AgentDeps`, `AgentInk`, `AgentSiphon`, `DrivingTrait`/`NativeTrait`/`TranscriptTrait`, `ChannelTentacle`, `Chromo`, `ChannelInk`, `McpTentacle`, deferred & stream helpers",
            ),
            (
                "Feelers",
                "/en/api/tentacles/feelers/",
                "Outbound `Feelers` base, output, artifact, deferred action, OAuth, and status hooks",
            ),
            (
                "Hooks & Tailer",
                "/en/api/tentacles/hooks/",
                "Native client `hook_guard`, lock helpers, and transcript `Tailer` contracts",
            ),
            (
                "ACP",
                "/en/api/tentacles/acp/",
                "Agent Client Protocol (`ACP`) channel, broker, transport, auth, and workspace adapters",
            ),
        ),
    ),
    ApiPageSpec(
        rel_path="tentacles/base.md",
        title="Base Contracts",
        description="Core Tentacle, AgentTentacle, ChannelTentacle, McpTentacle, deferred action, streaming, and checklist contracts.",
        targets=(
            m("octomate.tentacles.base"),
            m("octomate.tentacles.agent.base"),
            m("octomate.tentacles.agent.siphon"),
            m("octomate.tentacles.agent.traits"),
            m("octomate.tentacles.channel"),
            m("octomate.tentacles.mcp"),
            m("octomate.tentacles.deferred"),
            m("octomate.tentacles.stream"),
            m("octomate.tentacles.checklist"),
        ),
    ),
    ApiPageSpec(
        rel_path="tentacles/feelers.md",
        title="Feelers",
        description="Channel outbound Feeler contracts for output streaming, artifacts, deferred batches, OAuth, and status updates.",
        targets=(
            m("octomate.tentacles.feelers.base"),
            m("octomate.tentacles.feelers.output"),
            m("octomate.tentacles.feelers.artifacts"),
            m("octomate.tentacles.feelers.deferred"),
            m("octomate.tentacles.feelers.oauth"),
            m("octomate.tentacles.feelers.status"),
        ),
    ),
    ApiPageSpec(
        rel_path="tentacles/hooks.md",
        title="Hooks & Tailer",
        description="Shared hook authentication, locking primitives, and native transcript tailer base contracts.",
        targets=(
            m("octomate.tentacles.hooks"),
            m("octomate.tentacles.locks"),
            m("octomate.tentacles.tailer"),
        ),
    ),
    ApiPageSpec(
        rel_path="tentacles/acp.md",
        title="ACP",
        description="Agent Client Protocol (ACP) channel, broker, transport, history, elicitation, and workspace modules.",
        targets=(
            m("octomate.tentacles.acp.channel"),
            m("octomate.tentacles.acp.base"),
            m("octomate.tentacles.acp.ink"),
            m("octomate.tentacles.acp.broker"),
            m("octomate.tentacles.acp.routes"),
            m("octomate.tentacles.acp.transport"),
            m("octomate.tentacles.acp.auth"),
            m("octomate.tentacles.acp.client"),
            m("octomate.tentacles.acp.history"),
            m("octomate.tentacles.acp.adapter"),
            m("octomate.tentacles.acp.elicitation"),
            m("octomate.tentacles.acp.workspace"),
        ),
    ),
    # Reflex Graph
    ApiPageSpec(
        rel_path="reflex/index.md",
        title="Reflex Graph",
        description="Reflex state machine graph, state, suspender, crossing helpers, and transition nodes.",
        intro="The `Reflex` execution graph drives every server-managed turn from wake-up through routing, execution, deferred suspension, and Gateway handoffs.",
        children=(
            (
                "Graph, State & Suspender",
                "/en/api/reflex/graph/",
                "`ReflexGraph`, `ReflexState`, `Suspender`, and channel/agent `crossing` helpers",
            ),
            (
                "Nodes",
                "/en/api/reflex/nodes/",
                "`Awake`, `Command`, `Route`, `React`, `Summon`, `Scheme`, `Teleport`, and `ResumeDeferred` nodes",
            ),
        ),
    ),
    ApiPageSpec(
        rel_path="reflex/graph.md",
        title="Graph, State & Suspender",
        description="Reflex graph definition, state container, deferred suspender, and crossing helpers.",
        targets=(
            m("octomate.reflex.graph"),
            m("octomate.reflex.state"),
            m("octomate.reflex.suspender"),
            m("octomate.reflex.crossing"),
        ),
    ),
    ApiPageSpec(
        rel_path="reflex/nodes.md",
        title="Nodes",
        description="Reflex graph nodes for waking, routing, commands, agent turns, Gateway spells, and deferred resumption.",
        targets=(
            m("octomate.reflex.nodes.awake"),
            m("octomate.reflex.nodes.command"),
            m("octomate.reflex.nodes.route"),
            m("octomate.reflex.nodes.react"),
            m("octomate.reflex.nodes.summon"),
            m("octomate.reflex.nodes.scheme"),
            m("octomate.reflex.nodes.teleport"),
            m("octomate.reflex.nodes.resume_deferred"),
        ),
    ),
    # Habitats & Volumes
    ApiPageSpec(
        rel_path="habitats/index.md",
        title="Habitats & Volumes",
        description="Habitat execution providers (native, SRT, SBX, SSH, REH) and Volume/Workspace managers.",
        intro="Isolated execution environments (`Habitat`), persistent storage (`Volume` and `Profile`), and Remote Extension Host (`REH`) bridges.",
        children=(
            (
                "Providers",
                "/en/api/habitats/providers/",
                "`Habitat` base contract, `local`, `native`, `srt`, `sbx`, `ssh`, and `reh` bridge modules",
            ),
            (
                "Managers",
                "/en/api/habitats/managers/",
                "`HabitatManager`, `VolumeManager`, `StorageManager`, and `WorkspaceManager`",
            ),
        ),
    ),
    ApiPageSpec(
        rel_path="habitats/providers.md",
        title="Providers",
        description="Habitat base contracts, native/SRT/SBX/SSH implementations, and REH remote workspace bridges.",
        targets=(
            m("octomate.habitat.base"),
            m("octomate.habitat.local"),
            m("octomate.habitat.native"),
            m("octomate.habitat.ssh"),
            m("octomate.habitat.srt.base"),
            m("octomate.habitat.sbx.base"),
            m("octomate.habitat.reh.client"),
            m("octomate.habitat.reh.commands"),
            m("octomate.habitat.reh.filesystem"),
            m("octomate.habitat.reh.process"),
            m("octomate.habitat.reh.workspace"),
        ),
    ),
    ApiPageSpec(
        rel_path="habitats/managers.md",
        title="Managers",
        description="Persistence and lifecycle managers for Habitats, Volumes, Storages, and Workspaces.",
        targets=(
            m("octomate.managers.habitat"),
            m("octomate.managers.volumes"),
            m("octomate.managers.storages"),
            m("octomate.managers.workspaces.base"),
        ),
    ),
    # Managers
    ApiPageSpec(
        rel_path="managers/index.md",
        title="Managers",
        description="Database-backed managers built on Arcanus for threads, conversations, commands, users, resources, and MCP.",
        intro="Managers own all `Arcanus` database persistence and domain policy. Tentacles call managers rather than querying ORM models directly.",
        children=(
            (
                "Base Manager",
                "/en/api/managers/base/",
                "Shared `Manager` base class and session lifecycle helpers",
            ),
            (
                "Conversations",
                "/en/api/managers/conversations/",
                "Threads, conversations, deferred batches, Gateway, todos, and steps",
            ),
            (
                "Commands",
                "/en/api/managers/commands/",
                "Command catalog resolution and command execution receipts",
            ),
            (
                "Users & Auth",
                "/en/api/managers/users/",
                "Users, linked profiles, invitations, sessions, and API tokens",
            ),
            (
                "Resources",
                "/en/api/managers/resources/",
                "Projects, artifacts, files, and skills managers",
            ),
            (
                "MCP & OAuth",
                "/en/api/managers/mcp/",
                "MCP connector records, OAuth grants, and spill storage",
            ),
        ),
    ),
    ApiPageSpec(
        rel_path="managers/base.md",
        title="Base Manager",
        description="Shared Manager base class and database session wiring.",
        targets=(m("octomate.managers.base"),),
    ),
    ApiPageSpec(
        rel_path="managers/conversations.md",
        title="Conversations",
        description="Managers for threads, conversations, deferred action batches, Gateway routing, todos, and steps.",
        targets=(
            m("octomate.managers.thread"),
            m("octomate.managers.conversation"),
            m("octomate.managers.deferred"),
            m("octomate.managers.gateway"),
            m("octomate.managers.todos"),
            m("octomate.managers.steps"),
        ),
    ),
    ApiPageSpec(
        rel_path="managers/commands.md",
        title="Commands",
        description="Slash command catalog resolution, routing, and execution receipt managers.",
        targets=(
            m("octomate.managers.commands"),
            m("octomate.commands"),
        ),
    ),
    ApiPageSpec(
        rel_path="managers/users.md",
        title="Users & Auth",
        description="User accounts, channel profile linking, session authentication, and token management.",
        targets=(
            m("octomate.managers.user"),
            m("octomate.managers.auth"),
            m("octomate.auth"),
        ),
    ),
    ApiPageSpec(
        rel_path="managers/resources.md",
        title="Resources",
        description="Managers for projects, artifacts, remote workspace files, and skills.",
        targets=(
            m("octomate.managers.project"),
            m("octomate.managers.artifacts"),
            m("octomate.artifacts"),
            m("octomate.managers.files"),
            m("octomate.managers.skills"),
        ),
    ),
    ApiPageSpec(
        rel_path="managers/mcp.md",
        title="MCP & OAuth",
        description="Managers for MCP connectors, per-user OAuth credentials, and message spills.",
        targets=(
            m("octomate.managers.mcp"),
            m("octomate.managers.oauth"),
            m("octomate.managers.spills"),
        ),
    ),
    # Schemas & Types
    ApiPageSpec(
        rel_path="schemas/index.md",
        title="Schemas & Types",
        description="Pydantic domain schemas, Arcanus transmuters, discriminated unions, and shared literal types.",
        intro="Typed domain schemas and literal types shared across core managers, the Reflex graph, and Tentacle implementations.",
        children=(
            (
                "Conversations",
                "/en/api/schemas/conversations/",
                "Threads, conversations, runs, messages, events, segments, actions, compactions, steps, comments",
            ),
            (
                "Commands",
                "/en/api/schemas/commands/",
                "Command descriptors, invocations, and receipts",
            ),
            (
                "Graph & Routing",
                "/en/api/schemas/graph/",
                "Triage, deferred batches, agent metadata, operations, and model descriptors",
            ),
            (
                "Users & Auth",
                "/en/api/schemas/users/",
                "Users, linked profiles, sessions, tokens, and authorization scopes",
            ),
            (
                "Resources",
                "/en/api/schemas/resources/",
                "Artifacts, projects, MCP, OAuth, todos, spills, habitats, volumes, workspaces, files, skills, pagination",
            ),
            (
                "Types",
                "/en/api/schemas/types/",
                "Shared literal types and enums under `octomate.types`",
            ),
        ),
    ),
    ApiPageSpec(
        rel_path="schemas/conversations.md",
        title="Conversations",
        description="Domain schemas for threads, conversations, runs, messages, events, segments, actions, compactions, steps, and comments.",
        targets=(
            m("octomate.schemas.thread"),
            m("octomate.schemas.conversation"),
            m("octomate.schemas.runs"),
            m("octomate.schemas.messages"),
            m("octomate.schemas.events"),
            m("octomate.schemas.segments"),
            m("octomate.schemas.actions"),
            m("octomate.schemas.compactions"),
            m("octomate.schemas.steps"),
            m("octomate.schemas.comments"),
        ),
    ),
    ApiPageSpec(
        rel_path="schemas/commands.md",
        title="Commands",
        description="Shared command descriptors, arguments, and execution receipt schemas.",
        targets=(m("octomate.schemas.commands"),),
    ),
    ApiPageSpec(
        rel_path="schemas/graph.md",
        title="Graph & Routing",
        description="Schemas for triage decisions, deferred action batches, agent metadata, and operations.",
        targets=(
            m("octomate.schemas.triage"),
            m("octomate.schemas.deferred"),
            m("octomate.schemas.agent"),
            m("octomate.schemas.operations"),
        ),
    ),
    ApiPageSpec(
        rel_path="schemas/users.md",
        title="Users & Auth",
        description="User, profile, authentication, token, and authorization schemas.",
        targets=(
            m("octomate.schemas.user"),
            m("octomate.schemas.auth"),
            m("octomate.schemas.authorization"),
        ),
    ),
    ApiPageSpec(
        rel_path="schemas/resources.md",
        title="Resources",
        description="Schemas for artifacts, projects, MCP, OAuth, todos, spills, habitats, volumes, workspaces, files, skills, and pagination.",
        targets=(
            m("octomate.schemas.artifacts"),
            m("octomate.schemas.project"),
            m("octomate.schemas.mcp"),
            m("octomate.schemas.oauth"),
            m("octomate.schemas.todos"),
            m("octomate.schemas.spills"),
            m("octomate.schemas.habitat"),
            m("octomate.schemas.files"),
            m("octomate.schemas.skills"),
            m("octomate.schemas.pagination"),
            m("octomate.schemas.volumes.base"),
            m("octomate.schemas.volumes.storage"),
            m("octomate.schemas.workspaces.base"),
            m("octomate.schemas.workspaces.filesystem"),
            m("octomate.schemas.workspaces.schema"),
        ),
    ),
    ApiPageSpec(
        rel_path="schemas/types.md",
        title="Types",
        description="Shared model and provider metadata, literal types, enums, and JSON value definitions under octomate.types.",
        targets=(
            m("octomate.types.auth"),
            m("octomate.types.compactions"),
            m("octomate.types.conversations"),
            m("octomate.types.deferred"),
            m("octomate.types.files"),
            m("octomate.types.json"),
            m("octomate.types.model"),
            m("octomate.types.oauth"),
            m("octomate.types.permissions"),
            m("octomate.types.providers"),
            m("octomate.types.threads"),
            m("octomate.types.todos"),
            m("octomate.types.volumes"),
        ),
    ),
    # Configuration
    ApiPageSpec(
        rel_path="config/index.md",
        title="Configuration",
        description="Pydantic settings models for deployment, tentacles, habitats, agents, channels, MCP, auth, providers, artifacts, and observability.",
        intro="Every YAML and environment setting validated at startup, generated directly from Pydantic `Field(description=...)` definitions.",
        children=(
            (
                "Deployment",
                "/en/api/config/deployment/",
                "Core server settings, database URL, and `tentacles.yaml` registry",
            ),
            (
                "Habitat",
                "/en/api/config/habitat/",
                "`native`, `srt`, `sbx`, and `ssh` habitat and volume settings",
            ),
            (
                "Agents",
                "/en/api/config/agents/",
                "Common agent settings plus Claude Code, Codex, DeepSeek, ACP, and Inkling configs",
            ),
            (
                "Channels",
                "/en/api/config/channels/",
                "FastAPI, Trunkline static UI, Slack, Lark, Discord, NapCat, ACP channel, and GitHub configs",
            ),
            (
                "MCP Connectors",
                "/en/api/config/mcp/",
                "Remote MCP connector configuration models",
            ),
            (
                "Accounts & OAuth",
                "/en/api/config/auth/",
                "Session, token, invitation, and OAuth client settings",
            ),
            (
                "Providers & Models",
                "/en/api/config/providers/",
                "Model provider credentials and model catalog definitions",
            ),
            (
                "Artifacts",
                "/en/api/config/artifacts/",
                "Artifact storage and rendering limits",
            ),
            (
                "Observability",
                "/en/api/config/observability/",
                "Logging and optional Logfire telemetry configuration",
            ),
        ),
    ),
    ApiPageSpec(
        rel_path="config/deployment.md",
        title="Deployment",
        description="Core server, path, database, and tentacle registry configuration models.",
        targets=(
            m("octomate.config.base"),
            m("octomate.config.database"),
            m("octomate.config.tentacles"),
        ),
    ),
    ApiPageSpec(
        rel_path="config/habitat.md",
        title="Habitat",
        description="Configuration models for native, SRT, SBX, and SSH habitats and storage volumes.",
        targets=(m("octomate.config.habitat"),),
    ),
    ApiPageSpec(
        rel_path="config/agents.md",
        title="Agents",
        description="Configuration models for Claude Code, Codex, DeepSeek Harness, ACP, and Inkling agents.",
        targets=(
            m("octomate.config.acp", "AcpProvider", "AcpAgentConfig"),
            m("octomate.config.agents.common"),
            m("octomate.config.agents.claude"),
            m("octomate.config.agents.codex"),
            m("octomate.config.agents.deepseek"),
            m("octomate.config.agents.inkling"),
        ),
    ),
    ApiPageSpec(
        rel_path="config/channels.md",
        title="Channels",
        description="Configuration models for FastAPI, Trunkline static UI, Slack, Lark, Discord, NapCat, ACP channels, and GitHub.",
        targets=(
            m("octomate.config.acp", "AcpChannelConfig"),
            m("octomate.config.channels"),
            m("octomate.config.trunkline"),
            m("octomate.config.github"),
        ),
    ),
    ApiPageSpec(
        rel_path="config/mcp.md",
        title="MCP Connectors",
        description="Configuration models for MCP connectors and presets.",
        targets=(m("octomate.config.mcp.base"),),
    ),
    ApiPageSpec(
        rel_path="config/auth.md",
        title="Accounts & OAuth",
        description="Authentication, session cookie, token, and OAuth provider configuration models.",
        targets=(
            m("octomate.config.auth"),
            m("octomate.config.oauth"),
        ),
    ),
    ApiPageSpec(
        rel_path="config/providers.md",
        title="Providers & Models",
        description="Model provider and model profile configuration models.",
        targets=(
            m("octomate.config.providers"),
            m("octomate.config.models"),
        ),
    ),
    ApiPageSpec(
        rel_path="config/artifacts.md",
        title="Artifacts",
        description="Artifact storage and attachment configuration models.",
        targets=(m("octomate.config.artifacts"),),
    ),
    ApiPageSpec(
        rel_path="config/observability.md",
        title="Observability",
        description="Logging and Logfire telemetry configuration models.",
        targets=(m("octomate.config.observability"),),
    ),
    # MCP & OAuth
    ApiPageSpec(
        rel_path="mcp/index.md",
        title="MCP & OAuth",
        description="Served Octomate MCP server, MCP proxy, MCP Apps, and OAuth flow modules.",
        intro="Built-in `Octomate MCP` tools, remote `MCP Proxy` routing, `MCP Apps` host integration, and per-user `OAuth` flows.",
        children=(
            (
                "Server & Proxy",
                "/en/api/mcp/server/",
                "MCP server, proxy, Gateway/History/Project/Artifact/Skill/REH tools, discovery, apps, and transport",
            ),
            (
                "OAuth",
                "/en/api/mcp/oauth/",
                "Authorization policy and OAuth flow/route handlers",
            ),
        ),
    ),
    ApiPageSpec(
        rel_path="mcp/server.md",
        title="Server & Proxy",
        description="Octomate MCP server, proxy, discovery, MCP Apps, tool modules, and HTTP transport.",
        targets=(
            m("octomate.mcp.server"),
            m("octomate.mcp.proxy"),
            m("octomate.mcp.gateway"),
            m("octomate.mcp.history"),
            m("octomate.mcp.discovery"),
            m("octomate.mcp.apps"),
            m("octomate.mcp.projects"),
            m("octomate.mcp.artifacts"),
            m("octomate.mcp.skills"),
            m("octomate.mcp.reh"),
            m("octomate.mcp.oauth"),
            m("octomate.mcp.base"),
            m("octomate.mcp.transport"),
            m("octomate.mcp.routes"),
            m("octomate.mcp.dependencies"),
        ),
    ),
    ApiPageSpec(
        rel_path="mcp/oauth.md",
        title="OAuth",
        description="Core authorization primitives and OAuth connector flows and routes.",
        targets=(
            m("octomate.authorization"),
            m("octomate.oauth.base"),
            m("octomate.oauth.flows"),
            m("octomate.oauth.mcp"),
            m("octomate.oauth.routes"),
        ),
    ),
    # Capabilities (Inkling)
    ApiPageSpec(
        rel_path="capabilities/index.md",
        title="Capabilities",
        description="Built-in Inkling agent tools, compaction, persistence, and execution harness.",
        intro="Modules powering Octomate's built-in `Inkling` agent: tool capabilities, compaction, persistence, and its Pydantic AI harness.",
        children=(
            (
                "Tools",
                "/en/api/capabilities/tools/",
                "Ask, todos, tools, compaction, and persistence capabilities",
            ),
            (
                "Harness",
                "/en/api/capabilities/harness/",
                "Inkling agent, react loop, deferred action bridge, and MCP binding",
            ),
        ),
    ),
    ApiPageSpec(
        rel_path="capabilities/tools.md",
        title="Tools",
        description="Inkling capabilities for asking questions, todo tracking, tools, compaction, and persistence.",
        targets=(
            m("tentacles.inkling.capabilities.ask"),
            m("tentacles.inkling.capabilities.todos"),
            m("tentacles.inkling.capabilities.tools"),
            m("tentacles.inkling.capabilities.compaction"),
            m("tentacles.inkling.capabilities.persistence"),
        ),
    ),
    ApiPageSpec(
        rel_path="capabilities/harness.md",
        title="Harness",
        description="Inkling agent assembly, execution loop, deferred actions, and MCP client binding.",
        targets=(
            m("tentacles.inkling.agent"),
            m("tentacles.inkling.react"),
            m("tentacles.inkling.deferred"),
            m("tentacles.inkling.mcp"),
        ),
    ),
    # Protocol
    ApiPageSpec(
        rel_path="protocol/index.md",
        title="Protocol",
        description="Shared wire contracts between the Octomate server and octomate_cli.",
        intro="Lightweight wire contracts in `octomate_protocol` shared by the server and `octomate_cli` without pulling server runtime dependencies into the CLI.",
        children=(
            (
                "Configuration",
                "/en/api/protocol/config/",
                "Shared client and service configuration contracts",
            ),
            (
                "Deployment",
                "/en/api/protocol/deployment/",
                "Deployment metadata and initialization payloads",
            ),
            (
                "Transcript Streaming",
                "/en/api/protocol/stream/",
                "Transcript WebSocket streaming and visualization payloads",
            ),
            (
                "Extensions",
                "/en/api/protocol/extensions/",
                "Gateway, hook, and DeepSeek wire payloads",
            ),
        ),
    ),
    ApiPageSpec(
        rel_path="protocol/config.md",
        title="Configuration",
        description="Shared configuration wire models in octomate_protocol.config.",
        targets=(m("octomate_protocol.config"),),
    ),
    ApiPageSpec(
        rel_path="protocol/deployment.md",
        title="Deployment",
        description="Shared deployment metadata contracts in octomate_protocol.deployment.",
        targets=(m("octomate_protocol.deployment"),),
    ),
    ApiPageSpec(
        rel_path="protocol/stream.md",
        title="Transcript Streaming",
        description="Transcript streaming and visualization contracts in octomate_protocol.",
        targets=(
            m("octomate_protocol.stream"),
            m("octomate_protocol.visualizations"),
        ),
    ),
    ApiPageSpec(
        rel_path="protocol/extensions.md",
        title="Extensions",
        description="Shared Gateway, hook, and DeepSeek wire payloads in octomate_protocol.",
        targets=(
            m("octomate_protocol.gateway"),
            m("octomate_protocol.hooks"),
            m("octomate_protocol.deepseek"),
        ),
    ),
    # CLI
    ApiPageSpec(
        rel_path="cli/index.md",
        title="CLI",
        description="octomate_cli operator commands, native integrations, transcript streaming, and maintenance wizards.",
        intro="The standalone `octomate-cli` package: service management, native client hook/MCP installers, transcript streaming, and interactive setup wizards.",
        children=(
            (
                "Commands",
                "/en/api/cli/commands/",
                "Entrypoint, service lifecycle, auth, users, MCP, habitats, SBX, and SSH commands",
            ),
            (
                "Native Integrations",
                "/en/api/cli/integrations/",
                "Claude Code, Codex, and DeepSeek hook & MCP installers",
            ),
            (
                "Streaming",
                "/en/api/cli/streaming/",
                "Hook event emission, process launch, transcript upload, and file streamers",
            ),
            (
                "Maintenance",
                "/en/api/cli/maintenance/",
                "Installation layout, deployment helpers, and interactive setup wizards",
            ),
        ),
    ),
    ApiPageSpec(
        rel_path="cli/commands.md",
        title="Commands",
        description="Core octomate_cli command groups for service management, auth, MCP, habitats, SBX, and SSH.",
        targets=(
            m("octomate_cli.main"),
            m("octomate_cli.config"),
            m("octomate_cli.cli"),
            m("octomate_cli.app"),
            m("octomate_cli.service"),
            m("octomate_cli.init"),
            m("octomate_cli.users"),
            m("octomate_cli.mcp"),
            m("octomate_cli.auth"),
            m("octomate_cli.habitat"),
            m("octomate_cli.sbx"),
            m("octomate_cli.ssh"),
        ),
    ),
    ApiPageSpec(
        rel_path="cli/integrations.md",
        title="Native Integrations",
        description="CLI installers for Claude Code, Codex, and DeepSeek hooks and MCP registration.",
        targets=(
            m("octomate_cli.tentacles.hooks"),
            m("octomate_cli.tentacles.mcp"),
            m("octomate_cli.tentacles.claude.hooks"),
            m("octomate_cli.tentacles.claude.mcp"),
            m("octomate_cli.tentacles.codex.hooks"),
            m("octomate_cli.tentacles.codex.mcp"),
            m("octomate_cli.tentacles.deepseek.hooks"),
            m("octomate_cli.tentacles.deepseek.mcp"),
        ),
    ),
    ApiPageSpec(
        rel_path="cli/streaming.md",
        title="Streaming",
        description="Hook emission, launch wrappers, transcript management, and live file streamers.",
        targets=(
            m("octomate_cli.emit"),
            m("octomate_cli.launch"),
            m("octomate_cli.transcripts"),
            m("octomate_cli.streaming.files"),
            m("octomate_cli.streaming.codex"),
            m("octomate_cli.streaming.deepseek"),
        ),
    ),
    ApiPageSpec(
        rel_path="cli/maintenance.md",
        title="Maintenance",
        description="Installation state, deployment templates, and interactive setup wizards.",
        targets=(
            m("octomate_cli.installation"),
            m("octomate_cli.deployment"),
            m("octomate_cli.wizard.base"),
            m("octomate_cli.wizard.agents"),
            m("octomate_cli.wizard.channels"),
            m("octomate_cli.wizard.habitat"),
            m("octomate_cli.wizard.mcp"),
        ),
    ),
)


def yaml_quote(value: str) -> str:
    """Return a YAML double-quoted string."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def escape_markdown_prose(text: str) -> str:
    """Escape raw angle-bracket placeholders outside inline code and fenced blocks."""
    lines = text.splitlines()
    out: list[str] = []
    in_fence = False
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        # Demote any raw Markdown headings inside docstrings so they don't break TOC hierarchy.
        heading_match = HEADING_RE.match(line)
        if heading_match:
            line = f"**{line[heading_match.end() :].strip()}**"
        parts = CODE_SPAN_RE.split(line)
        for i in range(0, len(parts), 2):
            parts[i] = RAW_TAG_RE.sub(r"`<\1>`", parts[i])
        out.append("".join(parts))
    return "\n".join(out).strip()


def escape_cell(text: str) -> str:
    """Format arbitrary text safely for a single Markdown table cell."""
    cleaned = escape_markdown_prose(text).replace("|", "\\|")
    return re.sub(r"\s+", " ", cleaned).strip()


def code_cell(text: str | None) -> str:
    """Render an optional expression or annotation as inline code in a table cell."""
    if not text:
        return "—"
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) > 96:
        compact = compact[:93] + "..."
    escaped = compact.replace("|", "\\|")
    if "`" in escaped:
        return f"`` {escaped} ``"
    return f"`{escaped}`"


def expr_str(expr: str | Expr | None) -> str:
    """Convert a Griffe expression or string safely to source text."""
    if expr is None:
        return ""
    return str(expr)


def format_function_signature(func: Function, *, is_method: bool = False) -> str:
    """Build a readable Python signature string for a function or method."""
    decorators: list[str] = []
    for dec in func.decorators:
        dec_text = expr_str(dec.value)
        if dec_text in {"classmethod", "staticmethod", "property", "abstractmethod"}:
            decorators.append(f"@{dec_text}")
    prefix = "async def" if "async" in func.labels else "def"
    params: list[str] = []
    for param in func.parameters:
        if is_method and param.name in {"self", "cls"} and not param.annotation:
            params.append(param.name)
            continue
        kind_prefix = ""
        if param.kind.value == "variadic positional":
            kind_prefix = "*"
        elif param.kind.value == "variadic keyword":
            kind_prefix = "**"
        piece = f"{kind_prefix}{param.name}"
        if param.annotation is not None:
            piece += f": {expr_str(param.annotation)}"
        if param.default is not None:
            piece += f" = {expr_str(param.default)}"
        params.append(piece)

    ret = f" -> {expr_str(func.returns)}" if func.returns is not None else ""
    one_line = f"{prefix} {func.name}({', '.join(params)}){ret}"
    if len(one_line) <= 84 or not params:
        body = one_line
    else:
        indented = ",\n".join(f"    {p}" for p in params)
        body = f"{prefix} {func.name}(\n{indented},\n){ret}"
    if decorators:
        return "\n".join([*decorators, body])
    return body


def format_class_header(cls: Class) -> str:
    """Build a Python class header signature block."""
    decorators: list[str] = []
    for dec in cls.decorators:
        dec_text = expr_str(dec.value)
        if dec_text.startswith("dataclass"):
            decorators.append(f"@{dec_text}")
    bases = ", ".join(expr_str(base) for base in cls.bases)
    header = f"class {cls.name}({bases})" if bases else f"class {cls.name}"
    if decorators:
        return "\n".join([*decorators, header])
    return header


def render_docstring(obj: Object) -> str:
    """Parse a Google-style docstring into clean Starlight Markdown."""
    if not obj.docstring or not obj.docstring.value.strip():
        return ""
    sections: Sequence[DocstringSection] = obj.docstring.parse("google")
    blocks: list[str] = []
    for section in sections:
        match section:
            case DocstringSectionText():
                text = escape_markdown_prose(section.value)
                if text:
                    blocks.append(text)
            case DocstringSectionParameters():
                rows = [
                    f"| `{item.name}` | {code_cell(expr_str(item.annotation))} | {escape_cell(item.description)} |"
                    for item in section.value
                    if isinstance(item, DocstringParameter)
                ]
                if rows:
                    blocks.append(
                        "**Parameters**\n\n"
                        "| Name | Type | Description |\n"
                        "|---|---|---|\n" + "\n".join(rows)
                    )
            case DocstringSectionAttributes():
                rows = [
                    f"| `{item.name}` | {code_cell(expr_str(item.annotation))} | {escape_cell(item.description)} |"
                    for item in section.value
                    if isinstance(item, DocstringAttribute)
                ]
                if rows:
                    blocks.append(
                        "**Attributes**\n\n"
                        "| Name | Type | Description |\n"
                        "|---|---|---|\n" + "\n".join(rows)
                    )
            case DocstringSectionReturns():
                rows = [
                    f"| {code_cell(item.name or None)} | {code_cell(expr_str(item.annotation))} | {escape_cell(item.description)} |"
                    for item in section.value
                    if isinstance(item, DocstringReturn)
                ]
                if rows:
                    blocks.append(
                        "**Returns**\n\n"
                        "| Name | Type | Description |\n"
                        "|---|---|---|\n" + "\n".join(rows)
                    )
            case DocstringSectionRaises():
                rows = [
                    f"| {code_cell(expr_str(item.annotation))} | {escape_cell(item.description)} |"
                    for item in section.value
                    if isinstance(item, DocstringRaise)
                ]
                if rows:
                    blocks.append(
                        "**Raises**\n\n"
                        "| Exception | Description |\n"
                        "|---|---|\n" + "\n".join(rows)
                    )
            case DocstringSectionAdmonition():
                val = section.value
                if isinstance(val, DocstringAdmonition):
                    kind_text = expr_str(val.kind) or "note"
                    kind = kind_text.lower()
                    admon = (
                        kind if kind in {"note", "tip", "caution", "danger"} else "note"
                    )
                    title = section.title or kind_text.title()
                    body = escape_markdown_prose(val.description)
                    blocks.append(f":::{admon}[{title}]\n{body}\n:::")
            case DocstringSectionExamples():
                parts: list[str] = []
                for ex_kind, ex_text in section.value:
                    if ex_kind == DocstringSectionKind.text:
                        cleaned = escape_markdown_prose(ex_text)
                        if cleaned:
                            parts.append(cleaned)
                    else:
                        parts.append(f"```python\n{ex_text.strip()}\n```")
                if parts:
                    blocks.append("**Examples**\n\n" + "\n\n".join(parts))
            case _:
                raw = str(section.value).strip()
                if raw:
                    blocks.append(escape_markdown_prose(raw))
    return "\n\n".join(blocks)


def render_attribute_table(attrs: Sequence[Attribute], heading: str) -> str:
    """Render attributes or Pydantic fields as a Markdown table."""
    if not attrs:
        return ""
    rows: list[str] = []
    for attr in attrs:
        ann = code_cell(expr_str(attr.annotation))
        default = code_cell(expr_str(attr.value))
        doc = escape_cell(attr.docstring.value) if attr.docstring else "—"
        rows.append(f"| `{attr.name}` | {ann} | {default} | {doc} |")
    return (
        f"**{heading}**\n\n"
        "| Name | Type | Default | Description |\n"
        "|---|---|---|---|\n" + "\n".join(rows)
    )


def render_class(cls: Class, heading_level: int = 3) -> str:
    """Render a class with its bases, docstring, fields/attributes, and public methods."""
    hashes = "#" * heading_level
    sub_hashes = "#" * min(heading_level + 1, 6)
    lines: list[str] = [f"{hashes} `{cls.name}`"]

    labels = [
        lbl
        for lbl in sorted(cls.labels)
        if lbl in {"pydantic-model", "dataclass", "abstract"}
    ]
    if labels:
        badge = " · ".join(f"`{lbl}`" for lbl in labels)
        lines.append(badge)

    lines.append(f"```python\n{format_class_header(cls)}\n```")

    doc = render_docstring(cls)
    if doc:
        lines.append(doc)

    own_attrs: list[Attribute] = []
    own_methods: list[Function] = []
    for name, member in cls.members.items():
        if name.startswith("_") or name in IGNORED_CLASS_ATTRS:
            continue
        if isinstance(member, Alias):
            continue
        if isinstance(member, Attribute):
            own_attrs.append(member)
        elif isinstance(member, Function):
            own_methods.append(member)

    if own_attrs:
        table_title = "Fields" if "pydantic-model" in cls.labels else "Attributes"
        lines.append(render_attribute_table(own_attrs, table_title))

    for method in own_methods:
        lines.append(f"{sub_hashes} `{method.name}`")
        lines.append(
            f"```python\n{format_function_signature(method, is_method=True)}\n```"
        )
        mdoc = render_docstring(method)
        if mdoc:
            lines.append(mdoc)

    return "\n\n".join(lines)


def render_function(func: Function, heading_level: int = 3) -> str:
    """Render a standalone function."""
    hashes = "#" * heading_level
    lines = [
        f"{hashes} `{func.name}`",
        f"```python\n{format_function_signature(func)}\n```",
    ]
    doc = render_docstring(func)
    if doc:
        lines.append(doc)
    return "\n\n".join(lines)


def render_module(
    mod: Module,
    selected_members: tuple[str, ...] = (),
    *,
    display_path: str | None = None,
) -> str:
    """Render one Python module (or a selected subset of its public members)."""
    lines: list[str] = [f"## `{display_path or mod.path}`"]
    doc = render_docstring(mod)
    if doc:
        lines.append(doc)

    classes: list[Class] = []
    functions: list[Function] = []
    attrs: list[Attribute] = []

    if selected_members:
        items = [
            (name, mod.members[name])
            for name in selected_members
            if name in mod.members
        ]
    else:
        items = [
            (name, member)
            for name, member in mod.members.items()
            if not name.startswith("_") and not isinstance(member, Alias)
        ]

    for _name, member in items:
        target: Object | Alias = member
        if isinstance(target, Alias):
            target = target.final_target
        if isinstance(target, Class):
            classes.append(target)
        elif isinstance(target, Function):
            functions.append(target)
        elif isinstance(target, Attribute):
            attrs.append(target)

    if attrs:
        lines.append(render_attribute_table(attrs, "Module Constants & Attributes"))
    for cls in classes:
        lines.append(render_class(cls, heading_level=3))
    for func in functions:
        lines.append(render_function(func, heading_level=3))

    return "\n\n".join(lines)


def resolve_object(
    packages: dict[str, Module],
    dotted_path: str,
    *,
    search_paths: Sequence[Path],
    extensions: Extensions,
) -> Object:
    """Resolve a dotted module or member path, supporting PEP 420 namespace subpackages."""
    if dotted_path in packages:
        return packages[dotted_path]
    parts = dotted_path.split(".")
    if parts[0] in packages:
        current: Object | Alias = packages[parts[0]]
        try:
            for part in parts[1:]:
                current = current[part]
            resolved = current.final_target if isinstance(current, Alias) else current
            if not isinstance(resolved, Object):
                raise TypeError(
                    f"Expected Griffe Object for {dotted_path!r}, got {type(resolved).__name__}"
                )
            return resolved
        except KeyError:
            pass
    for root_dir in search_paths:
        module_file = root_dir.joinpath(*parts).with_suffix(".py")
        if module_file.is_file():
            loaded = griffe.load(
                parts[-1],
                search_paths=[module_file.parent],
                extensions=extensions,
                allow_inspection=False,
            )
            if isinstance(loaded, Alias):
                return loaded.final_target
            if isinstance(loaded, Module):
                packages[dotted_path] = loaded
            return loaded
    raise KeyError(f"Could not resolve Griffe target {dotted_path!r}")


def render_page(
    spec: ApiPageSpec,
    packages: dict[str, Module],
    *,
    search_paths: Sequence[Path],
    extensions: Extensions,
) -> str:
    """Render a complete Starlight Markdown page from its spec."""
    sections: list[str] = [
        "---",
        f"title: {yaml_quote(spec.title)}",
        f"description: {yaml_quote(spec.description)}",
        "---",
        "",
        "<!-- Generated by docs/scripts/generate_api.py — do not edit by hand. -->",
    ]
    if spec.intro:
        sections.extend(["", spec.intro])

    if spec.children:
        rows = [
            f"| [{label}]({href}) | {summary} |"
            for label, href, summary in spec.children
        ]
        sections.extend(
            [
                "",
                "## Modules",
                "",
                "| Page | Contents |",
                "|---|---|",
                *rows,
            ]
        )

    for target in spec.targets:
        obj = resolve_object(
            packages,
            target.path,
            search_paths=search_paths,
            extensions=extensions,
        )
        sections.append("")
        if isinstance(obj, Module):
            sections.append(
                render_module(obj, target.members, display_path=target.path)
            )
        elif isinstance(obj, Class):
            sections.append(render_class(obj, heading_level=2))
        elif isinstance(obj, Function):
            sections.append(render_function(obj, heading_level=2))
        elif isinstance(obj, Attribute):
            sections.append(render_attribute_table([obj], obj.path))

    return "\n".join(sections).rstrip() + "\n"


def load_packages() -> tuple[dict[str, Module], list[Path], Extensions]:
    """Load the three repository packages statically via Griffe."""
    extensions = griffe.load_extensions({"griffe_pydantic": {"schema": False}})
    search_paths = [REPO_ROOT, REPO_ROOT / "cli", REPO_ROOT / "protocol"]
    packages: dict[str, Module] = {}
    for root in ("octomate", "tentacles", "octomate_protocol", "octomate_cli"):
        loaded = griffe.load(
            root,
            search_paths=search_paths,
            extensions=extensions,
            allow_inspection=False,
        )
        if not isinstance(loaded, Module):
            raise TypeError(
                f"Expected Module for {root!r}, got {type(loaded).__name__}"
            )
        packages[root] = loaded
    return packages, search_paths, extensions


def main(argv: Sequence[str] | None = None) -> int:
    """Generate or verify all static Python API reference pages."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify generated API pages match disk without writing changes.",
    )
    args = parser.parse_args(argv)

    packages, search_paths, extensions = load_packages()
    stale: list[Path] = []
    written = 0

    for spec in API_PAGES:
        content = render_page(
            spec,
            packages,
            search_paths=search_paths,
            extensions=extensions,
        )
        dest = API_OUT_DIR / spec.rel_path
        existing = dest.read_text(encoding="utf-8") if dest.exists() else None
        if existing == content:
            continue
        if args.check:
            stale.append(dest)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            written += 1

    if args.check:
        if stale:
            print(f"{len(stale)} API reference page(s) out of date:", file=sys.stderr)
            for path in stale:
                print(f"  - {path.relative_to(REPO_ROOT)}", file=sys.stderr)
            return 1
        print(f"All {len(API_PAGES)} API reference pages are up to date.")
        return 0

    print(f"Generated {len(API_PAGES)} API reference pages ({written} updated).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
