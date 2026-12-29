"""ACP v1 client operations confined to the active invocation's workspace."""

import asyncio
import codecs
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import acp
import anyio
from acp import schema
from pydantic import JsonValue
from uuid_utils.compat import uuid7

from octomate.habitat.base import Habitat, ManagedHabitat
from octomate.habitat.reh.commands import RemoteCommands
from octomate.habitat.reh.workspace import RehWorkspaceBackend
from octomate.tentacles.acp.adapter import json_value_adapter


@dataclass
class Terminal:
    habitat: ManagedHabitat
    cwd: str
    request: schema.CreateTerminalRequest
    tmp_dir: PurePosixPath | None = None
    output: str = ""
    truncated: bool = False
    status: schema.TerminalExitStatus | None = None
    failure: Exception | None = None
    stopping: bool = False
    started: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] = field(init=False)

    def append(self, text: str) -> None:
        limit = self.request.output_byte_limit
        limit = 1024 * 1024 if limit is None else limit
        data = (self.output + text).encode()
        if len(data) > limit:
            self.truncated = True
            data = data[-limit:] if limit else b""
        self.output = data.decode("utf-8", errors="ignore")

    async def run(self) -> None:
        decoders = {
            name: codecs.getincrementaldecoder("utf-8")(errors="replace")
            for name in ("stdout", "stderr")
        }

        try:
            client = await self.habitat.rpc()
            env = self.habitat.environment
            if self.tmp_dir is not None:
                env["TMPDIR"] = str(self.tmp_dir)
            env |= {entry.name: entry.value for entry in self.request.env or []}
            async with client.connect(
                str(self.habitat.reh_directory / "node"),
                (self.request.command, *(self.request.args or [])),
                workdir=self.cwd,
                env=env,
                stderr=None,
                stderr_bytes=lambda data: self.append(decoders["stderr"].decode(data)),
                check=False,
                env_allowlist=RemoteCommands.env_allowlist,
            ) as process:
                await process.send_eof()
                self.started.set()
                async for chunk in process:
                    self.append(decoders["stdout"].decode(chunk))
                result = await asyncio.shield(process.exited)
            self.status = schema.TerminalExitStatus(
                signal=result.signal,
                exit_code=result.code,
            )
        except asyncio.CancelledError:
            # The RPC process context finishes child cleanup before cancellation returns.
            self.status = schema.TerminalExitStatus()
        except Exception as error:
            self.failure = error
        finally:
            for decoder in decoders.values():
                self.append(decoder.decode(b"", final=True))
            self.started.set()

    def check(self) -> None:
        if self.failure is not None:
            raise self.failure

    async def kill(self) -> None:
        if not self.task.done() and self.status is None and not self.stopping:
            self.stopping = True
            self.task.cancel()
        await asyncio.shield(self.task)


@dataclass
class AcpWorkspace:
    habitat: ManagedHabitat
    cwd: str
    additional_dirs: tuple[str, ...] = field(default=(), kw_only=True)
    tmp_dir: PurePosixPath | None = field(default=None, kw_only=True)
    filesystem: RehWorkspaceBackend = field(init=False)

    session_id: str | None = None
    terminals: dict[str, Terminal] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.filesystem = self.habitat.workspace_backend(self.cwd)

    async def path(self, path: str) -> str:
        if not PurePosixPath(path).is_absolute():
            raise acp.RequestError.invalid_params(
                {"reason": "Workspace paths must be absolute"}
            )
        resolved = await self.habitat.realpath(path)
        if not any(
            PurePosixPath(resolved).is_relative_to(root)
            for root in (self.cwd, *self.additional_dirs)
        ):
            raise acp.RequestError.invalid_params(
                {"reason": "Path is outside the session workspace"}
            )
        return resolved

    async def handle(self, method: str, params: JsonValue | None) -> JsonValue:
        request: (
            schema.ReadTextFileRequest
            | schema.WriteTextFileRequest
            | schema.CreateTerminalRequest
            | schema.TerminalOutputRequest
            | schema.WaitForTerminalExitRequest
            | schema.KillTerminalRequest
            | schema.ReleaseTerminalRequest
        )
        match method:
            case "fs/read_text_file":
                request = schema.ReadTextFileRequest.model_validate(params)
            case "fs/write_text_file":
                request = schema.WriteTextFileRequest.model_validate(params)
            case "terminal/create":
                request = schema.CreateTerminalRequest.model_validate(params)
            case "terminal/output":
                request = schema.TerminalOutputRequest.model_validate(params)
            case "terminal/wait_for_exit":
                request = schema.WaitForTerminalExitRequest.model_validate(params)
            case "terminal/kill":
                request = schema.KillTerminalRequest.model_validate(params)
            case "terminal/release":
                request = schema.ReleaseTerminalRequest.model_validate(params)
            case _:
                raise acp.RequestError.method_not_found(method)
        if self.session_id is None or request.session_id != self.session_id:
            raise acp.RequestError.invalid_params({"reason": "Unknown session"})
        match request:
            case schema.ReadTextFileRequest():
                if request.line == 0:
                    raise acp.RequestError.invalid_params(
                        {"reason": "Line numbers start at one"}
                    )
                data = await self.filesystem.read_bytes(await self.path(request.path))
                text = data.decode("utf-8")
                start = (request.line or 1) - 1
                lines = text.splitlines(keepends=True)
                return {
                    "content": "".join(
                        lines[
                            start : None
                            if request.limit is None
                            else start + request.limit
                        ]
                    )
                }
            case schema.WriteTextFileRequest():
                await self.filesystem.write_bytes(
                    await self.path(request.path), request.content.encode()
                )
                return {}
            case schema.CreateTerminalRequest():
                terminal = Terminal(
                    self.habitat,
                    await self.path(request.cwd or self.cwd),
                    request,
                    tmp_dir=self.tmp_dir,
                )
                terminal_id = str(uuid7())
                self.terminals[terminal_id] = terminal
                terminal.task = asyncio.create_task(terminal.run())
                await terminal.started.wait()
                terminal.check()
                return {"terminalId": terminal_id}
        terminal = self.terminals.get(request.terminal_id)
        if terminal is None:
            raise acp.RequestError.invalid_params({"reason": "Unknown terminal"})
        match request:
            case schema.ReleaseTerminalRequest():
                await terminal.kill()
                del self.terminals[request.terminal_id]
                return {}
            case schema.KillTerminalRequest():
                await terminal.kill()
                terminal.check()
                return {}
            case schema.WaitForTerminalExitRequest():
                await asyncio.shield(terminal.task)
                terminal.check()
                if terminal.status is None:
                    raise RuntimeError("Terminal stopped without exit status")
                return json_value_adapter.validate_python(
                    terminal.status.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    )
                )
            case schema.TerminalOutputRequest():
                terminal.check()
                return json_value_adapter.validate_python(
                    schema.TerminalOutputResponse(
                        output=terminal.output,
                        truncated=terminal.truncated,
                        exit_status=terminal.status,
                    ).model_dump(mode="json", by_alias=True, exclude_none=True)
                )
        raise acp.RequestError.method_not_found(method)

    async def close(self) -> None:
        with anyio.CancelScope(shield=True):
            await asyncio.gather(
                *(terminal.kill() for terminal in self.terminals.values())
            )
        self.terminals.clear()


@asynccontextmanager
async def workspace(
    habitat: Habitat | None,
    cwd: str,
    *,
    additional_dirs: tuple[str, ...] = (),
    tmp_dir: PurePosixPath | None = None,
) -> AsyncGenerator[AcpWorkspace | None]:
    if not isinstance(habitat, ManagedHabitat):
        yield None
        return
    async with habitat.scope(
        Path(cwd), additional_dirs=tuple(Path(path) for path in additional_dirs)
    ) as scoped:
        client = AcpWorkspace(
            scoped,
            str(scoped.host_path),
            additional_dirs=additional_dirs,
            tmp_dir=tmp_dir,
        )
        try:
            yield client
        finally:
            await client.close()
