"""Manage dual-target debug attachment for native Codex and Claude hooks.

Installs a stable shim once under `~/.config/octomate/debug/` so switching debug
attachment on/off or between checkouts never rewrites `~/.codex/hooks.json` or
`~/.claude/settings.json` (and never forces Codex to re-confirm hooks).

Primary hook and transcript delivery always uses the maintainer's own standard
Octomate client configuration (`~/.config/octomate/cli.toml`, `./.octomate/cli.toml`,
or `OCTOMATE_CLI_*`). When debug attachment is enabled, events and transcript tails
also fan out to the debug instance named in `cli.debug.toml` using this checkout's
`.venv`.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import TypedDict

type JsonValue = (
    bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None
)

DEBUG_DIR_ENV = "OCTOMATE_DEBUG_DIR"
SHIM_SOURCE = Path(__file__).resolve().with_name("debug_hook_shim.py")
HOOK_TIMEOUT = 10

CODEX_HOOK_PATH = "/hooks/codex"
CODEX_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "Stop",
    "SubagentStart",
    "SubagentStop",
)
CODEX_LAUNCHER_EVENTS = ("SessionStart", "UserPromptSubmit", "SubagentStop")

CLAUDE_HOOK_PATH = "/hooks/claude"
CLAUDE_EVENTS = (
    "UserPromptSubmit",
    "Stop",
    "SessionEnd",
    "SubagentStart",
    "SubagentStop",
)
CLAUDE_LAUNCHER_EVENTS = ("UserPromptSubmit",)
CLAUDE_TELEPORT_MATCHER = "mcp__.*__gateway_teleport"


class RuntimePaths(TypedDict):
    python: str
    cli: str
    emit: str
    launch: str


class DebugState(TypedDict):
    enabled: bool
    workspace: str
    debug_config: str
    python: str
    cli: str
    emit: str
    launch: str


def debug_dir() -> Path:
    override = os.environ.get(DEBUG_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "octomate" / "debug"


def shim_paths(root: Path) -> tuple[Path, Path]:
    return root / "python", root / "hook_shim.py"


def write_json_atomic(path: Path, payload: dict[str, JsonValue]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    os.close(fd)
    tmp = Path(raw_tmp)
    try:
        tmp.write_text(json.dumps(payload, indent=2) + "\n")
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def resolve_cli_scripts(python_bin: Path) -> tuple[Path, Path]:
    result = subprocess.run(
        [
            str(python_bin),
            "-c",
            "import octomate_cli.emit as e, octomate_cli.launch as l; "
            "print(e.__file__); print(l.__file__)",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) != 2:
        raise RuntimeError(f"Could not locate emit.py and launch.py via {python_bin}")
    return Path(lines[0]).resolve(strict=True), Path(lines[1]).resolve(strict=True)


def resolve_primary_runtime() -> RuntimePaths:
    bin_dir = subprocess.run(
        ["uv", "tool", "dir", "--bin"], check=True, capture_output=True, text=True
    ).stdout.strip()
    cli = (Path(bin_dir) / "octomate").resolve(strict=True)
    shebang = cli.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
    if not shebang.startswith("#!"):
        raise RuntimeError(f"Expected a Python script at {cli}")
    # Keep the venv's own python symlink path unresolved so Python finds pyvenv.cfg.
    python_bin = Path(shebang.removeprefix("#!").strip())
    if not python_bin.is_file():
        raise FileNotFoundError(f"Python interpreter not found: {python_bin}")
    emit_script, launch_script = resolve_cli_scripts(python_bin)
    return RuntimePaths(
        python=str(python_bin),
        cli=str(cli),
        emit=str(emit_script),
        launch=str(launch_script),
    )


def resolve_workspace_runtime(workspace: Path) -> RuntimePaths:
    # Keep `.venv/bin/python` unresolved so Python activates this checkout's pyvenv.cfg.
    python_bin = workspace / ".venv" / "bin" / "python"
    if not python_bin.is_file():
        raise FileNotFoundError(f"Workspace interpreter not found: {python_bin}")
    cli = (workspace / ".venv" / "bin" / "octomate").resolve(strict=True)
    emit_script = workspace / "cli" / "octomate_cli" / "emit.py"
    launch_script = workspace / "cli" / "octomate_cli" / "launch.py"
    if not (emit_script.is_file() and launch_script.is_file()):
        emit_script, launch_script = resolve_cli_scripts(python_bin)
    return RuntimePaths(
        python=str(python_bin),
        cli=str(cli),
        emit=str(emit_script.resolve(strict=True)),
        launch=str(launch_script.resolve(strict=True)),
    )


def find_debug_config(workspace: Path, explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit.expanduser().resolve(strict=True)
    candidates = (
        workspace / ".octomate" / "cli.debug.toml",
        Path.home() / ".config" / "octomate" / "cli.debug.toml",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve(strict=True)
    return None


def read_toml_url_token(path: Path) -> tuple[str | None, str | None]:
    if not path.is_file():
        return None, None
    table = tomllib.loads(path.read_text())
    url = table.get("url")
    token = table.get("token")
    return (
        url if isinstance(url, str) and url else None,
        token if isinstance(token, str) and token else None,
    )


def is_octomate_hook(entry: JsonValue, hook_path: str) -> bool:
    if not isinstance(entry, dict):
        return False
    hook_type = entry.get("type")
    if hook_type == "http":
        return str(entry.get("url", "")).endswith(hook_path)
    if hook_type == "command":
        return hook_path in str(entry.get("command", ""))
    return False


def has_octomate_hooks(settings_path: Path, hook_path: str) -> bool:
    if not settings_path.is_file():
        return False
    data = json.loads(settings_path.read_text())
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    for groups in hooks.values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get("hooks")
            if isinstance(entries, list) and any(
                is_octomate_hook(entry, hook_path) for entry in entries
            ):
                return True
    return False


def strip_octomate_hooks(
    hooks: dict[str, JsonValue], hook_path: str
) -> dict[str, JsonValue]:
    cleaned: dict[str, JsonValue] = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            cleaned[event] = groups
            continue
        kept_groups: list[JsonValue] = []
        for group in groups:
            if not isinstance(group, dict):
                kept_groups.append(group)
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                kept_groups.append(group)
                continue
            kept_entries = [
                entry for entry in entries if not is_octomate_hook(entry, hook_path)
            ]
            if kept_entries:
                kept_groups.append({**group, "hooks": kept_entries})
        if kept_groups:
            cleaned[event] = kept_groups
    return cleaned


def install_shim_in_file(
    path: Path,
    *,
    python_link: Path,
    shim_script: Path,
    hook_path: str,
    agent: str,
    events: tuple[str, ...],
    launcher_events: tuple[str, ...],
    teleport_matcher: str | None = None,
) -> None:
    data: dict[str, JsonValue] = json.loads(path.read_text()) if path.is_file() else {}
    existing_hooks = data.get("hooks")
    hooks = (
        strip_octomate_hooks(existing_hooks, hook_path)
        if isinstance(existing_hooks, dict)
        else {}
    )

    emit_cmd = shlex.join(
        [str(python_link), str(shim_script), "emit", "--path", hook_path]
    )
    launch_cmd = shlex.join(
        [
            str(python_link),
            str(shim_script),
            "launch",
            "--path",
            hook_path,
            "--agent",
            agent,
        ]
    )
    emit_group: dict[str, JsonValue] = {
        "hooks": [{"type": "command", "command": emit_cmd, "timeout": HOOK_TIMEOUT}]
    }
    launch_group: dict[str, JsonValue] = {
        "hooks": [{"type": "command", "command": launch_cmd, "timeout": HOOK_TIMEOUT}]
    }

    for event in events:
        event_groups = hooks.setdefault(event, [])
        if isinstance(event_groups, list):
            event_groups.append(emit_group)
            if event in launcher_events:
                event_groups.append(launch_group)

    if teleport_matcher is not None:
        pre_tool = hooks.setdefault("PreToolUse", [])
        if isinstance(pre_tool, list):
            pre_tool.append(
                {
                    "matcher": teleport_matcher,
                    "hooks": [
                        {
                            "type": "command",
                            "command": emit_cmd,
                            "timeout": HOOK_TIMEOUT,
                        }
                    ],
                }
            )

    data["hooks"] = hooks
    write_json_atomic(path, data)


def update_python_symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(target)


def sync_primary_files(root: Path) -> RuntimePaths:
    primary = resolve_primary_runtime()
    python_link, shim_script = shim_paths(root)
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SHIM_SOURCE, shim_script)
    update_python_symlink(python_link, Path(primary["python"]))
    write_json_atomic(
        root / "primary.json",
        {
            "python": primary["python"],
            "cli": primary["cli"],
            "emit": primary["emit"],
            "launch": primary["launch"],
        },
    )
    return primary


def discover_project_hook_files(workspace: Path) -> tuple[list[Path], list[Path]]:
    codex_files: list[Path] = []
    codex_path = workspace / ".codex" / "hooks.json"
    if has_octomate_hooks(codex_path, CODEX_HOOK_PATH):
        codex_files.append(codex_path)

    claude_files: list[Path] = []
    for name in ("settings.json", "settings.local.json"):
        claude_path = workspace / ".claude" / name
        if has_octomate_hooks(claude_path, CLAUDE_HOOK_PATH):
            claude_files.append(claude_path)
    return codex_files, claude_files


def cmd_install(workspace: Path) -> None:
    root = debug_dir()
    sync_primary_files(root)
    python_link, shim_script = shim_paths(root)

    codex_targets = [Path.home() / ".codex" / "hooks.json"]
    claude_targets = [Path.home() / ".claude" / "settings.json"]
    project_codex, project_claude = discover_project_hook_files(workspace)
    codex_targets.extend(project_codex)
    claude_targets.extend(project_claude)

    for target in codex_targets:
        install_shim_in_file(
            target,
            python_link=python_link,
            shim_script=shim_script,
            hook_path=CODEX_HOOK_PATH,
            agent="codex",
            events=CODEX_EVENTS,
            launcher_events=CODEX_LAUNCHER_EVENTS,
        )
        print(f"Installed stable Codex hook shim in {target}")

    for target in claude_targets:
        install_shim_in_file(
            target,
            python_link=python_link,
            shim_script=shim_script,
            hook_path=CLAUDE_HOOK_PATH,
            agent="claude",
            events=CLAUDE_EVENTS,
            launcher_events=CLAUDE_LAUNCHER_EVENTS,
            teleport_matcher=CLAUDE_TELEPORT_MATCHER,
        )
        print(f"Installed stable Claude hook shim in {target}")

    print("Open /hooks in Codex and trust the two shim commands once.")
    print("Afterward, `on` / `off` switches debug fan-out without touching hooks.json.")


def cmd_uninstall(workspace: Path) -> None:
    root = debug_dir()
    primary = resolve_primary_runtime()
    for agent in ("codex", "claude"):
        subprocess.run(
            [primary["cli"], agent, "hooks", "install", "--scope", "user"], check=True
        )
    project_codex, project_claude = discover_project_hook_files(workspace)
    for path in project_codex:
        subprocess.run(
            [primary["cli"], "codex", "hooks", "install", "--hooks-file", str(path)],
            check=True,
        )
    for path in project_claude:
        subprocess.run(
            [primary["cli"], "claude", "hooks", "install", "--settings", str(path)],
            check=True,
        )
    state_path = root / "state.json"
    if state_path.is_file():
        state_path.unlink()
    print(f"Restored direct hooks using {primary['cli']}")


def switch_mcp(cli: str, config_path: Path | None) -> None:
    env = dict(os.environ)
    if config_path is not None:
        table = tomllib.loads(config_path.read_text())
        url = table.get("url")
        if not isinstance(url, str) or not url:
            raise RuntimeError(f"No top-level url found in {config_path}")
        env["OCTOMATE_CLI_URL"] = url
        token = table.get("token")
        if isinstance(token, str) and token:
            env["OCTOMATE_CLI_TOKEN"] = token
        else:
            env.pop("OCTOMATE_CLI_TOKEN", None)
        mcp_auth = table.get("mcp_auth")
        if isinstance(mcp_auth, str) and mcp_auth:
            env["OCTOMATE_CLI_MCP_AUTH"] = mcp_auth
    subprocess.run([cli, "codex", "mcp", "install"], env=env, check=True)
    subprocess.run(
        [cli, "claude", "mcp", "install", "--scope", "user"], env=env, check=True
    )


def shim_is_installed(root: Path) -> bool:
    _, shim_script = shim_paths(root)
    if not shim_script.is_file():
        return False
    marker = str(shim_script)
    for path in (
        Path.home() / ".codex" / "hooks.json",
        Path.home() / ".claude" / "settings.json",
    ):
        if path.is_file() and marker in path.read_text():
            return True
    return False


def cmd_on(
    workspace: Path,
    *,
    debug_config: Path | None,
    with_mcp: bool,
    if_installed: bool,
) -> None:
    root = debug_dir()
    if if_installed and not shim_is_installed(root):
        return

    resolved_config = find_debug_config(workspace, debug_config)
    if resolved_config is None:
        if if_installed:
            return
        raise RuntimeError(
            "No debug client config found. Create ./.octomate/cli.debug.toml "
            "or ~/.config/octomate/cli.debug.toml, or pass --debug-config."
        )

    dev_url, _ = read_toml_url_token(resolved_config)
    if dev_url is None:
        raise RuntimeError(f"No top-level `url` in {resolved_config}")

    if not (root / "primary.json").is_file():
        sync_primary_files(root)
    runtime = resolve_workspace_runtime(workspace)
    write_json_atomic(
        root / "state.json",
        {
            "enabled": True,
            "workspace": str(workspace),
            "debug_config": str(resolved_config),
            "python": runtime["python"],
            "cli": runtime["cli"],
            "emit": runtime["emit"],
            "launch": runtime["launch"],
        },
    )

    if with_mcp:
        switch_mcp(runtime["cli"], resolved_config)

    if not if_installed:
        print("Debug attachment ON (dual upload)")
        print(f"  debug target: {dev_url} ({resolved_config})")
        print(f"  workspace:    {workspace}")
        if not shim_is_installed(root):
            print(
                "  note: stable hook shims are not installed yet; "
                "run `scripts/debug_attachment.py install` once."
            )


def cmd_off(*, with_mcp: bool, if_installed: bool) -> None:
    root = debug_dir()
    state_path = root / "state.json"
    if if_installed and not state_path.is_file():
        return

    existing: dict[str, JsonValue] = (
        json.loads(state_path.read_text()) if state_path.is_file() else {}
    )
    existing["enabled"] = False
    write_json_atomic(state_path, existing)

    if with_mcp:
        primary = resolve_primary_runtime()
        switch_mcp(primary["cli"], None)

    if not if_installed:
        print("Debug attachment OFF (primary deploy continues receiving hooks)")


def resolve_primary_url(workspace: Path) -> str:
    env_url = os.environ.get("OCTOMATE_CLI_URL")
    if env_url:
        return f"{env_url} ($OCTOMATE_CLI_URL)"
    for candidate in (
        workspace / ".octomate" / "cli.toml",
        Path.home() / ".config" / "octomate" / "cli.toml",
    ):
        url, _ = read_toml_url_token(candidate)
        if url is not None:
            return f"{url} ({candidate})"
    return "<unconfigured>"


def cmd_status(workspace: Path) -> None:
    root = debug_dir()
    state_path = root / "state.json"
    state: dict[str, JsonValue] = (
        json.loads(state_path.read_text()) if state_path.is_file() else {}
    )
    enabled = bool(state.get("enabled", False))
    _, shim_script = shim_paths(root)
    marker = str(shim_script)

    def hook_state(path: Path) -> str:
        if path.is_file() and marker in path.read_text():
            return f"stable shim ({path})"
        return f"not using shim ({path})"

    print(f"Debug attachment: {'ON' if enabled else 'OFF'}")
    print(f"  primary target: {resolve_primary_url(workspace)}")
    if enabled:
        cfg = Path(str(state.get("debug_config", "")))
        dev_url, _ = read_toml_url_token(cfg)
        print(f"  debug target:   {dev_url or '<missing>'} ({cfg})")
        print(f"  workspace:      {state.get('workspace', '')}")
    print(f"  codex hooks:    {hook_state(Path.home() / '.codex' / 'hooks.json')}")
    print(f"  claude hooks:   {hook_state(Path.home() / '.claude' / 'settings.json')}")
    print(
        f"  debug log:      {Path(tempfile.gettempdir()) / 'octomate-debug-hooks.log'}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser(
        "install",
        help="Install stable hook shims once into Codex and Claude hook configs.",
    )
    subparsers.add_parser(
        "uninstall",
        help="Restore direct uv-tool Octomate hooks and disable debug fan-out.",
    )
    subparsers.add_parser(
        "status",
        help="Show primary target, debug target, and hook shim status.",
    )

    on_parser = subparsers.add_parser(
        "on", help="Enable dual-upload debug fan-out for this checkout."
    )
    on_parser.add_argument(
        "--debug-config",
        type=Path,
        default=None,
        help="Path to debug cli.toml (defaults to ./.octomate/cli.debug.toml or ~/.config/octomate/cli.debug.toml).",
    )
    on_parser.add_argument(
        "--mcp",
        action="store_true",
        help="Also switch Codex/Claude MCP entries to the debug target.",
    )
    on_parser.add_argument(
        "--if-installed",
        action="store_true",
        help="Exit silently when stable hook shims or debug config are not configured.",
    )

    off_parser = subparsers.add_parser(
        "off", help="Disable debug fan-out (primary deploy continues receiving)."
    )
    off_parser.add_argument(
        "--mcp",
        action="store_true",
        help="Also restore Codex/Claude MCP entries to the primary deploy.",
    )
    off_parser.add_argument(
        "--if-installed",
        action="store_true",
        help="Exit silently when no debug state file exists.",
    )

    parsed = parser.parse_args()
    workspace = Path.cwd()
    if parsed.command == "install":
        cmd_install(workspace)
    elif parsed.command == "uninstall":
        cmd_uninstall(workspace)
    elif parsed.command == "status":
        cmd_status(workspace)
    elif parsed.command == "on":
        cmd_on(
            workspace,
            debug_config=parsed.debug_config,
            with_mcp=parsed.mcp,
            if_installed=parsed.if_installed,
        )
    elif parsed.command == "off":
        cmd_off(with_mcp=parsed.mcp, if_installed=parsed.if_installed)


if __name__ == "__main__":
    main()
