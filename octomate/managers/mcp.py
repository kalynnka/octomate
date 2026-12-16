"""Per-user MCP installations, authorization and upstream operations."""

from __future__ import annotations

import asyncio
import builtins
import logging
from base64 import b64decode
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from typing import TYPE_CHECKING, Literal, overload

from cachetools import LRUCache
from fastmcp import Client
from fastmcp.apps.config import UI_EXTENSION_ID, UI_MIME_TYPE
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.providers.proxy import ProxyClient, ProxyProvider
from fastmcp.tools import Tool as FastMcpTool
from mcp.client.extension import advertise
from mcp.shared._httpx_utils import McpHttpClientFactory
from mcp.types import CallToolResult, TextResourceContents, Tool
from pydantic import UUID7, JsonValue
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.events import ArtifactAvailableEvent
from octomate.managers.base import Locks, Manager
from octomate.managers.gateway import OctomateSession
from octomate.managers.oauth import NoPendingAuthorization, OAuthLockKey, OAuthManager
from octomate.managers.user import UserManager
from octomate.mcp.discovery import (
    CachedDiscoveryTransport,
    DiscoveryKey,
    DiscoveryProfile,
)
from octomate.mcp.transport import PublicMcpTransport, mcp_http_client
from octomate.oauth.base import McpBearerAuth
from octomate.oauth.flows import DeviceAuthorizationFlow
from octomate.schemas.artifacts import InstalledMcpAppSource, McpAppArtifact
from octomate.schemas.mcp import (
    BearerAuth,
    BearerMcp,
    Mcp,
    McpAppInvocation,
    McpAppResource,
    McpAppResultMeta,
    McpAppToolMeta,
    McpAuthorizationResult,
    McpAuthorizationStatus,
    McpBrowserAuthorizationPending,
    McpCatalog,
    McpCatalogRefreshFailure,
    McpCatalogRefreshResult,
    McpCatalogRefreshSuccess,
    McpCatalogSnapshot,
    McpCatalogStatus,
    McpCatalogSummary,
    McpDeviceAuthorizationPending,
    McpInstallRequest,
    McpNamespaceUpdate,
    McpOAuthSummary,
    McpServerSummary,
    McpTentacleInfo,
    NativeAppCall,
    NoAuth,
    NoAuthMcp,
    OAuth,
    OAuthMcp,
)
from octomate.schemas.oauth import (
    OAuthCipher,
    OAuthOperation,
    OAuthPending,
    OAuthStartResult,
)
from octomate.schemas.user import User, UserProfile
from octomate.tentacles.lark import LarkTentacle
from octomate.tentacles.lark.oauth import LarkMcpBearerAuth
from octomate.types.oauth import OAuthFlowKind

if TYPE_CHECKING:
    from octomate.tentacles.mcp import McpTentacle

logger = logging.getLogger(__name__)


class McpUnavailable(LookupError):
    """The MCP instance or tentacle named is unknown, not the caller's, or not
    serving."""

    def __init__(self) -> None:
        super().__init__("MCP instance unavailable")


class McpCatalogChanged(RuntimeError):
    """Discovery completed after its installation or catalog state changed."""

    def __init__(self) -> None:
        super().__init__("MCP catalog changed during refresh; refresh again")


class CoalescingProxyProvider(ProxyProvider):
    """Reuse fresh tool definitions and share overlapping cache refreshes."""

    def __init__(
        self,
        client_factory: Callable[[], Awaitable[ProxyClient[StreamableHttpTransport]]],
        *,
        key: DiscoveryKey,
    ) -> None:
        super().__init__(client_factory)
        self.key: DiscoveryKey = key
        self.discovery: asyncio.Task[Sequence[FastMcpTool]] | None = None
        self.discovery_waiters: int = 0

    async def _list_tools(self) -> Sequence[FastMcpTool]:
        if self._tools_cache is not None and self._tools_cache.is_fresh(
            self._cache_ttl
        ):
            return self._tools_cache.items
        if self.discovery is None:
            self.discovery = asyncio.create_task(super()._list_tools())
        task = self.discovery
        self.discovery_waiters += 1
        try:
            return await asyncio.shield(task)
        finally:
            self.discovery_waiters -= 1
            if self.discovery_waiters == 0:
                self.discovery = None
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


class McpManager(Manager, Locks[UUID7]):
    """A user's MCP installations: install, enable, authorize and remove them, and
    authorize their upstream operations.

    Connections and discovery are isolated by protocol mode and UI capability.
    """

    def __init__(
        self,
        users: UserManager,
        cipher: OAuthCipher | None,
        *,
        httpx_client_factory: McpHttpClientFactory | None = None,
        oauth: OAuthManager | None = None,
    ) -> None:
        self.users: UserManager = users
        self.cipher: OAuthCipher | None = cipher
        self.http_transport: PublicMcpTransport = PublicMcpTransport()
        self.httpx_client_factory: McpHttpClientFactory = (
            httpx_client_factory
            if httpx_client_factory is not None
            else partial(mcp_http_client, transport=self.http_transport)
        )
        self.tentacles: dict[str, McpTentacle] = {}
        self.oauth = oauth
        self.providers: dict[
            tuple[UUID7, Literal["auto", "legacy"], bool], CoalescingProxyProvider
        ] = {}
        self.profiles: LRUCache[DiscoveryKey, DiscoveryProfile] = LRUCache(maxsize=256)

    def available(self) -> builtins.list[McpTentacleInfo]:
        return [
            tentacle.info for tentacle in self.tentacles.values() if tentacle.serving
        ]

    def invalidate_profiles(self, mcp_id: UUID7) -> None:
        for key in [key for key in self.profiles if key.installation_id == mcp_id]:
            del self.profiles[key]

    async def install(self, user_id: UUID7, request: McpInstallRequest) -> Mcp:
        mcp_id = uuid7()
        namespace = request.namespace
        instance: Mcp
        tentacle_id = request.tentacle_id
        auth = request.auth or NoAuth()
        instructions = ""
        if tentacle_id is not None:
            tentacle = self.tentacles.get(tentacle_id)
            if tentacle is None or not tentacle.serving:
                raise McpUnavailable
            if tentacle.upstream != str(request.url):
                raise ValueError("MCP URL must match the tentacle")
            instructions = tentacle.instructions
            if tentacle.auth_kind == "bearer":
                if tentacle.token is None:
                    raise ValueError("Bearer MCPs require a token")
                auth = BearerAuth(token=tentacle.token)
            elif tentacle.auth_kind == "oauth":
                auth = OAuth()
        match auth:
            case BearerAuth():
                if self.cipher is None:
                    raise ValueError(
                        "Configure oauth.encryption_key before installing bearer MCPs"
                    )
                instance = BearerMcp(
                    id=mcp_id,
                    user_id=user_id,
                    name=request.name,
                    namespace=namespace,
                    url=str(request.url),
                    instructions=instructions,
                    tentacle_id=tentacle_id,
                    encrypted_token=self.cipher.encrypt(
                        auth.token.get_secret_value(),
                        context=f"mcp:{user_id}:{mcp_id}",
                    ),
                )
            case OAuth():
                if self.cipher is None or self.oauth is None:
                    raise ValueError(
                        "Configure oauth.encryption_key before installing OAuth MCPs"
                    )
                if tentacle_id is not None:
                    connector = self.oauth.connector(tentacle_id)
                    if connector.mcp_url is None or str(connector.mcp_url) != str(
                        request.url
                    ):
                        raise ValueError(
                            "MCP URL must match the configured OAuth tentacle"
                        )
                elif self.oauth.callback_base_uri is None:
                    raise ValueError(
                        "Configure oauth.callback_base_uri before installing dynamic OAuth MCPs"
                    )
                instance = OAuthMcp(
                    id=mcp_id,
                    user_id=user_id,
                    name=request.name,
                    namespace=namespace,
                    url=str(request.url),
                    instructions=instructions,
                    tentacle_id=tentacle_id,
                )
            case NoAuth():
                instance = NoAuthMcp(
                    id=mcp_id,
                    user_id=user_id,
                    name=request.name,
                    namespace=namespace,
                    url=str(request.url),
                    instructions=instructions,
                    tentacle_id=tentacle_id,
                )
        async with async_session() as session:
            session.add(instance)
            try:
                await session.commit()
            except IntegrityError as error:
                await session.rollback()
                duplicate = await session.one_or_none(
                    Mcp,
                    expressions=[
                        Mcp["user_id"] == user_id,
                        Mcp["namespace"] == namespace,
                    ],
                )
                if duplicate is None:
                    raise
                raise ValueError("MCP namespace is already installed") from error
        return instance

    @overload
    async def list[McpT: Mcp](
        self,
        user_id: UUID7,
        *,
        enabled: bool = False,
        mcp_type: type[McpT],
    ) -> builtins.list[McpT]: ...

    @overload
    async def list(
        self,
        user_id: UUID7,
        *,
        enabled: bool = False,
    ) -> builtins.list[Mcp]: ...

    async def list[McpT: Mcp](
        self,
        user_id: UUID7,
        *,
        enabled: bool = False,
        mcp_type: type[McpT] | type[Mcp] = Mcp,
    ) -> builtins.list[McpT] | builtins.list[Mcp]:
        expressions = [Mcp["user_id"] == user_id]
        if enabled:
            expressions.append(Mcp["enabled"].is_(True))
        async with async_session() as session:
            return list(
                await session.list(
                    mcp_type,
                    expressions=expressions,
                    limit=None,
                )
            )

    async def summary(self, user: User, mcp: Mcp) -> McpServerSummary:
        if mcp.user_id != user.id:
            raise McpUnavailable
        summary = mcp.summary
        if isinstance(mcp, OAuthMcp):
            authorization: McpAuthorizationResult = McpAuthorizationStatus(status=None)
            flows: list[OAuthFlowKind] = []
            if self.oauth is not None:
                authorization = await self.authorization_status(user, mcp)
                if mcp.tentacle_id is None:
                    if self.oauth.callback_base_uri is not None:
                        flows = ["authorization_code"]
                else:
                    connector = self.oauth.connectors.get(mcp.tentacle_id)
                    if connector is not None:
                        flows = [flow.kind for flow in connector.flows]
            summary.oauth = McpOAuthSummary(status=authorization.status, flows=flows)
        return summary

    async def update_namespace(
        self, user: User, mcp_id: UUID7, request: McpNamespaceUpdate
    ) -> Mcp:
        """Change local tool naming while retaining compatible upstream catalogs."""
        async with async_session() as session:
            instance = await session.get(Mcp, mcp_id, with_for_update=True)
            if instance is None or instance.user_id != user.id:
                raise McpUnavailable
            if instance.namespace == request.namespace:
                return instance
            duplicate = await session.one_or_none(
                Mcp,
                expressions=[
                    Mcp["user_id"] == user.id,
                    Mcp["namespace"] == request.namespace,
                ],
            )
            if duplicate is not None:
                raise ValueError("MCP namespace is already installed")
            try:
                previous_context = await self.catalog_context(user, instance)
            except McpUnavailable:
                previous_context = None
            catalogs = (
                await session.list(
                    McpCatalog,
                    expressions=[
                        McpCatalog["mcp_id"] == mcp_id,
                        McpCatalog["context_key"] == previous_context,
                    ],
                    limit=None,
                )
                if previous_context is not None
                else []
            )
            instance.namespace = request.namespace
            instance.updated_at = datetime.now(UTC)
            if catalogs:
                context = await self.catalog_context(user, instance)
                for catalog in catalogs:
                    catalog.context_key = context
            await session.commit()
            return instance

    async def enable(self, user_id: UUID7, mcp_id: UUID7) -> Mcp:
        async with self.lock(mcp_id):
            async with async_session() as session:
                instance = await session.one_or_none(
                    Mcp,
                    expressions=[
                        Mcp["id"] == mcp_id,
                        Mcp["user_id"] == user_id,
                    ],
                )
                if instance is None:
                    raise McpUnavailable
                instance.enabled = True
                instance.updated_at = datetime.now(UTC)
                await session.commit()
            return instance

    async def disable(self, user_id: UUID7, mcp_id: UUID7) -> Mcp:
        async with self.lock(mcp_id):
            async with async_session() as session:
                instance = await session.one_or_none(
                    Mcp,
                    expressions=[
                        Mcp["id"] == mcp_id,
                        Mcp["user_id"] == user_id,
                    ],
                )
                if instance is None:
                    raise McpUnavailable
                async with (
                    self.oauth.lock(
                        OAuthLockKey(
                            user_id=user_id,
                            mcp_id=mcp_id,
                            connector_id=instance.tentacle_id or "mcp",
                        )
                    )
                    if isinstance(instance, OAuthMcp) and self.oauth is not None
                    else nullcontext()
                ):
                    instance.enabled = False
                    instance.updated_at = datetime.now(UTC)
                    await session.commit()
            for key in [key for key in self.providers if key[0] == mcp_id]:
                del self.providers[key]
            self.invalidate_profiles(mcp_id)
            return instance

    async def uninstall(self, user_id: UUID7, mcp_id: UUID7) -> None:
        async with self.lock(mcp_id):
            async with async_session() as session:
                instance = await session.one_or_none(
                    Mcp,
                    expressions=[
                        Mcp["id"] == mcp_id,
                        Mcp["user_id"] == user_id,
                    ],
                )
                if instance is None:
                    raise McpUnavailable
                async with (
                    self.oauth.lock(
                        OAuthLockKey(
                            user_id=user_id,
                            mcp_id=mcp_id,
                            connector_id=instance.tentacle_id or "mcp",
                        )
                    )
                    if isinstance(instance, OAuthMcp) and self.oauth is not None
                    else nullcontext()
                ):
                    await session.delete(instance)
                    await session.commit()
            for key in [key for key in self.providers if key[0] == mcp_id]:
                del self.providers[key]
            self.invalidate_profiles(mcp_id)

    async def authorizable(
        self,
        user_id: UUID7,
        *,
        mcp_id: UUID7 | None = None,
        namespace: str | None = None,
    ) -> OAuthMcp:
        if mcp_id is None and namespace is None:
            raise ValueError("MCP ID or namespace is required")
        expressions = [
            OAuthMcp["user_id"] == user_id,
            OAuthMcp["enabled"].is_(True),
        ]
        if mcp_id is not None:
            expressions.append(OAuthMcp["id"] == mcp_id)
        if namespace is not None:
            expressions.append(OAuthMcp["namespace"] == namespace)
        async with async_session() as session:
            instance = await session.one_or_none(OAuthMcp, expressions=expressions)
        if instance is None:
            raise McpUnavailable
        return instance

    async def connect(
        self,
        user: User,
        mcp_id: UUID7,
        *,
        profile: UserProfile | None = None,
        flow: OAuthFlowKind | None = None,
    ) -> OAuthStartResult:
        if self.oauth is None:
            raise McpUnavailable
        instance = await self.authorizable(user_id=user.id, mcp_id=mcp_id)
        async with self.oauth.lock(
            OAuthLockKey(
                user_id=user.id,
                mcp_id=mcp_id,
                connector_id=instance.tentacle_id or "mcp",
            )
        ):
            return await self.oauth.start(
                user,
                instance.tentacle_id or "mcp",
                mcp_id=mcp_id,
                profile=profile,
                flow=flow,
            )

    async def pending_authorization(
        self, user: User, mcp_id: UUID7
    ) -> OAuthStartResult | None:
        if self.oauth is None:
            raise McpUnavailable
        mcp = await self.authorizable(user_id=user.id, mcp_id=mcp_id)
        return await self.oauth.pending_authorization(
            user, mcp.tentacle_id or "mcp", mcp_id=mcp_id
        )

    async def cancel_authorization(self, user: User, mcp_id: UUID7) -> None:
        if self.oauth is None:
            raise McpUnavailable
        mcp = await self.authorizable(user_id=user.id, mcp_id=mcp_id)
        connector_id = mcp.tentacle_id or "mcp"
        async with (
            self.oauth.lock(
                OAuthLockKey(user_id=user.id, mcp_id=mcp_id, connector_id=connector_id)
            ),
            async_session() as session,
        ):
            operations = await session.list(
                OAuthOperation,
                limit=None,
                expressions=[
                    OAuthOperation["user_id"] == user.id,
                    OAuthOperation["mcp_id"] == mcp_id,
                    OAuthOperation["connector_id"] == connector_id,
                    OAuthOperation["consumed_at"].is_(None),
                ],
            )
            now = datetime.now(UTC)
            for operation in operations:
                operation.consumed_at = now
            await session.commit()

    async def confirm(
        self,
        user: User,
        mcp_id: UUID7,
        *,
        profile: UserProfile | None = None,
    ) -> McpAuthorizationResult:
        if self.oauth is None:
            raise McpUnavailable
        instance = await self.authorizable(user_id=user.id, mcp_id=mcp_id)
        connector_id = instance.tentacle_id or "mcp"
        connector = await self.oauth.resolve_connector(
            connector_id, user_id=user.id, mcp_id=mcp_id
        )
        if any(isinstance(flow, DeviceAuthorizationFlow) for flow in connector.flows):
            try:
                result = await self.oauth.complete_latest(
                    user, connector_id, mcp_id=mcp_id, profile=profile
                )
            except NoPendingAuthorization:
                pass
            else:
                if isinstance(result, OAuthPending):
                    return McpDeviceAuthorizationPending(
                        retry_after_seconds=result.retry_after_seconds
                    )
        return await self.authorization_status(user, instance)

    async def authorization_status(
        self, user: User, mcp: OAuthMcp
    ) -> McpAuthorizationResult:
        if self.oauth is None or mcp.user_id != user.id:
            raise McpUnavailable
        connector_id = mcp.tentacle_id or "mcp"
        status = await self.oauth.connection_status(user, connector_id, mcp_id=mcp.id)
        if status != "active":
            async with async_session() as session:
                pending = await session.first(
                    OAuthOperation,
                    expressions=[
                        OAuthOperation["user_id"] == user.id,
                        OAuthOperation["mcp_id"] == mcp.id,
                        OAuthOperation["connector_id"] == connector_id,
                        OAuthOperation["consumed_at"].is_(None),
                        OAuthOperation["expires_at"] > datetime.now(UTC),
                    ],
                    order_bys=[OAuthOperation["id"].desc()],
                )
            if pending is not None:
                if pending.interval_seconds is not None:
                    return McpDeviceAuthorizationPending(
                        retry_after_seconds=pending.interval_seconds
                    )
                return McpBrowserAuthorizationPending()
        return McpAuthorizationStatus(status=status)

    async def resolve(
        self,
        scope: OctomateSession | User,
        namespace: str | None = None,
        *,
        mcp_id: UUID7 | None = None,
    ) -> tuple[User, Mcp]:
        """Resolve one enabled installation owned by the caller, by namespace or UUID.

        Historical invocations supply only their saved UUID. A reused namespace
        therefore cannot substitute a different installation.
        """
        if (namespace is None) == (mcp_id is None):
            raise ValueError("Supply exactly one MCP namespace or installation ID")
        if isinstance(scope, User):
            user = scope
        else:
            user = await scope.owner()
        async with async_session() as session:
            instance = await session.one_or_none(
                Mcp,
                expressions=[
                    Mcp["user_id"] == user.id,
                    Mcp["id"] == mcp_id
                    if mcp_id is not None
                    else Mcp["namespace"] == namespace,
                    Mcp["enabled"].is_(True),
                ],
            )
        if instance is None:
            raise McpUnavailable
        return user, instance

    async def catalog(
        self,
        scope: OctomateSession | User,
        namespace: str | None = None,
        *,
        mcp_id: UUID7 | None = None,
        mode: Literal["auto", "legacy"] = "auto",
        supports_mcp_apps: bool = False,
        refresh: bool = False,
    ) -> McpCatalogSnapshot:
        """Read a prepared catalog, discovering only when missing or explicitly refreshed.

        Every read checks current ownership and authorization. Discovery holds no
        database transaction, and publication rejects obsolete refresh results.
        """
        user, instance = await self.resolve(scope, namespace, mcp_id=mcp_id)
        context_key = await self.catalog_context(user, instance)
        state = await self.catalog_state(
            instance.id, context_key, mode=mode, supports_mcp_apps=supports_mcp_apps
        )
        if (
            not refresh
            and state.context_key == context_key
            and state.snapshot is not None
        ):
            return state.snapshot

        attempted_at = datetime.now(UTC)
        self.invalidate_profiles(instance.id)
        failure: Exception | None = None
        result: McpCatalogRefreshResult
        try:
            async with self.acquire(
                user, mcp_id=instance.id, mode=mode, supports_mcp_apps=supports_mcp_apps
            ) as client:
                capabilities = client.server_capabilities
                if capabilities is None:
                    raise RuntimeError(
                        "MCP discovery did not provide server capabilities"
                    )
                tools = (
                    await client.list_tools() if capabilities.tools is not None else []
                )
                resources = (
                    await client.list_resources()
                    if capabilities.resources is not None
                    else []
                )
                snapshot = McpCatalogSnapshot(
                    instructions="\n".join(
                        part
                        for part in (instance.instructions, client.instructions)
                        if part
                    ),
                    tools=tools,
                    resources=[
                        resource
                        for resource in resources
                        if resource.uri.startswith("ui://")
                    ],
                    refreshed_at=datetime.now(UTC),
                )
        except Exception as error:
            failure = error
            snapshot = None
            result = McpCatalogRefreshFailure(
                attempted_at=attempted_at,
                completed_at=datetime.now(UTC),
                error=f"Upstream catalog discovery failed ({type(error).__name__})",
            )
        else:
            result = McpCatalogRefreshSuccess(
                attempted_at=attempted_at, completed_at=snapshot.refreshed_at
            )
        published = await self.record_catalog_refresh(
            user,
            state,
            context_key,
            snapshot=snapshot,
            result=result,
        )
        if failure is not None and (refresh or published.snapshot is None):
            raise failure
        if published.snapshot is None:
            raise McpCatalogChanged
        return published.snapshot

    async def catalog_status(self, user: User, mcp_id: UUID7) -> McpCatalogSummary:
        """Read all discovery profiles without preparing them or contacting upstream."""
        _, instance = await self.resolve(user, mcp_id=mcp_id)
        try:
            context_key = await self.catalog_context(user, instance)
        except McpUnavailable:
            context_key = None
        async with async_session() as session:
            catalogs = await session.list(
                McpCatalog, expressions=[McpCatalog["mcp_id"] == mcp_id], limit=None
            )
        profiles = {(state.mode, state.supports_mcp_apps): state for state in catalogs}
        keys: set[tuple[Literal["auto", "legacy"], bool]] = {
            ("auto", False),
            ("legacy", False),
        }
        keys.update(profiles)
        statuses = []
        for mode, apps in sorted(keys):
            state = profiles.get((mode, apps))
            snapshot = state.snapshot if state is not None else None
            statuses.append(
                McpCatalogStatus(
                    mode=mode,
                    mcp_app=apps,
                    available=state is not None
                    and state.context_key == context_key
                    and snapshot is not None,
                    revision=snapshot.revision if snapshot is not None else None,
                    refreshed_at=snapshot.refreshed_at
                    if snapshot is not None
                    else None,
                    last_refresh=state.last_refresh if state is not None else None,
                )
            )
        return McpCatalogSummary(mcp_id=mcp_id, profiles=statuses)

    async def refresh_catalogs(self, user: User, mcp_id: UUID7) -> McpCatalogSummary:
        """Refresh default non-App profiles and any capability profiles already in use."""
        _, instance = await self.resolve(user, mcp_id=mcp_id)
        await self.catalog_context(user, instance)
        requested = await self.catalog_status(user, mcp_id)
        attempted_at = datetime.now(UTC)

        async def refresh_profile(profile: McpCatalogStatus) -> Exception | None:
            try:
                await self.catalog(
                    user,
                    mcp_id=mcp_id,
                    mode=profile.mode,
                    supports_mcp_apps=profile.mcp_app,
                    refresh=True,
                )
            except Exception as error:
                return error
            return None

        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(refresh_profile(profile))
                for profile in requested.profiles
            ]
        summary = await self.catalog_status(user, mcp_id)
        outcomes = {
            (status.mode, status.mcp_app): status for status in summary.profiles
        }
        for task, profile in zip(tasks, requested.profiles, strict=True):
            status = outcomes[(profile.mode, profile.mcp_app)]
            failure = task.result()
            recorded = status.last_refresh
            if failure is not None and (
                isinstance(failure, McpCatalogChanged)
                or not isinstance(recorded, McpCatalogRefreshFailure)
                or recorded.attempted_at < attempted_at
            ):
                raise failure
        return summary

    async def catalog_context(self, user: User, instance: Mcp) -> str:
        """Fingerprint catalog visibility without coupling it to token renewal."""
        authorization = ""
        if isinstance(instance, BearerMcp):
            if self.cipher is None:
                raise ValueError("MCP credential encryption is not configured")
            authorization = sha256(instance.encrypted_token).hexdigest()
        if isinstance(instance, OAuthMcp):
            if self.oauth is None:
                raise McpUnavailable
            connection = await self.oauth.connection(
                user, instance.tentacle_id or "mcp", mcp_id=instance.id
            )
            if connection is None or connection.status != "active":
                raise McpUnavailable
            authorization = repr(
                (connection.id, connection.subject, sorted(connection.scopes))
            )
        tentacle = self.tentacles.get(instance.tentacle_id or "")
        return sha256(
            repr(
                (
                    instance.id,
                    instance.updated_at,
                    instance.url,
                    instance.instructions,
                    instance.tentacle_id,
                    authorization,
                    tentacle.config.mcp_tools
                    if isinstance(tentacle, LarkTentacle)
                    else None,
                )
            ).encode()
        ).hexdigest()

    async def catalog_state(
        self,
        mcp_id: UUID7,
        context_key: str,
        *,
        mode: Literal["auto", "legacy"],
        supports_mcp_apps: bool,
    ) -> McpCatalog:
        """Create a profile once, accepting another pod's concurrent first insert."""
        expressions = [
            McpCatalog["mcp_id"] == mcp_id,
            McpCatalog["mode"] == mode,
            McpCatalog["supports_mcp_apps"] == supports_mcp_apps,
        ]
        async with async_session() as session:
            state = await session.one_or_none(McpCatalog, expressions=expressions)
            if state is not None:
                return state
            state = McpCatalog(
                mcp_id=mcp_id,
                mode=mode,
                supports_mcp_apps=supports_mcp_apps,
                context_key=context_key,
            )
            session.add(state)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                winner = await session.one_or_none(McpCatalog, expressions=expressions)
                if winner is None:
                    raise
                return winner
            return state

    async def record_catalog_refresh(
        self,
        user: User,
        previous: McpCatalog,
        context_key: str,
        *,
        snapshot: McpCatalogSnapshot | None,
        result: McpCatalogRefreshResult,
    ) -> McpCatalog:
        """Record an outcome atomically without overwriting a competing refresh."""
        _, instance = await self.resolve(user, mcp_id=previous.mcp_id)
        if await self.catalog_context(user, instance) != context_key:
            raise McpCatalogChanged
        async with async_session() as session:
            current = await session.get(McpCatalog, previous.id)
            if current is None:
                raise McpUnavailable
            if current.version != previous.version:
                if current.context_key != context_key:
                    raise McpCatalogChanged
                return current
            if current.context_key != context_key:
                current.snapshot = None
                current.context_key = context_key
            if snapshot is not None:
                current.snapshot = snapshot
            current.last_refresh = result
            try:
                await session.commit()
            except StaleDataError:
                await session.rollback()
            else:
                return current
        async with async_session() as session:
            winner = await session.get(McpCatalog, previous.id)
            if winner is None or winner.context_key != context_key:
                raise McpCatalogChanged
            return winner

    async def provide(
        self,
        scope: OctomateSession | User,
        instance: Mcp,
        *,
        mode: Literal["auto", "legacy"],
        supports_mcp_apps: bool = False,
    ) -> ProxyProvider:
        """Reuse native catalog metadata for an authorized installation and protocol.

        FastMCP expires metadata after its default TTL. Listings and lookups share
        that cache, isolated by installation revision and current authorization.
        """
        user, instance = await self.resolve(scope, mcp_id=instance.id)
        transport = await self.transport(
            user,
            mcp_id=instance.id,
            mode=mode,
            supports_mcp_apps=supports_mcp_apps,
            proxy=True,
        )
        key = (instance.id, mode, supports_mcp_apps)
        provider = self.providers.get(key)
        if provider is not None and provider.key == transport.key:
            return provider

        async def create_client() -> ProxyClient[StreamableHttpTransport]:
            transport = await self.transport(
                user,
                mcp_id=instance.id,
                mode=mode,
                supports_mcp_apps=supports_mcp_apps,
                proxy=True,
            )
            return ProxyClient(
                transport,
                mode=mode,
                forward_incoming_headers=False,
                extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": [UI_MIME_TYPE]})]
                if supports_mcp_apps
                else [],
            )

        provider = CoalescingProxyProvider(create_client, key=transport.key)
        self.providers[key] = provider
        return provider

    async def capture_app(
        self,
        scope: OctomateSession,
        user: User,
        instance: Mcp,
        tool: Tool,
        ui: McpAppToolMeta,
        arguments: dict[str, JsonValue],
        result: CallToolResult,
        *,
        native_call: NativeAppCall | None = None,
    ) -> CallToolResult:
        """Retain an attributed MCP App result before publishing its reference."""
        if ui.resource_uri is None or (scope.native and native_call is None):
            return result
        artifact = McpAppArtifact(
            owner_id=user.id,
            title=tool.title or tool.name,
            source=InstalledMcpAppSource(
                installation_id=instance.id,
                namespace=instance.namespace,
            ),
            invocation=McpAppInvocation(
                provider_name=instance.name,
                tool=tool,
                resource_uri=ui.resource_uri,
                arguments=arguments,
                result=result,
                native_call=native_call,
            ),
        )
        if scope.native:
            async with async_session() as session:
                session.add(artifact)
                await session.commit()
            reference = McpAppResultMeta(capture_id=artifact.id)
        else:
            address = scope.conversation_address
            channel = (
                scope.channels.get(address.channel_tentacle_id) if address else None
            )
            if scope.thread_id is None or channel is None or address is None:
                return result
            message = await scope.threads.record_artifact(
                scope.thread_id,
                artifact,
                sender=channel.self_profile,
                agent_tentacle_id=scope.current_agent_id,
            )
            await scope.publish(
                address,
                ArtifactAvailableEvent(
                    message_id=message.id, artifact_id=message.artifact_id
                ),
            )
            reference = McpAppResultMeta(artifact_message_id=message.id)
        return result.model_copy(
            update={
                "meta": {
                    **(result.meta or {}),
                    **reference.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    ),
                }
            }
        )

    async def app_resource(
        self, user: User, installation_id: UUID7, invocation: McpAppInvocation
    ) -> McpAppResource:
        """Read only the saved UI URI from its still-authorized installation UUID.

        This performs one resource read, never discovery or tool execution. The
        response must contain one matching MCP Apps HTML resource, as text or
        base64-encoded UTF-8. UI metadata is validated before reaching a browser.
        """
        async with self.acquire(
            user,
            mcp_id=installation_id,
            supports_mcp_apps=True,
        ) as client:
            contents = await client.read_resource(invocation.resource_uri)
        if len(contents) != 1:
            raise ValueError("An MCP app must return exactly one UI resource")
        resource = contents[0]
        if (
            resource.uri != str(invocation.resource_uri)
            or resource.mime_type != UI_MIME_TYPE
        ):
            raise ValueError("MCP app resource URI or MIME type does not match")
        html = (
            resource.text
            if isinstance(resource, TextResourceContents)
            else b64decode(resource.blob, validate=True).decode("utf-8")
        )
        return McpAppResource(
            uri=invocation.resource_uri,
            html=html,
            ui=(resource.meta or {}).get("ui", {}),
        )

    async def transport(
        self,
        scope: OctomateSession | User,
        *,
        mcp_id: UUID7,
        mode: Literal["auto", "legacy"] = "auto",
        supports_mcp_apps: bool = False,
        proxy: bool = False,
    ) -> CachedDiscoveryTransport:
        """Build an authenticated transport for a currently authorized installation.

        The caller owns the connection and protocol negotiation. Credentials are
        resolved again for every connection, including retained proxy tools.
        """
        user, instance = await self.resolve(scope, mcp_id=mcp_id)
        authorization = ""
        if isinstance(instance, OAuthMcp):
            if self.oauth is None:
                raise McpUnavailable
            connection = await self.oauth.connection(
                user, instance.tentacle_id or "mcp", mcp_id=instance.id
            )
            if connection is None or connection.status != "active":
                raise McpUnavailable
            if connection.expires_at is not None and self.oauth.expiring(
                connection.expires_at
            ):
                self.invalidate_profiles(instance.id)
            authorization = f"{connection.id}:{connection.updated_at.isoformat()}"
        headers: dict[str, str] = {}
        tentacle = self.tentacles.get(instance.tentacle_id or "")
        if isinstance(instance, BearerMcp):
            if self.cipher is None:
                raise ValueError("MCP credential encryption is not configured")
            token = self.cipher.decrypt(
                instance.encrypted_token, context=f"mcp:{user.id}:{instance.id}"
            )
            headers["Authorization"] = f"Bearer {token}"
            authorization = sha256(instance.encrypted_token).hexdigest()
        auth: McpBearerAuth | None = None
        if isinstance(instance, OAuthMcp) and self.oauth is not None:
            if isinstance(tentacle, LarkTentacle):
                # Feishu renamed the bearer header and bolted on a tool allowlist.
                auth = LarkMcpBearerAuth(
                    manager=self.oauth,
                    user=user,
                    mcp_id=instance.id,
                    url=instance.url,
                    tentacle=tentacle,
                )
                authorization += repr(tentacle.config.mcp_tools)
            else:
                auth = McpBearerAuth(
                    manager=self.oauth,
                    user=user,
                    mcp_id=instance.id,
                    connector_id=instance.tentacle_id or "mcp",
                    url=instance.url,
                )
        return CachedDiscoveryTransport(
            key=DiscoveryKey(
                installation_id=instance.id,
                url=instance.url,
                revision=instance.updated_at,
                authorization=authorization,
                mode=mode,
                supports_mcp_apps=supports_mcp_apps,
                proxy=proxy,
            ),
            profiles=self.profiles,
            headers=headers,
            auth=auth,
            httpx_client_factory=self.httpx_client_factory,
        )

    @asynccontextmanager
    async def acquire(
        self,
        scope: OctomateSession | User,
        namespace: str | None = None,
        *,
        mcp_id: UUID7 | None = None,
        mode: Literal["auto", "legacy"] = "auto",
        supports_mcp_apps: bool = False,
    ) -> AsyncGenerator[Client[StreamableHttpTransport]]:
        """Own a client for one operation; retain no idle upstream sessions."""
        user, instance = await self.resolve(scope, namespace, mcp_id=mcp_id)
        transport = await self.transport(
            user,
            mcp_id=instance.id,
            mode=mode,
            supports_mcp_apps=supports_mcp_apps,
        )
        async with Client(
            transport,
            mode=mode,
            cache=False,
            extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": [UI_MIME_TYPE]})]
            if supports_mcp_apps
            else [],
        ) as client:
            yield client
