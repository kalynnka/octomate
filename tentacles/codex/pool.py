"""Retained Codex connections, notification readers, and thread routing."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine
from dataclasses import replace
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import anyio
from openai_codex import CodexConfig

from octomate.config.habitat import HabitatMode
from octomate.habitat import (
    HabitatError,
    ManagedHabitat,
    NativeHabitat,
)
from octomate.habitat.base import Habitat
from octomate.telemetry import codex_logfire, octomate_trace_environment
from octomate.types.json import JsonObject
from tentacles.codex.client import RequestHandler, SharedCodex

if TYPE_CHECKING:
    from openai import AsyncOpenAI

    from octomate.inference.base import Provider


class CodexClientPool:
    """Own core discovery and clients scoped to a managed habitat or native user home."""

    agent_id: str
    core_client: SharedCodex
    config: CodexConfig  # Launch settings shared by all clients.
    host_config: CodexConfig  # Host-side exporters can use the server's write token.
    # Indexed by habitat ID or native home, execution mode and provider.
    habitat_clients: dict[tuple[str, HabitatMode, str | None], SharedCodex]
    thread_routes: dict[
        str, SharedCodex
    ]  # References to clients, including closed ones.
    notification_readers: dict[SharedCodex, asyncio.Task[None]]
    creation_lock: asyncio.Lock
    instrument: bool
    handle_request: RequestHandler
    watch_notifications: Callable[[SharedCodex], Coroutine[None, None, None]] | None

    def __init__(
        self,
        config: CodexConfig,
        *,
        handler: RequestHandler,
        instrument: bool,
        handle_request: RequestHandler,
        host_executable: Path | None = None,
        provider: Provider[AsyncOpenAI] | None = None,
        agent_id: str = "codex",
    ) -> None:
        self.agent_id = agent_id
        self.config = config
        if host_executable is not None:
            config = replace(config, codex_bin=str(host_executable))
        if instrument and (exporter := octomate_trace_environment()) is not None:
            config = replace(
                config,
                env={**(config.env or {}), **exporter.as_env()},
                config_overrides=(
                    *config.config_overrides,
                    "otel.trace_exporter.otlp-http.endpoint="
                    + json.dumps(exporter.endpoint),
                    'otel.trace_exporter.otlp-http.protocol="binary"',
                ),
            )
        self.host_config = config
        self.core_client = SharedCodex(
            config, handler=handler, instrument=instrument, provider=provider
        )
        self.habitat_clients = {}
        self.thread_routes = {}
        self.notification_readers = {}
        self.creation_lock = asyncio.Lock()
        self.instrument = instrument
        self.handle_request = handle_request
        self.watch_notifications = None
        self.core_client.transport.thread_opened = partial(
            self.bind_thread, self.core_client
        )

    @property
    def running(self) -> bool:
        reader = self.notification_readers.get(self.core_client)
        return reader is not None and not reader.done()

    def bind_thread(self, client: SharedCodex, thread_id: str) -> None:
        """Bind a thread to its selected client, rejecting another live owner."""
        previous = self.thread_routes.get(thread_id)
        if (
            previous is not None
            and previous is not client
            and not previous.transport.closing
        ):
            raise ValueError(
                "Codex thread is already open in another habitat or provider"
            )
        self.thread_routes[thread_id] = client

    async def start(
        self,
        *,
        watch_notifications: Callable[[SharedCodex], Coroutine[None, None, None]],
    ) -> None:
        self.watch_notifications = watch_notifications
        self.notification_readers[self.core_client] = await self.start_client(
            self.core_client
        )

    async def start_client(self, client: SharedCodex) -> asyncio.Task[None]:
        if self.watch_notifications is None:
            raise RuntimeError("Codex runtime is not running")
        starting = asyncio.create_task(client.__aenter__())
        try:
            await asyncio.shield(starting)
        except BaseException:
            with anyio.CancelScope(shield=True):
                await asyncio.gather(starting, return_exceptions=True)
                await client.close()
            raise
        return asyncio.create_task(self.watch_notifications(client))

    async def close(self) -> None:
        # Closing the transports releases the SDKs' blocking notification reads.
        readers = list(self.notification_readers.values())
        self.notification_readers.clear()
        await asyncio.gather(
            self.core_client.close(),
            *(client.close() for client in self.habitat_clients.values()),
        )
        await asyncio.gather(*readers)
        self.habitat_clients.clear()
        self.thread_routes.clear()

    @codex_logfire.instrument("codex.acquire", extract_args=["thread_id"])
    async def acquire(
        self,
        habitat: Habitat | None = None,
        *,
        home: Path | PurePosixPath | None = None,
        env: dict[str, str] | None = None,
        thread_id: str | None = None,
        provider: Provider[AsyncOpenAI] | None = None,
    ) -> SharedCodex:
        """Select a client without claiming the source thread of a provider fork."""
        owner = self.thread_routes.get(thread_id) if thread_id is not None else None
        if isinstance(habitat, NativeHabitat) and (
            profile := habitat.host_profiles.get(self.agent_id)
        ):
            if (self.config.env or {}).get("CODEX_HOME") != str(profile):
                raise ValueError("Codex host profile differs from the discovery client")
            home = None
            if env is not None and "CODEX_HOME" in env:
                env = {key: value for key, value in env.items() if key != "CODEX_HOME"}
        if home is not None:
            # The CLI initializes its default home; an explicit missing CODEX_HOME
            # is rejected before startup. Clear inherited host overrides.
            env = {**(env or {}), "HOME": str(home), "CODEX_HOME": ""}
        native_home = (
            (str(home) if home is not None else (env or {}).get("CODEX_HOME"))
            if habitat is not None and not isinstance(habitat, ManagedHabitat)
            else None
        )
        if not isinstance(habitat, ManagedHabitat) and native_home is None:
            client = (
                owner if habitat is None and owner is not None else self.core_client
            )
            if (
                habitat is not None or provider is not None
            ) and provider != client.provider:
                raise ValueError("Codex client belongs to another provider")
            if (
                owner is not None
                and owner is not client
                and not owner.transport.closing
            ):
                raise ValueError("Codex thread is already open in another habitat")
            return client
        if self.watch_notifications is None:
            raise RuntimeError("Codex runtime is not running")
        name = (
            habitat.id
            if isinstance(habitat, ManagedHabitat)
            else f"native:{native_home}"
        )
        mode = habitat.mode if habitat is not None else "native"
        key = (name, mode, provider.key if provider is not None else None)
        async with self.creation_lock:
            if owner is not None and not owner.transport.closing:
                # A provider fork may read the source only within the same profile and mode.
                source = (name, mode, owner.provider.key if owner.provider else None)
                if self.habitat_clients.get(source) is not owner:
                    raise ValueError("Codex thread is already open in another habitat")
            existing = self.habitat_clients.get(key)
            codex_logfire.info(
                "Acquire Codex client in {habitat}",
                habitat=name,
                reused=existing is not None and not existing.transport.closing,
                thread_id=thread_id,
            )
            if existing is not None and not existing.transport.closing:
                return existing
            if existing is not None:
                await self.notification_readers[existing]
            # The home volume outlives each invocation's workspace checkout.
            if env is None:
                raise ValueError("A new habitat client requires its environment")
            codex_home = (
                PurePosixPath(env["CODEX_HOME"])
                if env.get("CODEX_HOME")
                else PurePosixPath(env["HOME"]) / ".codex"
            )
            cwd = str(codex_home.parent)
            guest = mode == "hosted"
            config = self.config if guest else self.host_config
            if (
                guest
                and isinstance(habitat, ManagedHabitat)
                and habitat.host_executables
            ):
                config = replace(config, codex_bin=self.host_config.codex_bin)
            overrides = (
                *config.config_overrides,
                f"sqlite_home={json.dumps(str(codex_home))}",
                "features.memories=true",
                "memories.generate_memories=true",
                "memories.use_memories=true",
            )
            workspace = mode == "workspace"
            if not guest:
                environments = anyio.Path(codex_home) / "environments.toml"
                # Earlier workspace clients persisted their process-only policy here.
                if (
                    await environments.exists()
                    and await environments.read_text() == "include_local = false\n"
                ):
                    await environments.unlink()
                if workspace and await environments.exists():
                    raise HabitatError(
                        "Workspace Codex requires no persistent environments.toml; "
                        "its executor is provided by the habitat"
                    )
            config = replace(
                config,
                cwd=cwd,
                env={
                    **(config.env or {}),
                    **env,
                    "CODEX_EXEC_SERVER_URL": "none" if workspace else "",
                },
                config_overrides=overrides,
            )

            async def handle(method: str, params: JsonObject | None) -> JsonObject:
                requested_thread = (params or {}).get("threadId")
                if (
                    not isinstance(requested_thread, str)
                    or self.thread_routes.get(requested_thread) is not client
                ):
                    raise ValueError(
                        "Codex request belongs to no thread in this habitat"
                    )
                return await self.handle_request(method, params)

            client = SharedCodex(
                config,
                handler=handle,
                provider=provider,
                instrument=self.instrument,
                habitat=habitat if isinstance(habitat, ManagedHabitat) else None,
            )
            client.transport.thread_opened = partial(self.bind_thread, client)
            self.notification_readers[client] = await self.start_client(client)
            self.habitat_clients[key] = client
            if existing is not None:
                self.notification_readers.pop(existing)
            return client
