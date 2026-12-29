"""Claude's native control protocol over a process inside a habitat."""

import logging
import os
import shutil
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

import anyio
from anyio import to_thread
from anyio.abc import ByteStream
from anyio.streams.buffered import BufferedByteReceiveStream
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, Transport
from claude_agent_sdk._internal.permissions import configure_can_use_tool
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from claude_agent_sdk._version import __version__ as SDK_VERSION
from opentelemetry import propagate
from pydantic import TypeAdapter, ValidationError

from octomate.config.agents.claude import CLAUDE_CREDENTIALS
from octomate.fibers import MAX_FRAME_BYTES, FiberError
from octomate.habitat import HabitatError, HostedHabitat, ManagedHabitat
from octomate.habitat.base import ProxidCredential
from octomate.types.json import JsonObject

message_adapter = TypeAdapter(JsonObject)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def workspace(
    owner: ManagedHabitat,
    options: ClaudeAgentOptions,
    *,
    use_login: bool,
    tmp_dir: PurePosixPath | None = None,
) -> AsyncGenerator[tuple[ManagedHabitat, ClaudeAgentOptions]]:
    """Confine the whole CLI to its workspace while retaining Claude session state.

    Native tool permissions remain Claude's responsibility. This outer policy
    also confines its file tools and children without nesting its Bash sandbox.
    """
    if options.cwd is None:
        raise ValueError("Workspace-scoped Claude runs require a workspace")
    config = options.env.get("CLAUDE_CONFIG_DIR")
    if not config:
        raise HabitatError(
            "Workspace-scoped Claude runs require an owner session directory"
        )
    state = Path(await anyio.Path(config).resolve())
    credential = PurePosixPath(CLAUDE_CREDENTIALS)
    if options.cli_path is None:
        binary = await to_thread.run_sync(SubprocessCLITransport("", options)._find_cli)
    else:
        binary = await to_thread.run_sync(shutil.which, str(options.cli_path))
        if binary is None:
            raise HabitatError("Configured Claude executable was not found")
    executable = Path(await anyio.Path(os.fsdecode(binary)).resolve())
    async with owner.scope(
        Path(os.fsdecode(options.cwd)),
        additional_dirs=tuple(Path(path) for path in options.add_dirs),
        read_paths=(executable.parent,),
        state_paths=(state,),
        # Claude authenticates inside the same boundary as its native tools.
        required_credentials=frozenset({credential}) if use_login else frozenset(),
    ) as habitat:
        # SRT can block creation of .claude itself even when Claude can write inside it.
        await anyio.Path(state).mkdir(mode=0o700, exist_ok=True)
        runtime = habitat.environment
        scoped = replace(
            options,
            cli_path=str(executable),
            # Claude anchors absolute permission rules at //.
            disallowed_tools=[
                *options.disallowed_tools,
                f"Read(/{state / credential.name})",
                f"Edit(/{state / credential.name})",
            ],
            env={
                **options.env,
                "HOME": runtime["HOME"],
                "TMPDIR": str(tmp_dir or runtime["TMPDIR"]),
                "CLAUDE_CODE_TMPDIR": runtime["TMPDIR"],
            },
        )
        yield habitat, scoped


@dataclass
class HabitatTransport(Transport):
    """A duplex SDK connection; the caller owns the guest process and the habitat."""

    stream: ByteStream
    max_frame_bytes: int = MAX_FRAME_BYTES
    reader: BufferedByteReceiveStream = field(init=False)
    ready: bool = field(default=False, init=False)
    input_ended: bool = field(default=False, init=False)
    writing: anyio.Lock = field(default_factory=anyio.Lock, init=False)

    def __post_init__(self) -> None:
        self.reader = BufferedByteReceiveStream(self.stream)

    async def connect(self) -> None:
        self.ready = True

    def is_ready(self) -> bool:
        return self.ready

    async def write(self, data: str) -> None:
        async with self.writing:
            await self.stream.send(data.encode())

    async def end_input(self) -> None:
        async with self.writing:
            await self.stream.send_eof()
            self.input_ended = True

    async def read_messages(self) -> AsyncIterator[JsonObject]:
        while True:
            try:
                frame = await self.reader.receive_until(b"\n", self.max_frame_bytes + 1)
            except anyio.IncompleteRead:
                if self.reader.buffer:
                    raise FiberError("Incomplete Claude protocol frame") from None
                if not self.input_ended:
                    raise FiberError("Claude protocol stream closed") from None
                return
            except anyio.DelimiterNotFound:
                raise FiberError(
                    "Claude protocol frame exceeds the size limit"
                ) from None
            if len(frame) > self.max_frame_bytes:
                raise FiberError("Claude protocol frame exceeds the size limit")
            try:
                yield message_adapter.validate_json(frame)
            except ValidationError:
                raise FiberError("Invalid Claude protocol frame") from None

    async def close(self) -> None:
        self.ready = False
        await self.stream.aclose()

    @classmethod
    @asynccontextmanager
    async def client(
        cls,
        habitat: HostedHabitat,
        options: ClaudeAgentOptions,
        *,
        credential: ProxidCredential | None = None,
    ) -> AsyncGenerator[ClaudeSDKClient]:
        """Run the CLI in a habitat the caller holds; option paths refer to the guest."""
        if options.cwd is None:
            raise ValueError("Habitat Claude runs require a guest workspace")
        command_options = replace(
            configure_can_use_tool(options),
            cli_path=options.cli_path or "claude",
        )
        # Reuse the pinned SDK's flag mapping for its native control protocol.
        command = SubprocessCLITransport("", command_options)._build_command()
        env = {
            "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
            **options.env,
            "CLAUDE_AGENT_SDK_VERSION": SDK_VERSION,
            "CLAUDE_CODE_SDK_READS_SESSION_STATE": "1",
            "PWD": str(options.cwd),
        }
        env.pop("CLAUDE_AGENT_SDK_DERIVED_CLIENT_APP", None)
        if options.client_app is not None:
            env["CLAUDE_AGENT_SDK_CLIENT_APP"] = options.client_app
        if options.enable_file_checkpointing:
            env["CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"] = "true"
        carrier: dict[str, str] = {}
        try:
            propagate.inject(carrier)
        except Exception:
            logger.debug("Claude trace context propagation failed", exc_info=True)
        if "traceparent" in carrier:
            env.update(
                (key.upper(), value)
                for key, value in carrier.items()
                if key.upper() not in options.env
            )

        def on_stderr(line: str) -> None:
            line = line.rstrip()
            if line and options.stderr is not None:
                try:
                    options.stderr(line)
                except Exception:
                    logger.debug("Claude stderr callback failed", exc_info=True)

        async with habitat.resident(
            *command,
            workdir=str(options.cwd),
            env=env,
            credential=credential,
            stderr=on_stderr if options.stderr is not None else None,
        ) as stream:
            transport = cls(
                stream, max_frame_bytes=options.max_buffer_size or MAX_FRAME_BYTES
            )
            async with ClaudeSDKClient(options=options, transport=transport) as client:
                yield client
                # Keep the SDK reader alive until Claude finishes its exit hooks.
                if not transport.input_ended:
                    await transport.end_input()
                async for _ in client.receive_messages():
                    pass
