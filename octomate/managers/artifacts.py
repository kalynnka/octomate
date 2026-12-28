"""Owned artifact CRUD and loading of saved UI resources."""

from typing import Literal
from urllib.parse import urlencode

from arcanus import Cursor, Page, Relation
from arcanus.expression import Expression
from arcanus.materia.sqlalchemy import noload
from fastapi import UploadFile
from fastmcp.server.providers.proxy import ProxyProvider
from pydantic import UUID7, AnyHttpUrl
from sqlalchemy import ColumnElement, func, or_, select

from octomate.config.artifacts import ArtifactConfig
from octomate.database import async_session
from octomate.managers.base import Locks, Manager
from octomate.managers.files import FileManager
from octomate.managers.mcp import McpManager, McpUnavailable
from octomate.managers.thread import ThreadManager, in_ledger
from octomate.schemas.artifacts import (
    Artifact,
    ArtifactOverview,
    ArtifactSandboxPolicy,
    ArtifactVariant,
    CapturedMcpAppSource,
    FileArtifact,
    HtmlArtifact,
    HtmlView,
    InstalledMcpAppSource,
    McpAppArtifact,
    McpAppView,
)
from octomate.schemas.files import File, Html
from octomate.schemas.mcp import McpAppResource
from octomate.schemas.thread import ThreadArtifact
from octomate.schemas.user import User


class ArtifactUnavailable(LookupError):
    """The artifact, its ledger reference, or its installation is inaccessible."""


class ArtifactSandboxUnavailable(ValueError):
    """Artifact loading requires a configured sandbox on a separate origin."""


class ArtifactViewerUnavailable(ValueError):
    """An absolute artifact link requires a configured viewer origin."""


class ArtifactManager(Manager, Locks[UUID7]):
    """Authorize artifact ownership and hosting before fetching saved UI resources."""

    def __init__(
        self,
        *,
        config: ArtifactConfig,
        mcp: McpManager,
        threads: ThreadManager,
        files: FileManager,
    ) -> None:
        self.config: ArtifactConfig = config
        self.mcp: McpManager = mcp
        self.threads: ThreadManager = threads
        self.files: FileManager = files

    async def get(
        self, artifact_id: UUID7, user: User
    ) -> FileArtifact | HtmlArtifact | McpAppArtifact:
        """Read an owned artifact, rejecting missing and foreign IDs."""
        async with async_session() as session:
            artifact = await session.one_or_none(
                Artifact,
                expressions=[
                    Artifact["id"] == artifact_id,
                    Artifact["owner_id"] == user.id,
                ],
            )
        if not isinstance(artifact, FileArtifact | HtmlArtifact | McpAppArtifact):
            raise ArtifactUnavailable("Artifact unavailable")
        return artifact

    async def list(
        self,
        user: User,
        *,
        cursor: str | None = None,
        limit: int = 20,
        query: str | None = None,
    ) -> Page[ArtifactVariant]:
        """List owned artifacts in stable ID order, optionally matching metadata.

        Match title, kind, and uploaded file/HTML filename or MIME type using
        case-insensitive literal substrings. File content and MCP payloads are not searched.
        """
        if not 1 <= limit <= 100:
            raise ValueError("Artifact page size must be between 1 and 100")
        scope: list[Expression[bool] | ColumnElement[bool]] = [
            Artifact["owner_id"] == user.id
        ]
        if query and (query := query.strip().lower()):
            files = select(File["id"]).where(
                File["owner_id"] == user.id,
                or_(
                    func.lower(File["name"]).contains(query, autoescape=True),
                    func.lower(File["media_type"]).contains(query, autoescape=True),
                ),
            )
            scope.append(
                or_(
                    func.lower(Artifact["title"]).contains(query, autoescape=True),
                    func.lower(FileArtifact["kind"]).contains(query, autoescape=True),
                    FileArtifact["file_id"].in_(files),
                )
            )
        bookmark = None if cursor is None else Cursor[Artifact](cursor).bookmark
        after = (
            []
            if bookmark is None or bookmark.expression is None
            else [bookmark.expression]
        )
        ordering = (Artifact["id"].asc(),)
        async with async_session() as session:
            rows = await session.list(
                Artifact,
                expressions=[*scope, *after],
                order_bys=ordering,
                limit=limit + 1,
            )
            total = await session.count(Artifact, expressions=scope)
        items = tuple(rows[:limit])
        return Page[ArtifactVariant].model_validate(
            {
                "items": items,
                "total": total,
                "next_cursor": str(
                    Cursor[Artifact].from_expressions(
                        bookmark=Artifact["id"] > items[-1].id if items else None,
                        order_bys=ordering,
                        limit=limit,
                    )
                ),
                "has_more": len(rows) > limit,
            }
        )

    async def create(
        self,
        user: User,
        *,
        title: str,
        file: UploadFile,
    ) -> FileArtifact | HtmlArtifact:
        """Create an artifact from the file type resolved by the upload manager."""
        async with (
            self.files.upload(file, owner_id=user.id) as stored,
            async_session() as session,
        ):
            match stored:
                case Html():
                    await file.seek(0)
                    if not (await file.read()).decode("utf-8"):
                        raise ValueError("HTML content must not be empty")
                    artifact = HtmlArtifact(
                        owner_id=user.id, title=title, file_id=stored.id
                    )
                case _:
                    artifact = FileArtifact(
                        owner_id=user.id,
                        title=title,
                        file_id=stored.id,
                        file=Relation(stored),
                    )
            await self.files.persist(session, stored)
            session.add(artifact)
            await session.commit()
        return artifact

    async def update(
        self,
        artifact_id: UUID7,
        user: User,
        *,
        title: str | None = None,
        file: UploadFile | None = None,
    ) -> FileArtifact | HtmlArtifact | McpAppArtifact:
        """Keep artifact identity while changing title or uploaded content.

        Replacement is limited to file and HTML artifacts. Cleanup runs after the
        new reference commits; a cleanup failure does not undo that replacement.
        """
        async with self.lock(artifact_id):
            artifact = await self.get(artifact_id, user)
            if title is not None:
                if not title:
                    raise ValueError("Artifact title must not be empty")
                artifact.title = title
            if file is None:
                async with async_session() as session:
                    session.add(artifact)
                    await session.commit()
                return artifact
            match artifact:
                case FileArtifact() | HtmlArtifact():
                    previous = artifact.file_id
                case _:
                    raise ValueError("MCP app content cannot be replaced by a file")
            if isinstance(artifact, HtmlArtifact):
                await file.seek(0)
                if not (await file.read()).decode("utf-8"):
                    raise ValueError("HTML content must not be empty")
            async with (
                self.files.upload(file, owner_id=user.id) as stored,
                async_session() as session,
            ):
                match artifact, stored:
                    case HtmlArtifact(), Html():
                        pass
                    case HtmlArtifact(), _:
                        raise ValueError("HTML artifacts require text/html content")
                    case FileArtifact(), _:
                        artifact.file.value = stored
                await self.files.persist(session, stored)
                artifact.file_id = stored.id
                session.add(artifact)
                await session.commit()
            await self.files.delete(previous, owner_id=user.id)
            return artifact

    async def delete(self, artifact_id: UUID7, user: User) -> None:
        """Delete the owned artifact, then remove its uploaded content."""
        async with self.lock(artifact_id):
            artifact = await self.get(artifact_id, user)
            match artifact:
                case FileArtifact(file_id=file_id) | HtmlArtifact(file_id=file_id):
                    pass
                case McpAppArtifact(source=CapturedMcpAppSource(file_id=file_id)):
                    pass
                case _:
                    file_id = None
            async with async_session() as session:
                await session.delete(artifact)
                await session.commit()
            if file_id is not None:
                await self.files.delete(file_id, owner_id=user.id)

    async def overview(self, artifact_id: UUID7, user: User) -> ArtifactOverview:
        """Read an owned artifact's card metadata without contacting its provider.

        Only the saved title, provider name, identity, and viewer URL leave this
        method. An overview does not grant access to its recipients or guarantee
        that the installation is still available; the viewer checks that on open.
        Missing viewer configuration raises ArtifactViewerUnavailable.
        """
        async with async_session() as session:
            artifact = await session.one_or_none(
                Artifact,
                expressions=[
                    Artifact["id"] == artifact_id,
                    Artifact["owner_id"] == user.id,
                ],
            )
        if not isinstance(artifact, McpAppArtifact | HtmlArtifact):
            raise ArtifactUnavailable("Artifact unavailable")
        origin = self.config.viewer_origin
        if origin is None:
            raise ArtifactViewerUnavailable("Configure artifacts.viewer_origin")
        return ArtifactOverview(
            artifact_id=artifact.id,
            title=artifact.title,
            provider_name=artifact.invocation.provider_name
            if isinstance(artifact, McpAppArtifact)
            else "Generated HTML",
            viewer_url=AnyHttpUrl(
                f"{str(origin).rstrip('/')}{self.config.path}/{artifact.id}"
            ),
        )

    async def load(
        self, artifact_id: UUID7, user: User, *, console_origin: AnyHttpUrl
    ) -> McpAppView | HtmlView:
        """Read owned content independently of its thread, without executing tools.

        Captured HTML is read from the owner's stored file. Installed MCP sources
        must still be owned, enabled, and authorized. Both use a separate sandbox.
        """
        async with async_session() as session:
            artifact = await session.one_or_none(
                Artifact,
                expressions=[
                    Artifact["id"] == artifact_id,
                    Artifact["owner_id"] == user.id,
                ],
            )
        if not isinstance(artifact, McpAppArtifact | HtmlArtifact):
            raise ArtifactUnavailable("Artifact unavailable")
        sandbox = self.config.sandbox_origin
        if sandbox is None or (sandbox.scheme, sandbox.host, sandbox.port) == (
            console_origin.scheme,
            console_origin.host,
            console_origin.port,
        ):
            raise ArtifactSandboxUnavailable(
                "Configure a separate artifact sandbox origin"
            )
        resource = None
        if isinstance(artifact, McpAppArtifact):
            source = artifact.source
            if isinstance(source, CapturedMcpAppSource):
                try:
                    data = await self.files.read(source.file_id, owner_id=user.id)
                except FileNotFoundError as error:
                    raise ArtifactUnavailable("Artifact file unavailable") from error
                resource = McpAppResource(
                    uri=artifact.invocation.resource_uri,
                    html=data.decode("utf-8"),
                    ui=source.ui,
                )
            else:
                try:
                    resource = await self.mcp.app_resource(
                        user, source.installation_id, artifact.invocation
                    )
                except McpUnavailable as error:
                    raise ArtifactUnavailable(
                        "Artifact installation unavailable"
                    ) from error
        policy = ArtifactSandboxPolicy.model_validate(
            {
                "parent_origin": console_origin,
                "content_kind": artifact.kind,
                "csp": resource.ui.csp.model_dump(by_alias=True)
                if resource is not None and resource.ui.csp is not None
                else {},
            }
        )
        query = urlencode({"policy": policy.model_dump_json(by_alias=True)})
        if isinstance(artifact, HtmlArtifact):
            try:
                data = await self.files.read(artifact.file_id, owner_id=user.id)
            except FileNotFoundError as error:
                raise ArtifactUnavailable("Artifact file unavailable") from error
            return HtmlView(
                artifact=artifact,
                html=data.decode("utf-8"),
                sandbox_origin=sandbox,
                sandbox_url=AnyHttpUrl(f"{sandbox}artifacts/sandbox?{query}"),
                viewer_path=f"{self.config.path}/{artifact.id}",
            )
        assert resource is not None
        return McpAppView(
            artifact=artifact,
            resource=resource,
            sandbox_origin=sandbox,
            sandbox_url=AnyHttpUrl(f"{sandbox}artifacts/sandbox?{query}"),
            viewer_path=f"{self.config.path}/{artifact.id}",
        )

    async def load_from_message(
        self,
        thread_id: UUID7,
        message_id: UUID7,
        user: User,
        *,
        console_origin: AnyHttpUrl,
    ) -> McpAppView | HtmlView:
        """Read an owned artifact through an accessible thread and visible reference.

        Inherited references obey the fork's cutoff. Thread participation does not
        grant content ownership; the standalone load applies that check as well.
        """
        thread = await self.threads.get(thread_id, with_messages=False, user_id=user.id)
        if thread is None:
            raise ArtifactUnavailable("Thread unavailable")
        async with async_session() as session:
            message = await session.one_or_none(
                ThreadArtifact,
                expressions=[ThreadArtifact["id"] == message_id, in_ledger(thread.id)],
                options=[noload("*")],
            )
        if message is None:
            raise ArtifactUnavailable("Artifact reference unavailable")
        return await self.load(message.artifact_id, user, console_origin=console_origin)

    async def provide_app(
        self,
        artifact_id: UUID7,
        username: str,
        *,
        mode: Literal["auto", "legacy"],
        supports_mcp_apps: bool,
    ) -> ProxyProvider:
        """Authorize a saved app's owner and original installation for an MCP request.

        Captured apps have no reconnectable installation. Native catalog caches
        are shared by installation; authorization is checked on every request.
        """
        async with async_session() as session:
            user = await session.one_or_none(
                User, expressions=[User["username"] == username]
            )
            if user is None:
                raise ArtifactUnavailable("Artifact installation unavailable")
            artifact = await session.one_or_none(
                McpAppArtifact,
                expressions=[
                    McpAppArtifact["id"] == artifact_id,
                    McpAppArtifact["owner_id"] == user.id,
                ],
            )
        if artifact is None or not isinstance(artifact.source, InstalledMcpAppSource):
            raise ArtifactUnavailable("Artifact installation unavailable")
        try:
            user, instance = await self.mcp.resolve(
                user, mcp_id=artifact.source.installation_id
            )
            return await self.mcp.provide(
                user, instance, mode=mode, supports_mcp_apps=supports_mcp_apps
            )
        except McpUnavailable as error:
            raise ArtifactUnavailable("Artifact installation unavailable") from error
