"""Typed lines of a Codex rollout file, and the runtime's own tree."""

from __future__ import annotations

import mimetypes
import os
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from pydantic_ai.messages import CompactionPart, UserPromptPart

from octomate.schemas.compactions import NativeContext
from octomate.schemas.files import InlineAttachment
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.types.json import JsonObject
from octomate.types.permissions import CodexPermissionMode
from tentacles.codex.adapter import CODEX_PROVIDER_NAME, codex_metadata
from tentacles.codex.schemas import PermissionProfile

# Codex's own tree (`CODEX_HOME` relocates it): a workspace root under it is the
# runtime's per-session storage, never a project.
CODEX_HOME_DIRS: tuple[Path, ...] = (
    Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"),
)


class RolloutLine(BaseModel):
    """One line of a Codex rollout: its timestamp, record type, and raw payload."""

    model_config = ConfigDict(extra="ignore")

    timestamp: AwareDatetime
    type: Literal[
        "session_meta",
        "turn_context",
        "event_msg",
        "response_item",
        "world_state",
        "compacted",
        "inter_agent_communication_metadata",
    ]
    payload: JsonObject


rollout_line_adapter = TypeAdapter(RolloutLine)
USER_KINDS = ("user.text", "user.image", "user.audio")


def is_injected_message(item: JsonObject) -> bool:
    """Injected instructions have no normalized archive message to retain."""
    if item.get("type") != "message":
        return False
    if item.get("role") in {"system", "developer"}:
        return True
    metadata = item.get("internal_chat_message_metadata_passthrough")
    if item.get("role") != "user" or not isinstance(metadata, dict):
        return False
    kinds = metadata.get("content_item_kinds")
    return isinstance(kinds, list) and not any(kind in USER_KINDS for kind in kinds)


def context_item_id(item: JsonObject) -> str | None:
    """The runtime identity of a modeled item, including tool results without ids."""
    kind = item.get("type")
    if isinstance(kind, str) and kind in {
        "function_call",
        "custom_tool_call",
        "function_call_output",
        "custom_tool_call_output",
    }:
        call_id = item.get("call_id")
        if isinstance(call_id, str):
            return ("return:" if kind.endswith("output") else "call:") + call_id
    value = item.get("id")
    return value if isinstance(value, str) else None


class CompactedItem(BaseModel):
    """A committed context replacement, independent of turn lifecycle events."""

    message: str = Field(description="Readable summary; empty for opaque compaction.")
    replacement_history: list[JsonObject] | None = Field(
        default=None,
        description="Native replacement items, including retained context and provider checkpoints.",
    )
    compaction_response_id: str | None = Field(
        default=None,
        description="Provider response ID of the compaction request, when reported.",
    )

    def to_messages(
        self,
        timestamp: AwareDatetime,
        *,
        last_item_id: str | None = None,
        item_aliases: dict[str, str] | None = None,
    ) -> list[ModelRequest | ModelResponse]:
        """Normalize created summaries/checkpoints; retained messages keep their owner."""
        metadata = codex_metadata()
        if last_item_id is not None and self.replacement_history is not None:
            replacements: list[str] = []
            for item in self.replacement_history:
                if is_injected_message(item):
                    continue
                identity = context_item_id(item)
                if identity is None:
                    break
                replacements.append(identity)
            else:
                referenced = {last_item_id, *replacements}
                metadata = {
                    **metadata,
                    "compaction_context": NativeContext(
                        last_item_id=last_item_id,
                        replacement_ids=replacements,
                        item_aliases={
                            alias: identity
                            for alias, identity in (item_aliases or {}).items()
                            if identity in referenced
                        },
                    ).model_dump(mode="json"),
                }
        checkpoints = [
            compaction_item_adapter.validate_python(raw)
            for raw in self.replacement_history or []
            if raw.get("type")
            in {"compaction", "compaction_summary", "context_compaction"}
        ]
        messages: list[ModelRequest | ModelResponse] = []
        if self.message:
            messages.append(
                ModelRequest(
                    parts=[UserPromptPart(self.message, timestamp=timestamp)],
                    timestamp=timestamp,
                    metadata=metadata,
                )
            )
        messages.extend(
            ModelResponse(
                parts=[
                    CompactionPart(
                        id=checkpoint.id,
                        provider_name=CODEX_PROVIDER_NAME,
                        provider_details={
                            "encrypted_content": checkpoint.encrypted_content
                        }
                        if checkpoint.encrypted_content is not None
                        else None,
                    )
                ],
                timestamp=timestamp,
                provider_name=CODEX_PROVIDER_NAME,
                provider_response_id=self.compaction_response_id,
                metadata={
                    **(
                        metadata
                        if not self.message and index == 0
                        else codex_metadata()
                    ),
                    "native_item_ids": [checkpoint.id] if checkpoint.id else [],
                },
            )
            for index, checkpoint in enumerate(checkpoints)
        )
        return messages


class CompletedCompactionItem(BaseModel):
    """The native rollout's completed context-compaction item."""

    type: Literal["ContextCompaction"]
    id: str


class CompactionCompletedEvent(BaseModel):
    """The source item identity following a committed replacement."""

    type: Literal["item_completed"]
    thread_id: str
    turn_id: str
    item: CompletedCompactionItem


class EncryptedCompactionItem(BaseModel):
    """An opaque provider checkpoint carried in replacement history."""

    type: Literal["compaction", "compaction_summary"]
    id: str | None = None
    encrypted_content: str


class ContextCompactionItem(BaseModel):
    """A context-compaction item that may omit its encrypted content."""

    type: Literal["context_compaction"]
    id: str | None = None
    encrypted_content: str | None = None


compaction_item_adapter: TypeAdapter[
    EncryptedCompactionItem | ContextCompactionItem
] = TypeAdapter(
    Annotated[
        EncryptedCompactionItem | ContextCompactionItem,
        Field(discriminator="type"),
    ]
)


class ParsedCommand(BaseModel):
    """Codex's classification of one command in a native execution item."""

    type: Literal["read", "list_files", "search", "unknown"]
    cmd: str | None = Field(
        default=None, description="Command text classified by Codex."
    )
    name: str | None = Field(default=None, description="Display name of the read file.")
    path: str | None = Field(
        default=None, description="File or directory targeted by the command."
    )
    query: str | None = Field(
        default=None, description="Search query recorded by Codex."
    )


class CompletedCommandItem(BaseModel):
    """An executed command recorded separately from its outer tool call."""

    type: Literal["CommandExecution"]
    id: str
    command: list[str]
    cwd: str
    parsed_cmd: list[ParsedCommand]
    status: Literal["completed", "failed", "declined"]
    aggregated_output: str


class UserMessageContent(BaseModel):
    """A user-role content part, including embedded screenshots."""

    type: str
    text: str | None = None
    image_url: str | None = None
    audio_url: str | None = None
    video_url: str | None = None
    file_data: str | None = None
    filename: str | None = None


def inline_attachment(
    media: Literal["image", "audio", "video", "file"],
    url: str,
    index: int,
    *,
    path: str = "",
) -> InlineAttachment[str] | None:
    """Only the rollout supplies bytes. A local path is a filename hint."""
    header, _, encoded = url.partition(";base64,")
    if not re.fullmatch(r"data:[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+", header):
        return None
    if media != "file" and not header.startswith(f"data:{media}/"):
        return None
    if not encoded:
        return None
    media_type = header.removeprefix("data:").lower()
    name = PureWindowsPath(path).name
    if name in {"", ".", ".."} or "\x00" in name:
        name = f"{media}-{index}{mimetypes.guess_extension(media_type) or ''}"
    return InlineAttachment(name=name, media_type=media_type, data=encoded)


class UserMessageMetadata(BaseModel):
    """Codex's provenance labels, aligned with the message's content parts."""

    turn_id: str
    content_item_kinds: list[str]


@dataclass
class UserPrompt:
    text: str
    attachments: list[InlineAttachment[str]] = field(default_factory=list)
    inline_paths: set[str] = field(default_factory=set)


class UserMessageItem(BaseModel):
    """A current-format user message with explicit per-part provenance.

    User-role records also carry injected context. Only parts labelled
    `user.text` are human text; unlabelled records rely on the legacy event.
    """

    type: Literal["message"]
    id: str | None = None
    role: Literal["user"]
    content: list[UserMessageContent]
    metadata: UserMessageMetadata = Field(
        alias="internal_chat_message_metadata_passthrough"
    )

    def prompt(self) -> UserPrompt:
        """Keep the original text for pairing and mark paths already supplied inline."""
        kinds = self.metadata.content_item_kinds
        texts = {
            i: part.text
            for i, part in enumerate(self.content)
            if kinds[i] == "user.text" and part.type == "input_text" and part.text
        }
        attachments: list[InlineAttachment[str]] = []
        inline_paths: set[str] = set()
        for i, part in enumerate(self.content):
            match kinds[i], part.type:
                case "user.image", "input_image" if part.image_url:
                    media, url = "image", part.image_url
                case "user.audio", "input_audio" if part.audio_url:
                    media, url = "audio", part.audio_url
                case "user.video", "input_video" if part.video_url:
                    media, url = "video", part.video_url
                case "user.file", "input_file" if part.file_data:
                    media, url = "file", part.file_data
                case _:
                    continue
            tag = None
            if texts.get(i + 1) == f"</{media}>":
                tag = re.fullmatch(
                    rf'<{media}(?: name=\[{media.title()} #\d+\](?: path="(.*)")?)?>',
                    texts.get(i - 1, ""),
                )
            path = tag[1] if tag and tag[1] else part.filename or ""
            file = inline_attachment(media, url, len(attachments) + 1, path=path)
            if file is None:
                continue
            attachments.append(file)
            if tag:
                del texts[i - 1], texts[i + 1]
            if path:
                inline_paths.add(path)
        return UserPrompt(
            text="\n".join(texts.values()),
            attachments=attachments,
            inline_paths=inline_paths,
        )


class CompletedUserMessageItem(BaseModel):
    """The app-server identity of a prompt already written to the rollout."""

    type: Literal["UserMessage"]
    id: str


class UserMessageCompletedEvent(BaseModel):
    """A prompt completion scoped to its native session and turn."""

    type: Literal["item_completed"]
    thread_id: str
    turn_id: str
    item: CompletedUserMessageItem


@dataclass
class UserMessageIdentities:
    """Pair source occurrences, including repeated text, without importing a turn."""

    turn_id: str | None = None
    pending: list[str] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)

    def consume(self, line: RolloutLine, thread_id: str) -> None:
        kind = payload_type(line)
        if line.type == "event_msg" and kind in {
            "task_started",
            "task_complete",
            "turn_aborted",
        }:
            turn_id = line.payload.get("turn_id")
            self.turn_id = (
                turn_id if kind == "task_started" and isinstance(turn_id, str) else None
            )
            self.pending.clear()
            return
        if line.type == "response_item" and line.payload.get("role") == "user":
            try:
                item = UserMessageItem.model_validate(line.payload)
            except ValidationError:
                self.pending.clear()
                return
            if (
                item.id is not None
                and item.metadata.turn_id == self.turn_id
                and len(item.metadata.content_item_kinds) == len(item.content)
                and any(kind in USER_KINDS for kind in item.metadata.content_item_kinds)
            ):
                self.pending.append(item.id)
            else:
                self.pending.clear()
            return
        if line.type == "event_msg" and kind == "user_message":
            return
        if not self.pending:
            return
        pending, self.pending = self.pending, []
        if line.type != "event_msg" or kind != "item_completed" or len(pending) != 1:
            return
        try:
            event = UserMessageCompletedEvent.model_validate(line.payload)
        except ValidationError:
            return
        if event.thread_id == thread_id and event.turn_id == self.turn_id:
            self.aliases[event.item.id] = pending[0]


class ThreadSpawnMetadata(BaseModel):
    """A child rollout's `thread_spawn` metadata, naming the parent thread."""

    model_config = ConfigDict(extra="ignore")

    parent_thread_id: str
    depth: int = 1
    agent_path: str = ""


class SubagentSource(BaseModel):
    """The `subagent` block of a session's `source`, present on a spawned child."""

    model_config = ConfigDict(extra="ignore")

    thread_spawn: ThreadSpawnMetadata | None = None


class SessionSource(BaseModel):
    """A structured `session_meta` `source`, carrying a spawned child's lineage."""

    model_config = ConfigDict(extra="ignore")

    subagent: SubagentSource | None = None


class HistoryBase(BaseModel):
    """Where a paginated rollout branches from its parent."""

    thread_id: str
    end_byte_offset: NonNegativeInt
    end_ordinal_exclusive: NonNegativeInt


class SessionMetadata(BaseModel):
    """The payload of a rollout's opening `session_meta` line."""

    model_config = ConfigDict(extra="ignore")

    session_id: str
    id: str | None = None
    history_base: HistoryBase | None = None
    # The directory the session opened in. Codex repeats it per turn in a
    # `turn_context` line, which across every rollout on hand never disagrees with
    # this one, so the session's own report is the whole of where its turns ran.
    cwd: str = ""
    originator: str | None = None
    source: str | SessionSource | None = None
    thread_source: str | None = None

    @staticmethod
    def branch_target(
        first_line: str, session_id: str, stored_size: int
    ) -> tuple[RolloutLine, SessionMetadata, HistoryBase] | None:
        """Parse an incoming header and return its edit anchor if it could branch."""
        child = rollout_line_adapter.validate_json(first_line)
        if child.type != "session_meta":
            return None
        metadata = session_metadata_adapter.validate_python(child.payload)
        base = metadata.history_base
        if (
            base is None
            or metadata.session_id != session_id
            or metadata.id != base.thread_id
            or not (0 < base.end_byte_offset <= stored_size)
        ):
            return None
        return child, metadata, base

    @staticmethod
    def branches_from(first_line: str, stored: bytes, session_id: str) -> bool:
        """Only an explicit edit at a known parent record can start a fresh file."""
        if stored.startswith(first_line.encode() + b"\n"):
            return False
        target = SessionMetadata.branch_target(first_line, session_id, len(stored))
        header_end = stored.find(b"\n")
        if target is None or header_end < 0:
            return False
        child, _, base = target
        parent = rollout_line_adapter.validate_json(stored[:header_end])
        previous = session_metadata_adapter.validate_python(parent.payload)
        end = base.end_byte_offset
        return (
            parent.type == "session_meta"
            and previous.session_id == session_id
            and previous.id == base.thread_id
            and child.timestamp > parent.timestamp
            and stored[end - 1 : end] == b"\n"
            and stored.count(b"\n", 0, end) == base.end_ordinal_exclusive
        )

    @staticmethod
    async def branches_from_stream(
        first_line: str,
        chunks: AsyncIterator[bytes],
        *,
        stored_size: int,
        session_id: str,
    ) -> bool:
        """Verify an edit anchor while streaming the stored prefix in bounded memory."""
        target = SessionMetadata.branch_target(first_line, session_id, stored_size)
        if target is None:
            return False
        child, _, base = target
        end = base.end_byte_offset
        encoded_first = first_line.encode()
        header = bytearray()
        header_checked = False
        seen = 0
        newlines = 0
        last_byte = b""
        async for chunk in chunks:
            if not chunk:
                continue
            remaining = end - seen
            piece = chunk[:remaining]
            seen += len(piece)
            newlines += piece.count(b"\n")
            last_byte = piece[-1:]
            if not header_checked:
                nl = piece.find(b"\n")
                if nl == -1:
                    header.extend(piece)
                else:
                    header.extend(piece[:nl])
                    header_checked = True
                    if bytes(header) == encoded_first:
                        return False
                    parent = rollout_line_adapter.validate_json(bytes(header))
                    previous = session_metadata_adapter.validate_python(parent.payload)
                    if not (
                        parent.type == "session_meta"
                        and previous.session_id == session_id
                        and previous.id == base.thread_id
                        and child.timestamp > parent.timestamp
                    ):
                        return False
            if seen >= end:
                break
        return (
            header_checked
            and seen == end
            and last_byte == b"\n"
            and newlines == base.end_ordinal_exclusive
        )


session_metadata_adapter = TypeAdapter(SessionMetadata)


class WorkspaceWritePolicy(BaseModel):
    """The workspace sandbox representable by Octomate's review presets."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["workspace-write"]
    writable_roots: list[str] = Field(default_factory=list, max_length=0)
    network_access: Literal[False] = False
    exclude_tmpdir_env_var: bool = False
    exclude_slash_tmp: bool = False


class FullAccessPolicy(BaseModel):
    """The unrestricted sandbox used by the full-access preset."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["danger-full-access"]


class ActivePermissionProfile(BaseModel):
    """Native profiles whose boundaries Octomate can reproduce on a fork."""

    id: Literal[":workspace"] | PermissionProfile = Field(
        description="The built-in legacy profile or an Octomate-selected native profile."
    )


class TurnPermissions(BaseModel):
    """Permissions recorded in a native rollout's turn_context payload."""

    approval_policy: Literal["on-request", "never"]
    approvals_reviewer: Literal["user", "auto_review"] = "user"
    sandbox_policy: WorkspaceWritePolicy | FullAccessPolicy = Field(
        discriminator="type"
    )
    active_permission_profile: ActivePermissionProfile | None = Field(
        default=None, description="Selected native profile, absent in legacy rollouts."
    )

    @model_validator(mode="after")
    def profile_matches_sandbox(self) -> Self:
        profile = self.active_permission_profile
        if isinstance(self.sandbox_policy, FullAccessPolicy):
            if profile is not None and profile.id != ":danger-full-access":
                raise ValueError("Native profile does not match sandbox_policy")
            return self
        strict = profile is not None and profile.id == "octomate-workspace"
        flags = (
            self.sandbox_policy.exclude_tmpdir_env_var,
            self.sandbox_policy.exclude_slash_tmp,
        )
        if flags != (strict, strict) or (
            profile is not None
            and profile.id not in {":workspace", "octomate-workspace"}
        ):
            raise ValueError("Native profile does not match sandbox_policy")
        return self

    @property
    def permission_mode(self) -> CodexPermissionMode:
        if isinstance(self.sandbox_policy, FullAccessPolicy):
            if self.approval_policy == "never":
                return "full_access"
        elif self.approval_policy == "on-request":
            return (
                "auto_review"
                if self.approvals_reviewer == "auto_review"
                else "user_review"
            )
        raise ValueError("Native Codex permissions do not match an Octomate preset")


def payload_type(line: RolloutLine) -> str | None:
    value = line.payload.get("type")
    return value if isinstance(value, str) else None
