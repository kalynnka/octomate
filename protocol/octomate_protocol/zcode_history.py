"""Versioned native ZCode storage transferred independently of display projections.

Only records owned by one session are transferred. SQL definitions, credentials,
process ownership and queued inputs never cross this boundary. The destination
uses its installed runtime's schema and rejects a different migration signature.
"""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import PurePosixPath
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    model_validator,
)

json_object = TypeAdapter(dict[str, JsonValue])

TABLES = ("session", "message", "part", "session_entry", "todo", "session_target")
type TableName = Literal[
    "session", "message", "part", "session_entry", "todo", "session_target"
]
type StorageValue = str | int | float | None


ARTIFACT_REFERENCE = re.compile(r'zcode-artifact://[^"\\\s]+')


class HistoryArtifact(BaseModel):
    """Exact bytes of one referenced artifact, including a parent fork's namespace."""

    model_config = ConfigDict(extra="forbid")

    uri: str
    filename: str
    data: str = Field(
        description="Base64 of the original artifact file, without derived caches."
    )
    sha256: str

    @model_validator(mode="after")
    def validate_artifact(self) -> Self:
        uri = urlsplit(self.uri)
        if (
            uri.scheme != "zcode-artifact"
            or not re.fullmatch(r"[A-Za-z0-9_-]+", uri.netloc)
            or not re.fullmatch(r"/[A-Za-z0-9_-]+", uri.path)
            or uri.query
            or uri.fragment
        ):
            raise ValueError("Invalid ZCode artifact identity")
        if (
            PurePosixPath(self.filename).name != self.filename
            or "\\" in self.filename
            or uri.path[1:] not in self.filename
        ):
            raise ValueError("Invalid ZCode artifact filename")
        if (
            hashlib.sha256(base64.b64decode(self.data, validate=True)).hexdigest()
            != self.sha256
        ):
            raise ValueError("ZCode artifact content digest does not match")
        return self


class NativeHistory(BaseModel):
    """A consistent single-session snapshot, retaining raw upstream JSON fields."""

    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1] = 1
    session_id: str
    cwd: str
    artifacts: list[HistoryArtifact] = Field(default_factory=list)
    migrations: dict[str, str]
    tables: dict[TableName, list[dict[str, StorageValue]]]

    @model_validator(mode="after")
    def validate_session(self) -> Self:
        if set(self.tables) != set(TABLES):
            raise ValueError("Incomplete ZCode history tables")
        sessions = self.tables["session"]
        if len(sessions) != 1 or sessions[0].get("id") != self.session_id:
            raise ValueError("History must contain exactly its source session")
        if sessions[0].get("directory") != self.cwd:
            raise ValueError("History workspace does not match its session")
        if sessions[0].get("task_type") not in {"interactive", "fork"}:
            raise ValueError(
                "Only interactive ZCode sessions and forks can be imported"
            )
        for table, rows in self.tables.items():
            if table != "session" and any(
                row.get("session_id") != self.session_id for row in rows
            ):
                raise ValueError("History contains records from another session")
        messages = {row.get("id") for row in self.tables["message"]}
        if any(row.get("message_id") not in messages for row in self.tables["part"]):
            raise ValueError("History contains orphan message parts")
        return self

    def require_portable(self) -> None:
        """Require referenced attachment bytes and refuse unqualified goal state.

        Runtime entries remain raw provenance. The official stable fork selects
        its own entries and conversation prefix; it does not restore workspace
        checkpoints. Queued inputs are excluded from this archive altogether.
        """
        if self.tables["session_target"]:
            raise ValueError("ZCode goal history transfer is not supported")
        references = set(
            ARTIFACT_REFERENCE.findall(self.model_dump_json(exclude={"artifacts"}))
        )
        artifacts = {artifact.uri for artifact in self.artifacts}
        if artifacts != references or len(artifacts) != len(self.artifacts):
            raise ValueError(
                "ZCode history has missing, duplicate or unreferenced artifacts"
            )
        for row in self.tables["part"]:
            raw = row.get("data")
            if not isinstance(raw, str):
                raise ValueError("Invalid native message part")
            part = json_object.validate_json(raw)
            if not isinstance(part, dict):
                raise ValueError("Invalid native message part")
            metadata = part.get("metadata", {})
            if not isinstance(metadata, dict):
                raise ValueError("Invalid attachment metadata")
            if (
                part.get("type") == "file"
                and metadata.get("storageKind") == "local_ref"
            ):
                raise ValueError(
                    "ZCode local path references are not portable attachment bytes"
                )

    def compactions(self) -> CompactionHistory:
        """Derive completed boundaries from raw parts; retain upstream provenance."""
        parts = self.tables["part"]
        boundaries = []
        for row in parts:
            raw = row.get("data")
            if not isinstance(raw, str):
                raise ValueError("Invalid native message part")
            part = json_object.validate_json(raw)
            boundary = part.get("compactBoundary")
            if part.get("type") != "compaction" or not isinstance(boundary, dict):
                continue
            if part.get("timelineStatus") not in {None, "completed"}:
                continue
            summary_ids = boundary.get("summaryMessageIds", [])
            if not isinstance(summary_ids, list):
                raise ValueError("Invalid compaction summary references")
            summary = []
            for candidate in parts:
                raw_candidate = candidate.get("data")
                if candidate.get("message_id") not in summary_ids or not isinstance(
                    raw_candidate, str
                ):
                    continue
                text = json_object.validate_json(raw_candidate)
                if text.get("type") == "text" and isinstance(text.get("text"), str):
                    summary.append(str(text["text"]))
            trigger = boundary.get("trigger")
            boundaries.append(
                CompactBoundary.model_validate(
                    {
                        "id": boundary.get("boundaryId"),
                        "trigger": trigger
                        if trigger in {"manual", "auto"}
                        else "unknown",
                        "timestamp": row["time_updated"],
                        "summary": "\n".join(summary),
                        "provenance": boundary,
                    }
                )
            )
        return CompactionHistory(boundaries=boundaries)


class HistoryRequest(BaseModel):
    session_id: str


class ForkRequest(BaseModel):
    session_id: str
    cwd: str
    history: NativeHistory | None = None
    entity_id: str | None = None


class ForkResult(BaseModel):
    session_id: str


class CompactBoundary(BaseModel):
    """A completed upstream boundary; effective context membership stays unknown."""

    id: str
    trigger: Literal["manual", "auto", "unknown"]
    timestamp: float = Field(
        description="Native part update time in Unix milliseconds."
    )
    summary: str
    provenance: dict[str, JsonValue] = Field(default_factory=dict)


class CompactionHistory(BaseModel):
    boundaries: list[CompactBoundary]
