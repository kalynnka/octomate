---
title: Build a Habitat Provider
description: Implementing a new Habitat provider — ManagedHabitat, WorkspaceHabitat vs HostedHabitat, volume mounts, profile isolation, process execution, and REH support.
---

A `Habitat` is the execution environment behind an agent run: persistent `Project Volume`s + isolated `Sandbox` for the agent, and `REH` (Remote Extension Host) for human inspection and IDE attachment.

Read [Habitats & Volumes](/en/concepts/architecture/habitats-and-volumes/) first to understand the volume layout and credential-isolation invariants.

## 1. Pick the right base class

`octomate/habitat/base.py` defines three layers:

| Base class | `HabitatType` | Use when |
|---|---|---|
| `Habitat` | — | Core abstract contract (volumes, `REH` lifecycle, `bootstrap`, `run`, `stop`) |
| `WorkspaceHabitat` (extends `ManagedHabitat`) | `workspace` | Host-local confinement scoped per workspace invocation (like `native` or `SRT`) |
| `HostedHabitat` (extends `ManagedHabitat`) | `hosted` | Out-of-process container or microVM hosting complete harnesses (like `SBX`) |

Both `WorkspaceHabitat` and `HostedHabitat` inherit `ManagedHabitat`, which already implements `prepare` (handling private profile volumes vs shared volumes), `workspace_backend`, `mkdir`, `resident`, `run`, and `realpath` over the habitat's `REH` RPC channel.

## 2. Core invariants you must uphold

1. **Volumes are independent of the core host.** Never assume the core process can read or write a habitat's filesystem directly. Deliver data across the habitat boundary via storage references or `REH` RPC, and resolve destination paths inside the habitat.
2. **Enforce `profiles/` isolation.** `Habitat.mount_key(volume)` rejects any profile volume whose `provider` does not match `self.config.provider` (`HabitatError`). `ManagedHabitat.prepare_profile` verifies the profile belongs to `self.user_id` and has no symlink escapes. Hosted providers like `SBX` must **never** mount another habitat's `profiles/` directory.
3. **Preserve data on `stop()`.** Stopping a habitat releases live processes, sockets, and `REH` tasks while keeping persistent `Project`, `Home`, `Environment`, and `Attachment` volumes intact.

## 3. Methods to implement

### Common (`ManagedHabitat` subclasses)

| Member | Responsibility |
|---|---|
| `id` (property) | Stable identifier for this habitat instance |
| `start_runtime()` | Start or verify the underlying runtime before mounting volumes or starting `REH` |
| `reh_directory` (property) | `PurePosixPath` inside the habitat where the `REH` binary and `node` live |
| `prepare_reh()` | Install or verify `REH` inside the habitat and return `RehPaths` (command + optional Unix socket path) |
| `bootstrap(*command, workdir, env)` | Async context manager attaching duplex stdio to a process inside the habitat (used to launch `REH` and volume mount scripts) |
| `stop()` | Tear down `REH` (`await self.stop_reh()`) and release runtime resources without deleting persistent volumes |

### `WorkspaceHabitat` additions

- `scope(cwd, *, additional_dirs=(), read_only=False, read_paths=(), state_paths=(), required_credentials=frozenset())`: async context manager preparing a workspace-scoped execution boundary and reaping its processes on exit. Enforce `protected_paths` (denying access to private profiles unless explicitly granted via `required_credentials`).
- `command_prefix()`: returns the argv prefix used by host-side harnesses (like `Codex` or `DeepSeek`) to launch confined commands. Startup failures must include the `'habitat-execution-start:'` marker.

### `HostedHabitat` additions

- `remove()`: permanently delete the hosted VM/container instance while preserving mounted host volumes.
- `publish(port)`: async context manager exposing a guest TCP port to core (used automatically by `Habitat` to bridge `REH` over WebSocket when no shared Unix socket exists).

## 4. `REH` lifecycle comes built in

`Habitat` manages `REH` startup, listener banner parsing (`Extension host agent listening on ...`), lazy RPC client acquisition (`await self.rpc()`), and shielded shutdown (`stop_reh()`). You only provide `prepare_reh()`, `reh_directory`, `bootstrap(...)`, and (for `HostedHabitat`) `publish(port)`.

Once `REH` is up, `ManagedHabitat` automatically provides:

- `workspace_backend(cwd)` → `RehWorkspaceBackend` for file browsing, search, and Git diffs in `Trunkline`.
- `run(command, workdir=...)` → `RemoteCommands` with clean partial-output handling and cancellation tree reaping.
- `resident(*command, workdir=...)` → duplex stdio transport through `REH` for persistent agent harnesses.

## 5. Register & verify

1. Add a config variant in `octomate/config/habitat.py` with a unique `provider` literal.
2. Wire construction into `HabitatManager` (`octomate/managers/habitat.py`).
3. Verify isolation:
   - Mount & read/write inside the workspace succeeds.
   - Outside reads/writes and symlink escapes fail.
   - Another user's or provider's `profiles/` volume is rejected with `HabitatError`.
   - `stop()` cleans up `REH` and child processes without deleting volume contents.

See [API Reference: Habitats & Volumes](/en/api/habitats/) and [API Reference: Providers](/en/api/habitats/providers/).
