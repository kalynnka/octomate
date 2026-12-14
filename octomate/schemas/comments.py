"""File and diff annotations carried by a human review."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import UUID7, BaseModel, ConfigDict, Discriminator, Field, model_validator


class CommentRange(BaseModel):
    start: int = Field(gt=0, strict=True)
    end: int = Field(gt=0, strict=True)
    excerpt: str

    @model_validator(mode="after")
    def check_lines(self) -> Self:
        if self.end - self.start != self.excerpt.count("\n"):
            raise ValueError("Review lines must match the quoted excerpt")
        return self

    def __str__(self) -> str:
        return str(self.start) if self.start == self.end else f"{self.start}-{self.end}"


class FileRange(CommentRange):
    side: Literal["file"]


class DiffRange(CommentRange):
    side: Literal["old", "new"]


class CommentNote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    revision: str
    comment: str


class FileComment(CommentNote):
    model_config = ConfigDict(serialize_by_alias=True, validate_by_name=True)

    source: Literal["file"]
    workspace_path: str | None = Field(
        default=None, alias="workspacePath", exclude_if=lambda value: value is None
    )
    range: FileRange | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def target(self) -> tuple[str, str]:
        return self.workspace_path or self.path, self.source


class DiffComment(CommentNote):
    range: DiffRange | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    def describe_side(self, source: str) -> str:
        return f"{source} {self.range.side}" if self.range else source


class GitReviewTarget(BaseModel):
    volume: UUID7
    repository: str
    path: str
    original: str | None
    scope: Literal["staged", "unstaged", "untracked", "conflict"]

    @property
    def relative_path(self) -> str:
        return self.path if self.repository == "." else f"{self.repository}/{self.path}"


class GitComment(DiffComment):
    source: Literal["git"]
    git: GitReviewTarget
    context: Literal[3, 20]

    @model_validator(mode="after")
    def check_path(self) -> Self:
        if self.path != f"/{self.git.volume}/{self.git.relative_path}":
            raise ValueError("Review path must match the Git change")
        return self

    @property
    def target(self) -> tuple[str, str]:
        description = f"{self.describe_side(self.git.scope)}, volume {self.git.volume}"
        if self.git.original:
            description += f", renamed from {self.git.original}"
        return self.git.relative_path, description


class AgentEditComment(DiffComment):
    source: Literal["agent"]
    time: str

    @property
    def target(self) -> tuple[str, str]:
        return self.path, self.describe_side(f"agent edit {self.time}")


CommentData = Annotated[
    FileComment | GitComment | AgentEditComment, Discriminator("source")
]
