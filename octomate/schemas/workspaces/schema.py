"""Workspace filesystem, Git and search request and response types."""

from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field, TypeAdapter

from octomate.habitat.reh.client import RpcModel
from octomate.habitat.reh.filesystem import OpenOptions, ReadStreamOptions, WriteOptions


class WorkspaceResource(BaseModel):
    scheme: Literal["vscode-remote"]
    authority: Literal["octomate"]
    path: str = Field(
        description="Virtual absolute path: /<volume UUID>/<relative path>."
    )
    query: str = ""
    fragment: str = ""


class RelativePattern(BaseModel):
    base: str
    pattern: str


class WatchOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    recursive: bool
    excludes: list[str] = Field(default_factory=list)
    includes: list[str | RelativePattern] | None = None
    filter: int | None = Field(default=None, ge=0, le=14)
    correlationId: int | None = None


type Nonnegative = Annotated[int, Field(ge=0, strict=True)]
attach_adapter = TypeAdapter(
    Annotated[
        dict[Literal["thread_id", "project_id"], UUID7],
        Field(min_length=1, max_length=1),
    ]
)
write_adapter = TypeAdapter(tuple[WorkspaceResource, bytes, WriteOptions])
open_adapter = TypeAdapter(tuple[WorkspaceResource, OpenOptions])
read_adapter = TypeAdapter(tuple[Nonnegative, Nonnegative, Nonnegative])
chunk_write_adapter = TypeAdapter(
    tuple[Nonnegative, Nonnegative, bytes, Nonnegative, Nonnegative]
)
close_adapter = TypeAdapter(tuple[Nonnegative])
watch_adapter = TypeAdapter(tuple[str, str | int, WorkspaceResource, WatchOptions])
unwatch_adapter = TypeAdapter(tuple[str, str | int])
watch_session_adapter = TypeAdapter(tuple[str])
stream_adapter = TypeAdapter(tuple[WorkspaceResource, ReadStreamOptions])
volume_adapter = TypeAdapter(UUID7)
reference_adapter = TypeAdapter(tuple[str, WorkspaceResource | None])


def validate_path(path: str) -> None:
    if "\x00" in path or len(path.encode()) > 4096:
        raise PermissionError("Invalid repository path")
    if any(part in {"", ".", "..", ".git"} for part in path.split("/")):
        raise PermissionError("Invalid repository path")


class GitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repository: str
    scope: Literal["staged", "unstaged", "untracked", "conflict"]

    def validate_repository(self) -> None:
        if "/" in self.repository or self.repository == ".worktrees":
            raise PermissionError("Invalid repository directory")
        if self.repository != ".":
            validate_path(self.repository)


class DiffRequest(GitRequest):
    path: str
    original: str | None = None
    context: Literal[3, 20] = 3

    def validate_paths(self) -> None:
        self.validate_repository()
        if self.original is not None and self.scope != "staged":
            raise ValueError("Only staged renames have a source path")
        validate_path(self.path)
        if self.original is not None:
            validate_path(self.original)


class GitUpdate(GitRequest):
    action: Literal["stage", "unstage", "discard"]
    paths: list[str]

    def validate_paths(self) -> None:
        self.validate_repository()
        if not self.paths or len(self.paths) > 10_000:
            raise ValueError("Invalid change selection")
        match self.action:
            case "stage":
                valid = self.scope in {"unstaged", "untracked"} or (
                    self.scope == "conflict" and len(self.paths) == 1
                )
            case "unstage":
                valid = self.scope == "staged"
            case "discard":
                valid = self.scope in {"unstaged", "untracked"} and len(self.paths) == 1
        if not valid:
            raise PermissionError("Invalid Git operation for this section")
        for path in self.paths:
            validate_path(path)


changes_args = TypeAdapter(tuple[UUID7])
ignored_args = TypeAdapter(tuple[UUID7, str])
diff_args = TypeAdapter(tuple[UUID7, DiffRequest])
update_args = TypeAdapter(tuple[UUID7, GitUpdate])


type Glob = Annotated[
    str, Field(min_length=1, max_length=256, pattern=r"^[^\x00{}()]+$")
]


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    query: str = Field(min_length=1, max_length=256, pattern=r"^[^\r\n\x00]+$")
    case_sensitive: bool = False
    include: list[Glob] = Field(default_factory=list, max_length=32)
    exclude: list[Glob] = Field(default_factory=list, max_length=32)


class SearchMatch(RpcModel):
    type: Literal["match"]
    resource: WorkspaceResource
    line: int = Field(ge=1)
    start: int = Field(ge=0, description="Zero-based UTF-16 column in the source line.")
    end: int = Field(ge=1, description="Exclusive UTF-16 column in the source line.")
    preview: str
    preview_start: int = Field(
        ge=0, description="UTF-16 column where the preview begins."
    )


class SearchComplete(RpcModel):
    type: Literal["complete"]
    matches: int = Field(ge=0)
    files: int = Field(ge=0)
    oversized: int = Field(ge=0)
    max_file_bytes: int = Field(gt=0)
    truncated: bool


type SearchEvent = Annotated[SearchMatch | SearchComplete, Field(discriminator="type")]
search_event = TypeAdapter(SearchEvent)
