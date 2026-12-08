"""Owned artifacts; a thread may reference one but does not own its content."""

from datetime import UTC, datetime
from pathlib import PureWindowsPath
from typing import Annotated, Literal

from arcanus import BaseTransmuter, Identity
from pydantic import (
    UUID7,
    AnyHttpUrl,
    AnyUrl,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)
from uuid_utils.compat import uuid7

from octomate.models import artifacts as artifact_models
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.mcp import (
    McpAppInvocation,
    McpAppResource,
    McpAppResourceCSP,
    McpAppResourceUI,
)


class ArtifactSandboxPolicy(BaseModel):
    """Public sandbox policy, tied to the embedding console by frame-ancestors.

    Sources covering the console hostname are refused, including wildcards and
    alternate schemes or ports. HTML and invocation data never travel in this
    policy URL; the authenticated viewer sends them over the sandbox bridge.
    """

    parent_origin: AnyHttpUrl = Field(description="The embedding console's origin.")
    content_kind: Literal["mcp_app", "html"] = Field(
        default="mcp_app",
        description="Whether the sandbox supplies a plain HTML lifecycle.",
    )
    csp: McpAppResourceCSP = Field(
        default_factory=McpAppResourceCSP, description="Validated resource allowances."
    )

    @model_validator(mode="after")
    def protect_console(self) -> "ArtifactSandboxPolicy":
        parent = self.parent_origin
        if (
            parent.username is not None
            or parent.password is not None
            or parent.path not in {None, "/"}
            or parent.query is not None
            or parent.fragment is not None
            or parent.host is None
        ):
            raise ValueError("The sandbox parent must be an origin")
        for sources in (
            self.csp.connect_domains,
            self.csp.resource_domains,
            self.csp.frame_domains,
            self.csp.base_uri_domains,
        ):
            for source in sources or []:
                host = AnyUrl(source).host
                if host == parent.host or (
                    host is not None
                    and host.startswith("*.")
                    and parent.host.endswith(host[1:])
                ):
                    raise ValueError("Artifact policy must not allow the console host")
        return self


@sqlalchemy_materia.bless(artifact_models.Artifact)
class Artifact(BaseTransmuter):
    """A deliverable with its own identity and owner, requiring no thread.

    The artifact UUID identifies its viewer independently of any ledger row.
    Referencing it in a thread does not transfer ownership or grant content access.
    """

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    owner_id: UUID7 = Field(
        frozen=True,
        description="Registered owner; thread participation does not replace this ownership.",
    )
    title: str = Field(
        min_length=1,
        description="Display title, editable without changing artifact identity.",
    )
    created_at: AwareDatetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When this artifact was recorded, in UTC.",
    )


class InstalledMcpAppSource(BaseModel):
    """Load UI through the original installation, never a reused namespace."""

    kind: Literal["installed"] = "installed"
    installation_id: UUID7 = Field(description="Original installation identity.")
    namespace: str = Field(description="The installation's namespace at execution.")


class CapturedMcpAppSource(BaseModel):
    """Replay a saved resource without reconnecting to the agent's MCP server."""

    kind: Literal["captured"] = "captured"
    file_id: UUID7 = Field(description="Owned HTML file in the storage provider.")
    ui: McpAppResourceUI = Field(
        description="Resource UI metadata captured with the HTML."
    )


@sqlalchemy_materia.bless(artifact_models.McpAppArtifact)
class McpAppArtifact(Artifact):
    """An MCP invocation retained for an authorized artifact viewer.

    The saved input and result support replay after loading the UI from its typed
    source. Deleting a thread or uninstalling the provider does not delete it.
    """

    kind: Literal["mcp_app"] = Field(default="mcp_app", frozen=True)
    source: Annotated[
        InstalledMcpAppSource | CapturedMcpAppSource, Field(discriminator="kind")
    ] = Field(description="Authorized installation or captured file supplying the UI.")
    invocation: McpAppInvocation = Field(
        repr=False,
        description="Original call and complete result, kept outside generic ledger responses.",
    )


@sqlalchemy_materia.bless(artifact_models.FileArtifact)
class FileArtifact(Artifact):
    """A stored file or image; its file metadata determines how it is presented.

    Uploads create independent snapshots. Replacing file_id keeps this artifact's
    identity and ledger references; editing or removing the upload source has no
    effect on the snapshot. Filename, media type and size belong to the stored file.
    """

    kind: Literal["file"] = Field(default="file", frozen=True)
    file_id: UUID7 = Field(description="Owned snapshot in the file storage provider.")


@sqlalchemy_materia.bless(artifact_models.HtmlArtifact)
class HtmlArtifact(Artifact):
    """A self-contained HTML file captured independently of its source workspace."""

    kind: Literal["html"] = Field(default="html", frozen=True)
    mode: Literal["wide"] | None = Field(
        default=None,
        description="Captured visualization layout hint; wide requests more inline space, null uses the default width.",
    )
    file_id: UUID7 = Field(description="Owned HTML file in the storage provider.")


@sqlalchemy_materia.bless(artifact_models.DeletedArtifact)
class DeletedArtifact(Artifact):
    """A terminal tombstone preserving identity and existing ledger references.

    Deletion clears stored content references and invocation data. It never
    removes source workspace files or unrelated stored files. Managers must exclude
    tombstones from normal reads and lists; a ledger reference grants no content access.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["deleted"] = Field(default="deleted", frozen=True)
    deleted_at: AwareDatetime = Field(
        frozen=True,
        description="When content was removed and the artifact became a tombstone, in UTC.",
    )


type ArtifactVariant = Annotated[
    FileArtifact | HtmlArtifact | McpAppArtifact | DeletedArtifact,
    Field(discriminator="kind"),
]
ArtifactVariantAdapter: TypeAdapter[ArtifactVariant] = TypeAdapter(ArtifactVariant)


class HabitatArtifactSource(BaseModel):
    """A file beneath a volume available to the authenticated active invocation.

    This validates the reference, not access. The manager must authorize the
    volume and resolve symlinks inside the owning habitat before reading bytes.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["habitat"] = "habitat"
    volume_id: UUID7 = Field(description="Volume authorized by the active invocation.")
    relative_path: str = Field(
        strict=True,
        min_length=1,
        description="POSIX file path relative to the volume's habitat mount, never a core-host path.",
    )

    @field_validator("relative_path")
    @classmethod
    def validate_relative_path(cls, path: str) -> str:
        if (
            PureWindowsPath(path).drive
            or "\\" in path
            or "\x00" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise ValueError(
                "Artifact source must be a relative POSIX file path without traversal"
            )
        return path


class StoredArtifactSource(BaseModel):
    """Copy an owner's stored file into an independent artifact snapshot."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["stored"] = "stored"
    file_id: UUID7 = Field(
        description="Existing file owned by the authenticated caller; the ID alone grants no access.",
    )


type ArtifactSource = Annotated[
    HabitatArtifactSource | StoredArtifactSource, Field(discriminator="kind")
]
ArtifactSourceAdapter: TypeAdapter[ArtifactSource] = TypeAdapter(ArtifactSource)


class ArtifactOverview(BaseModel):
    """Saved display metadata for native channel cards, without invocation content."""

    artifact_id: UUID7 = Field(description="The artifact's independent identity.")
    title: str = Field(description="Display title saved when the artifact was created.")
    provider_name: str = Field(
        description="Saved installation display name or generated content label."
    )
    viewer_url: AnyHttpUrl = Field(
        description="Absolute viewer link; opening it still requires the owner's login."
    )


class ArtifactView(BaseModel):
    """Authorized rendering locations shared by artifact content variants."""

    sandbox_origin: AnyHttpUrl = Field(
        description="Configured origin for the isolated sandbox."
    )
    sandbox_url: AnyHttpUrl = Field(
        description="Sandbox proxy URL carrying the validated public policy only."
    )
    viewer_path: str = Field(
        description="Root-relative standalone artifact viewer URL."
    )


class McpAppView(ArtifactView):
    """An authorized artifact and its installed or captured UI resource for replay."""

    artifact: McpAppArtifact = Field(description="The complete saved invocation.")
    resource: McpAppResource = Field(
        description="Untrusted HTML and resource UI metadata."
    )


class HtmlView(ArtifactView):
    """An owned document loaded from file storage for isolated rendering."""

    artifact: HtmlArtifact = Field(
        description="The saved HTML visualization reference."
    )
    html: str = Field(
        repr=False,
        min_length=1,
        description="Untrusted UTF-8 HTML/CSS/JavaScript read from the owned file, at most 1 MB.",
    )
