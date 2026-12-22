"""The ORM models: SQLAlchemy declarations of every table, one module per
concern."""

from octomate.models.artifacts import (
    Artifact,
    FileArtifact,
    HtmlArtifact,
    McpAppArtifact,
)
from octomate.models.auth import (
    ApiKey,
    LinkProfileSession,
    RuntimeApiKey,
    UserApiKey,
    UserInvitation,
    UserSession,
)
from octomate.models.authorization import (
    OAuthAuthorization,
    OAuthClient,
    OAuthGrant,
    OAuthToken,
)
from octomate.models.base import Base
from octomate.models.compactions import (
    Compaction,
    CompactionMembership,
    ExternalCompaction,
)
from octomate.models.conversation import (
    Conversation,
    ConversationCompaction,
    ConversationRun,
)
from octomate.models.deferred import (
    DeferredAction,
    DeferredActionBatch,
    DeferredApprovalAction,
    DeferredQuestionAction,
)
from octomate.models.files import (
    Binary,
    File,
    Gif,
    Html,
    Image,
    Jpeg,
    Json,
    Jsonl,
    Markdown,
    Png,
    Text,
    Webp,
)
from octomate.models.mcp import (
    BearerMcp,
    Mcp,
    NoAuthMcp,
    OAuthMcp,
)
from octomate.models.mcp_catalog import McpCatalog
from octomate.models.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
)
from octomate.models.oauth import OAuthConnection, OAuthOperation
from octomate.models.project import Project
from octomate.models.runs import AgentRun, ExternalAgentRun
from octomate.models.skills import Skill, SkillFile, SkillPack
from octomate.models.spills import ToolOutputSpill
from octomate.models.steps import (
    Snapshot,
    SnapshotMembership,
    SnapshotMessage,
    StepEvent,
    ToolEffect,
)
from octomate.models.thread import (
    Handoff,
    MessageBinding,
    Thread,
    ThreadAdditionalProject,
    ThreadArtifact,
    ThreadCommand,
    ThreadCursor,
    ThreadLedger,
    ThreadMessage,
)
from octomate.models.todos import Todo
from octomate.models.user import LocalOwner, User, UserProfile
from octomate.models.volumes import Volume

__all__ = [
    "AgentRun",
    "ApiKey",
    "Artifact",
    "Base",
    "BearerMcp",
    "Binary",
    "Compaction",
    "CompactionMembership",
    "Conversation",
    "ConversationCompaction",
    "ConversationRun",
    "DeferredAction",
    "DeferredActionBatch",
    "DeferredApprovalAction",
    "DeferredQuestionAction",
    "ExternalAgentRun",
    "ExternalCompaction",
    "File",
    "FileArtifact",
    "Gif",
    "Handoff",
    "Html",
    "HtmlArtifact",
    "Image",
    "Jpeg",
    "Json",
    "Jsonl",
    "LinkProfileSession",
    "LocalOwner",
    "Markdown",
    "Mcp",
    "McpAppArtifact",
    "McpCatalog",
    "MessageBinding",
    "ModelMessage",
    "ModelRequest",
    "ModelResponse",
    "NoAuthMcp",
    "OAuthAuthorization",
    "OAuthClient",
    "OAuthConnection",
    "OAuthGrant",
    "OAuthMcp",
    "OAuthOperation",
    "OAuthToken",
    "Png",
    "Project",
    "RuntimeApiKey",
    "Skill",
    "SkillFile",
    "SkillPack",
    "Snapshot",
    "SnapshotMembership",
    "SnapshotMessage",
    "StepEvent",
    "Text",
    "Thread",
    "ThreadAdditionalProject",
    "ThreadArtifact",
    "ThreadCommand",
    "ThreadCursor",
    "ThreadLedger",
    "ThreadMessage",
    "Todo",
    "ToolEffect",
    "ToolOutputSpill",
    "User",
    "UserApiKey",
    "UserInvitation",
    "UserProfile",
    "UserSession",
    "Volume",
    "Webp",
]
