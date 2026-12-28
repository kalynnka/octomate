"""The Octomate host: the FastAPI application that owns the managers, tentacles
and routers, plus the console log styling it dispatches to each tentacle."""

from __future__ import annotations

import asyncio
import colorsys
import logging
import re
import zlib
from collections.abc import AsyncGenerator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from functools import cached_property, lru_cache, partial
from itertools import count
from typing import Any, TypedDict, TypeVar

import httpx2
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import iter_route_contexts
from fastmcp.server.http import StarletteWithLifespan
from pydantic import SecretStr
from rich.color import Color
from rich.style import Style
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Receive, Scope, Send

from octomate.config.base import OctomateConfig
from octomate.managers.artifacts import ArtifactManager
from octomate.managers.auth import AuthManager
from octomate.managers.commands import CommandManager
from octomate.managers.conversation import ConversationManager
from octomate.managers.deferred import DeferredActionManager
from octomate.managers.files import FileManager
from octomate.managers.gateway import GatewayManager
from octomate.managers.habitat import HabitatManager
from octomate.managers.invocation import InvocationManager
from octomate.managers.mcp import McpManager
from octomate.managers.oauth import OAuthManager
from octomate.managers.project import ProjectManager
from octomate.managers.skills import SkillManager
from octomate.managers.storages import HostStorageManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.managers.volumes import VolumeManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.mcp.artifacts import ArtifactMcpMiddleware
from octomate.mcp.base import KnownBearers
from octomate.mcp.dependencies import resolve_session
from octomate.mcp.server import OCTOMATE_MCP_PATH, OCTOMATE_SERVER_NAME, octomate_mcp
from octomate.nerve import AgentTopic, Nerves
from octomate.providers import ProviderRegistry
from octomate.reflex import ActiveReflex
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.mcp import OAuthMcp
from octomate.schemas.oauth import DirectHttpOAuthCallbackTransport
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import ProfileInfo, User
from octomate.signals import AsleepSignal
from octomate.tentacles.agent import AgentTentacle
from octomate.tentacles.base import Tentacle
from octomate.tentacles.channel import ChannelTentacle
from octomate.tentacles.mcp import McpTentacle

TentacleT = TypeVar("TentacleT", bound=Tentacle)
logger = logging.getLogger(__name__)

# Backstop for a tentacle whose startup hangs (a WebSocket connect that never
# completes, an unbounded probe). Past this, the host gives up on that tentacle
# and serves the rest rather than never finishing startup.
TENTACLE_START_TIMEOUT = 30.0

GOLDEN_RATIO_CONJUGATE = 0.618033988749895
NAMED_ROUTE_GROUP = re.compile(r"\(\?P<[^>]+>")


def log_styles() -> Iterator[Style]:
    """Distinct, evenly-spread console colors, one per tentacle that claims none of
    its own — golden-ratio hue stepping keeps successive ones far apart on the
    color wheel without a fixed palette."""
    for index in count():
        hue = (index * GOLDEN_RATIO_CONJUGATE) % 1.0
        red, green, blue = colorsys.hsv_to_rgb(hue, 0.6, 1.0)
        yield Style(color=Color.from_rgb(red * 255, green * 255, blue * 255), bold=True)


def short_log_name(name: str) -> str:
    """Chop a logger to its module so tags stay one word: our package prefix
    trims to the subsystem (`octomate.reflex.graph` -> `reflex`,
    `octomate.tentacles.feelers.output` -> `feelers`), and a library logger to
    its top-level module (`mcp.client.streamable_http` -> `mcp`; this also
    folds uvicorn's confusingly-named `uvicorn.error` into `uvicorn`)."""
    for prefix in ("octomate.tentacles.", "tentacles.", "octomate."):
        if name.startswith(prefix):
            return name[len(prefix) :].split(".")[0]
    return name.split(".")[0]


# Shared subsystems front no tentacle, so they have neither a brand to claim nor a
# connection index to step the wheel with. The host's own voice and the plumbing every
# channel shares — the channel component and the feelers — take a neutral color here,
# so they read as the structure around the tentacles rather than as another hue
# competing with them.
SHARED_LOG_STYLES: dict[str, Style] = {
    "main": Style(color="bright_white", bold=True),
    "channel": Style(color="grey62", bold=True),
    "feelers": Style(color="grey62", bold=True),
}


@lru_cache(maxsize=256)
def muted_log_style(tag: str) -> Style:
    """A stable, muted hue per library tag — hashed rather than dispatched, so
    `httpx` wears the same color every run without claiming a connection index.
    The golden-ratio step spreads the hashes over the wheel (a plain modulo let
    `httpx` and `uvicorn.access` land one degree apart). Low saturation, no
    bold: libraries stay beneath the tentacles' saturated identity colors."""
    hue = (zlib.crc32(tag.encode()) * GOLDEN_RATIO_CONJUGATE) % 1.0
    red, green, blue = colorsys.hsv_to_rgb(hue, 0.35, 0.85)
    return Style(color=Color.from_rgb(red * 255, green * 255, blue * 255))


class Managers(TypedDict):
    nerves: Nerves
    commands: CommandManager
    providers: ProviderRegistry
    invocations: InvocationManager
    habitats: dict[str, HabitatManager]
    projects: ProjectManager
    threads: ThreadManager
    files: FileManager
    conversations: ConversationManager
    deferred_actions: DeferredActionManager
    workspaces: WorkspaceManager
    volumes: VolumeManager
    users: UserManager
    auth: AuthManager | None
    oauth: OAuthManager
    bearers: KnownBearers
    mcp: McpManager
    gateway: GatewayManager
    skills: SkillManager
    artifacts: ArtifactManager


@dataclass(eq=False)
class Octomate(FastAPI):
    """Application host for shared services, tentacles, and routers."""

    title: str = field(default="Octomate", kw_only=True)
    # The deployment config the host was built from. What a tentacle reads for
    # serving facts the app object itself does not model — above all the uvicorn
    # bind port, which only the config knows.
    config: OctomateConfig = field(default_factory=OctomateConfig)
    oauth_encryption_key: SecretStr | None = field(default=None, repr=False)

    http_client: httpx2.AsyncClient = field(init=False)
    providers: ProviderRegistry = field(init=False, repr=False)
    auth: AuthManager | None = field(init=False)
    oauth: OAuthManager = field(init=False)
    mcp: McpManager = field(init=False)
    artifacts: ArtifactManager = field(init=False)
    users: UserManager = field(init=False)
    invocations: InvocationManager = field(init=False)
    files: FileManager = field(init=False)
    skills: SkillManager = field(init=False)

    # Scoped API tokens, shared by MCP verification and hook guards.
    bearers: KnownBearers = field(init=False)

    threads: ThreadManager = field(init=False)
    conversations: ConversationManager = field(init=False)
    commands: CommandManager = field(init=False)
    deferred_actions: DeferredActionManager = field(init=False)
    gateway: GatewayManager = field(default_factory=GatewayManager)
    volumes: VolumeManager = field(init=False)
    projects: ProjectManager = field(init=False)
    workspaces: WorkspaceManager = field(init=False)
    nerves: Nerves = field(default_factory=Nerves)
    habitats: dict[str, HabitatManager] = field(init=False)

    # Every connected tentacle by id, in connection order — the one registry. A
    # tentacle composes its roles (a channel that is also an MCP tentacle), so
    # the typed views below are readings of this dict, taken fresh each time: a
    # router builder reads `channels` while `connect` is still mounting.
    tentacles: dict[str, Tentacle] = field(default_factory=dict)
    # Accepted reflexes by the thread that receives follow-ups and stop requests.
    # TODO: Move admission, executor ownership and accepted stop intent to shared
    # coordination before supporting core replicas or independent agent workers.
    # Only this core has the full active-reflex map; interrupt routing and handoff
    # currently rely on its process-local state and single event loop.
    active_reflexes: dict[ThreadKey, ActiveReflex] = field(
        default_factory=dict, init=False
    )
    # The next console color for a tentacle with no brand of its own.
    log_styles: Iterator[Style] = field(
        default_factory=log_styles, init=False, repr=False
    )

    def interrupt_thread(self, thread: ThreadKey) -> bool:
        """Request the active executor to stop; return false for an idle thread."""
        # TODO: Move admission, executor ownership and accepted stop intent to shared
        # coordination before supporting core replicas or independent agent workers.
        # Only this core has the full active-reflex map; interrupt routing and handoff
        # currently rely on its process-local state and single event loop.
        active = self.active_reflexes.get(thread)
        if active is None:
            return False
        if not active.interrupt_requested:
            self.nerves.signals.dispatch(
                AgentTopic(active.agent_id), AsleepSignal(thread=thread)
            )
            active.interrupt_requested = True
        return True

    def __post_init__(self) -> None:
        super().__init__(
            title=self.title,
            docs_url="/docs",
            redoc_url=None,
            lifespan=self.lifespan,
        )
        self.http_client = httpx2.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=15
        )
        self.providers = ProviderRegistry(self.config.providers)
        self.users = UserManager(
            authorization_base_uri=(
                self.config.oauth.callback_base_uri
                if self.config.auth is not None
                else None
            ),
            authorization_lifetime=self.config.oauth.authorization_lifetime,
        )
        self.oauth = OAuthManager(
            users=self.users,
            encryption_key=self.oauth_encryption_key,
            callback_base_uri=self.config.oauth.callback_base_uri,
            authorization_lifetime=self.config.oauth.authorization_lifetime,
            client_metadata_url=self.config.oauth.client_metadata_url,
            token_refresh_leeway=self.config.oauth.token_refresh_leeway,
        )
        self.mcp = McpManager(
            users=self.users,
            cipher=self.oauth.cipher,
            oauth=self.oauth,
        )
        self.volumes = VolumeManager(
            host_storage=HostStorageManager(),
            tentacles=self.tentacles,
        )
        self.projects = ProjectManager(volumes=self.volumes)
        self.workspaces = WorkspaceManager(projects=self.projects, volumes=self.volumes)
        self.files = FileManager(
            config=self.config.files,
            attachments=self.config.attachments,
        )
        self.conversations = ConversationManager(files=self.files)
        self.threads = ThreadManager(
            users=self.users,
            files=self.files,
            projects=self.projects,
            nerve=self.nerves.events,
        )
        self.skills = SkillManager(files=self.files, http_client=self.http_client)
        self.habitats = {
            name: HabitatManager(
                config,
                self.nerves.events,
                self.workspaces,
                volumes=self.volumes,
                name=name,
            )
            for name, config in self.config.habitats.items()
        }
        self.invocations = InvocationManager(
            users=self.users,
            conversations=self.conversations,
            habitats=self.habitats,
            providers=self.providers,
        )
        self.deferred_actions = DeferredActionManager(nerve=self.nerves.events)
        self.commands = CommandManager(
            invocations=self.invocations,
            tentacles=self.tentacles,
            users=self.users,
            conversations=self.conversations,
            threads=self.threads,
            workspaces=self.workspaces,
            gateway=self.gateway,
        )
        self.auth = (
            AuthManager(self.config.auth) if self.config.auth is not None else None
        )
        self.bearers = KnownBearers(self.auth, users=self.users)
        self.artifacts = ArtifactManager(
            config=self.config.artifacts,
            mcp=self.mcp,
            threads=self.threads,
            files=self.files,
        )

        @self.exception_handler(RequestValidationError)
        async def validation_error(
            request: Request, error: RequestValidationError
        ) -> JSONResponse:
            # FastAPI's default includes raw rejected inputs, including passwords.
            return JSONResponse(
                status_code=422,
                content={
                    "detail": [
                        {"loc": item["loc"], "msg": item["msg"], "type": item["type"]}
                        for item in error.errors()
                    ]
                },
            )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with sqlalchemy_materia():
            await super().__call__(scope, receive, send)

    @cached_property
    def managers(self) -> Managers:
        return Managers(
            nerves=self.nerves,
            commands=self.commands,
            providers=self.providers,
            invocations=self.invocations,
            habitats=self.habitats,
            projects=self.projects,
            threads=self.threads,
            files=self.files,
            conversations=self.conversations,
            deferred_actions=self.deferred_actions,
            workspaces=self.workspaces,
            volumes=self.volumes,
            users=self.users,
            auth=self.auth,
            oauth=self.oauth,
            bearers=self.bearers,
            mcp=self.mcp,
            gateway=self.gateway,
            skills=self.skills,
            artifacts=self.artifacts,
        )

    @property
    def agents(self) -> dict[str, AgentTentacle[Any, Any]]:
        """The tentacles that run turns, by id."""
        return {
            id: tentacle
            for id, tentacle in self.tentacles.items()
            if isinstance(tentacle, AgentTentacle)
        }

    @property
    def channels(self) -> dict[str, ChannelTentacle[Any, Any]]:
        """The tentacles that front a platform, by id."""
        return {
            id: tentacle
            for id, tentacle in self.tentacles.items()
            if isinstance(tentacle, ChannelTentacle)
        }

    async def profile(self, user: User) -> ProfileInfo:
        return ProfileInfo(
            user=user,
            profiles=list(user.profiles),
            mcps=[
                await self.mcp.summary(user, mcp)
                for mcp in await self.mcp.list(user_id=user.id, mcp_type=OAuthMcp)
            ],
        )

    def connect(self, tentacle: TentacleT) -> TentacleT:
        if tentacle.id in self.tentacles:
            raise ValueError(f"tentacle {tentacle.id!r} already connected")
        if isinstance(tentacle, AgentTentacle):
            if tentacle.octomate is not self:
                if tentacle.catalog.models:
                    self.providers.register_models(tentacle.id, tentacle.catalog)
                for name, manager in self.managers.items():
                    setattr(tentacle, name, manager)
            self.invocations.register(tentacle)
        tentacle.octomate = self
        if isinstance(tentacle, AgentTentacle | ChannelTentacle):
            tentacle.nerves = self.nerves
        tentacle.log_color = tentacle.brand_color or next(self.log_styles)
        self.tentacles[tentacle.id] = tentacle
        if isinstance(tentacle, McpTentacle):
            self.mcp.tentacles[tentacle.id] = tentacle
        # Mount the tentacle's HTTP surface now that it is bound and registered — a
        # router builder like the Vercel one looks itself up in `self.channels`.
        routers = tentacle.routers()
        existing = {
            (method, NAMED_ROUTE_GROUP.sub("(", ctx.path_regex.pattern)): ctx.path
            for ctx in iter_route_contexts(self.routes)
            for method in (
                sorted(ctx.methods)
                if ctx.methods
                else ["WS"]
                if isinstance(ctx.route, WebSocketRoute)
                else ()
            )
        }
        incoming = [
            (method, NAMED_ROUTE_GROUP.sub("(", ctx.path_regex.pattern), ctx.path)
            for router in routers
            for ctx in iter_route_contexts(router.routes)
            for method in (
                sorted(ctx.methods)
                if ctx.methods
                else ["WS"]
                if isinstance(ctx.route, WebSocketRoute)
                else ()
            )
        ]
        for method, pattern, path in incoming:
            if (conflict := existing.get((method, pattern))) is not None:
                self.tentacles.pop(tentacle.id, None)
                if isinstance(tentacle, McpTentacle):
                    self.mcp.tentacles.pop(tentacle.id, None)
                if isinstance(tentacle, AgentTentacle):
                    self.users.defaults["agents"].pop(tentacle.id, None)
                raise ValueError(
                    f"Tentacle {tentacle.id!r} route {method} {path} "
                    f"conflicts with existing {method} {conflict}"
                )
            existing[(method, pattern)] = path
        for router in routers:
            self.include_router(router)
        return tentacle

    def log_tag(self, logger_name: str) -> tuple[str, Style | None]:
        """A short display tag for a logger plus its color: the owning tentacle's
        id and dispatched color; a neutral style for the host's own subsystems;
        a stable muted hue for everything else, so every module is tellable at
        a glance."""
        for tentacle in self.tentacles.values():
            if any(
                logger_name == prefix or logger_name.startswith(f"{prefix}.")
                for prefix in tentacle.log_names
            ):
                return tentacle.id, tentacle.log_color
        tag = short_log_name(logger_name)
        return tag, SHARED_LOG_STYLES.get(tag) or muted_log_style(tag)

    @asynccontextmanager
    async def lifespan(self, app: FastAPI) -> AsyncGenerator[dict[str, Octomate]]:
        await self.providers.discover_host_providers(self.agents)
        with sqlalchemy_materia():
            # A live request's waiter died with the last process, so a reply to
            # one still pending would be lost: it is refused as expired instead.
            await self.deferred_actions.expire_live()
            async with (
                self.mcp.http_transport,
                self.http_client,
                # Starlette runs no lifespan for a mounted app, and the MCP
                # transport's task group lives in that lifespan; the endpoint
                # answers only inside it. Outermost, so the server is up
                # before any tentacle starts and down after the last stops.
                self.fastmcp.lifespan(self.fastmcp),
            ):
                try:
                    yield {"octomate": self}
                finally:
                    results = await asyncio.gather(
                        *(manager.close() for manager in self.habitats.values()),
                        return_exceptions=True,
                    )
                    for result in results:
                        if isinstance(result, BaseException):
                            raise result

    @asynccontextmanager
    async def run_tentacles(self) -> AsyncGenerator[None]:
        """Run integrations while the host API is accepting their callbacks."""
        with sqlalchemy_materia():
            # Stop channels before agents so nothing ingests into closed sessions.
            async with (
                AsyncExitStack() as outer_stack,
                AsyncExitStack() as channel_stack,
            ):

                async def start(stack: AsyncExitStack, tentacle: Tentacle) -> None:
                    # One failed or hung integration must not stall the others.
                    try:
                        await asyncio.wait_for(
                            stack.enter_async_context(tentacle),
                            timeout=TENTACLE_START_TIMEOUT,
                        )
                        if isinstance(tentacle, AgentTentacle):
                            # CLI catalogs become available only after entering the agent.
                            self.invocations.register(tentacle)
                    except Exception:
                        logger.exception(
                            "Tentacle %s failed to start; serving without it",
                            tentacle.id,
                        )

                # Model discovery is required before a channel accepts a turn.
                await asyncio.gather(
                    *(
                        start(outer_stack, tentacle)
                        for tentacle in self.tentacles.values()
                        if not isinstance(tentacle, ChannelTentacle)
                    )
                )
                outer_stack.push_async_callback(self.commands.close)
                await asyncio.gather(
                    *(
                        start(channel_stack, tentacle)
                        for tentacle in self.tentacles.values()
                        if isinstance(tentacle, ChannelTentacle)
                    )
                )
                yield

    @cached_property
    def fastmcp(self) -> StarletteWithLifespan:
        # MCP owns its streaming HTTP requests and bearer enforcement. Its ASGI
        # endpoint shares a single lifespan with Octomate.
        octoate_mcp = octomate_mcp(
            partial(
                resolve_session,
                self.gateway,
                self.invocations,
                self.users,
                self.tentacles,
                self.threads,
                self.workspaces,
            ),
            self.threads,
            nerves=self.nerves,
            bearers=self.bearers,
            manager=self.mcp,
            conversations=self.conversations,
            skills=self.skills,
            artifacts=self.artifacts,
        )
        octoate_mcp.add_middleware(ArtifactMcpMiddleware(self.artifacts))
        return octoate_mcp.http_app(path=OCTOMATE_MCP_PATH, stateless_http=True)

    def build_middleware_stack(self) -> ASGIApp:
        # The router imports the dependency providers, which import Octomate.
        from octomate.artifacts import ArtifactSandbox, artifact_router
        from octomate.auth import auth_router
        from octomate.authorization import AuthorizationCors, discovery_router
        from octomate.authorization import router as authorization_router
        from octomate.commands import command_router
        from octomate.files import file_router
        from octomate.habitats import habitat_router
        from octomate.mcp.routes import mcp_router
        from octomate.oauth.design import design_router
        from octomate.oauth.routes import oauth_router
        from octomate.projects import project_router
        from octomate.skills.routes import skill_router
        from octomate.workspaces import workspace_router

        self.include_router(artifact_router)
        self.include_router(auth_router)
        authorization_enabled = (
            self.auth is not None and self.auth.config.oauth_issuer_url is not None
        )
        if authorization_enabled:
            self.include_router(authorization_router)
            self.include_router(discovery_router)
        self.include_router(command_router)
        self.include_router(
            file_router,
            max_body_size=self.files.attachments.max_http_body_size,
        )
        self.include_router(habitat_router)
        self.include_router(mcp_router)
        self.include_router(project_router)
        self.include_router(skill_router)
        self.include_router(workspace_router)
        # FastAPI builds this on first serving, after tentacles have registered.
        # The OAuth router is the project's own, not a tentacle's, and it is mounted
        # only when a registered connector actually points a browser at it — the two
        # routes are the deployment's public surface, and a deployment with no
        # authorization-code integration should not be serving them at all.
        callback_enabled = self.oauth.callback_base_uri is not None or any(
            isinstance(connector.callback_transport, DirectHttpOAuthCallbackTransport)
            for connector in self.oauth.connectors.values()
        )
        if callback_enabled:
            self.include_router(oauth_router)
        if authorization_enabled or callback_enabled:
            self.include_router(design_router)

        cors_origins = (
            self.auth.config.oauth_client_origins if self.auth is not None else []
        )
        mcp_app: ASGIApp = self.fastmcp
        if cors_origins:
            mcp_app = CORSMiddleware(
                mcp_app,
                allow_origins=cors_origins,
                allow_methods=["GET", "POST", "DELETE"],
                allow_headers=[
                    "Authorization",
                    "MCP-Protocol-Version",
                    "Mcp-Session-Id",
                    "X-Octomate-Artifact",
                    "Last-Event-ID",
                ],
                expose_headers=[
                    "WWW-Authenticate",
                    "Mcp-Session-Id",
                    "MCP-Protocol-Version",
                ],
            )
        self.router.routes.append(
            Route(
                OCTOMATE_MCP_PATH,
                mcp_app,
                methods=["GET", "POST", "DELETE", "OPTIONS"],
                name=OCTOMATE_SERVER_NAME,
                include_in_schema=False,
            )
        )

        mounted_paths: set[str] = set()
        for tentacle in self.tentacles.values():
            for path, subapp in tentacle.mounts().items():
                if path in mounted_paths:
                    continue
                self.mount(path, subapp, name=tentacle.id)
                mounted_paths.add(path)

        app = super().build_middleware_stack()
        if cors_origins:
            app = AuthorizationCors(
                app,
                allow_origins=cors_origins,
                allow_methods=["GET", "POST"],
                allow_headers=["MCP-Protocol-Version"],
            )
        return ArtifactSandbox(
            app,
            origin=self.config.artifacts.sandbox_origin,
        )
