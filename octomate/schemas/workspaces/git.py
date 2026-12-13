"""Git operations scoped to the selected workspace volumes."""

import errno
from pathlib import Path
from typing import Literal

from pydantic import UUID7, BaseModel, ConfigDict, TypeAdapter
from pydantic_ai.workspaces import WorkspaceOutputLimitError, WorkspaceUnavailableError

from octomate.habitat import reh
from octomate.habitat.reh.client import RpcValue, json_adapter
from octomate.schemas.workspaces.filesystem import WorkspaceFileSystem

script = Path(reh.__file__).with_name("git.ts").read_text()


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


async def git_call(
    filesystem: WorkspaceFileSystem, command: str, args: RpcValue, *, worktree: bool
) -> RpcValue:
    match command:
        case "changes":
            (volume,) = changes_args.validate_python(args)
            request = "null"
        case "ignored":
            volume, directory = ignored_args.validate_python(args)
            if directory != ".":
                validate_path(directory)
            request = json_adapter.dump_json({"directory": directory}).decode()
        case "diff":
            volume, diff = diff_args.validate_python(args)
            diff.validate_paths()
            request = diff.model_dump_json()
        case "update":
            filesystem.require_write()
            volume, update = update_args.validate_python(args)
            update.validate_paths()
            request = update.model_dump_json()
            if len(request.encode()) > 120 * 1024:
                raise OSError(errno.EFBIG, "Git selection exceeds the argument limit")
        case _:
            raise ValueError("Unsupported Git command")
    if volume not in filesystem.roots:
        raise PermissionError("Volume is not selected by this workspace")
    habitat = filesystem.habitat
    limit = min(2**20, filesystem.max_message_bytes // 4)
    try:
        result = await habitat.run(
            [
                str(habitat.reh_directory / "node"),
                "--input-type=module-typescript",
                "-e",
                script,
                "--",
                "worktree" if worktree else "root",
                request,
                str(limit),
            ],
            workdir=filesystem.roots[volume],
            timeout=15,
        )
    except WorkspaceOutputLimitError as error:
        raise OSError(errno.EFBIG, "Git output exceeds the review limit") from error
    match result.exit_code:
        case 0 if len(result.stdout.encode()) <= limit:
            return json_adapter.validate_json(result.stdout)
        case 0 | 3:
            raise OSError(errno.EFBIG, "Git output exceeds the review limit")
        case 2:
            raise PermissionError("Unsupported repository or file")
        case _:
            raise WorkspaceUnavailableError("Git review failed")
