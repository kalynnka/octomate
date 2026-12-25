"""DeepSeek Harness configuration."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
)

from octomate.config.agents.common import (
    AgentConfig,
    ProtectedPaths,
    probe_cli,
    public_host_url,
)
from octomate.types.permissions import DeepseekPermissionMode
from octomate.types.providers import AgentProbeResult, HostProvider

# A filesystem path from config, with `~` meaning what the person writing it meant:
# pydantic keeps `~/...` literal, and `Path("~/x").resolve()` yields `<cwd>/~/x` rather
# than a home directory — a root like that matches nothing and quietly stops a session
# being ingested.
type ConfigPath = Annotated[Path, AfterValidator(Path.expanduser)]


class DeepseekNativeConfig(BaseModel):
    """Launch settings for native DSH runs and core catalog discovery."""

    host: Literal["127.0.0.1", "localhost"] = Field(
        default="127.0.0.1",
        description=(
            "Where a dsh serves `/api` — loopback only, enforced here: the "
            "gateway uses HTTP, and a started child binds loopback, "
            "so a remote host could neither be trusted nor answered."
        ),
    )
    port: int = Field(
        default=3081,
        ge=0,
        le=65535,
        description=(
            "Port for Octomate's native DSH child, separate from native DSH's 3080. "
            "Use 0 for an OS-assigned port. Managed habitats always use an OS-assigned "
            "port. An occupied port fails startup; existing runtimes are never attached."
        ),
    )
    executable: str = Field(
        default="dsh",
        description=(
            "Native DSH command to spawn `dsh web` — a name resolved on PATH or "
            "an absolute path to a built dsh. Managed habitats resolve `dsh` "
            "on their runtime's PATH instead."
        ),
    )
    dsh_home: ConfigPath = Field(
        default=Path("~/.dsh"),
        # The default rides through ConfigPath's expanduser like any set value.
        validate_default=True,
        description=(
            "Native DSH home whose settings.yaml, .credentials.yaml, sessions "
            "and attachments are shared with Octomate's child. Its plugins, "
            "hooks, MCPs and profile patches are not loaded. The child receives "
            "a separate temporary DSH_HOME. Managed habitats instead keep durable "
            "DSH data under .dsh in the owner's home volume."
        ),
    )


def dsh_configured(native: DeepseekNativeConfig) -> bool:
    # DSH has no login status command. Its store also holds unrelated MCP keys.
    if os.environ.get("DEEPSEEK_API_KEY", "").strip():
        return True
    home = Path(os.environ.get("DSH_HOME") or native.dsh_home).expanduser()
    credentials = home / ".credentials.yaml"
    if not credentials.is_file():
        return False
    match yaml.safe_load(credentials.read_text()):
        case {"version": 1, "refs": {"DEEPSEEK_API_KEY": str(key)}}:
            return bool(key.strip())
        case _:
            return False


class DeepseekConfig(AgentConfig):
    """WIP DeepSeek Harness runner, registered as the `deepseek` agent tentacle.

    The tentacle owns a `dsh web` child with a private configuration home,
    sharing settings and session data with the configured native home.
    It drives the harness over the `/api` gateway — HTTP for unary calls,
    the mux WebSocket for events — the
    same integration surface dsh's own web client uses. Sessions are
    per-conversation: the dsh session id is stored as the conversation
    `external_id` and prompted again for later turns.
    """

    model_config = ConfigDict(extra="ignore")

    type: Literal["deepseek"] = "deepseek"  # ty: ignore[incompatible-mutable-override]
    protected_paths: ProtectedPaths = (".dsh/.credentials.yaml",)

    instrument: bool = Field(
        default=False,
        description="Record DeepSeek session events under the driving Logfire trace.",
    )
    native: DeepseekNativeConfig = Field(
        default_factory=DeepseekNativeConfig,
        description="Launch settings for native DSH runs and core catalog discovery; managed runs use their habitat's executable, port and home.",
    )
    browser_url: HttpUrl | None = Field(
        default=None,
        description=(
            "Browser origin of a reverse proxy, e.g. https://dsh.example:8443. "
            "A started child trusts this authority and prints its login link "
            "to the console once. Without this setting the printed link uses "
            "the child's loopback URL. "
            "Configure the proxy separately; the child still binds loopback."
        ),
    )
    extra_args: list[str] = Field(
        default_factory=list,
        description=(
            "Extra arguments placed after `web` and before the web app's "
            "`--host`, `--port`, and `--no-open` flags, e.g. a `--patch` "
            "overlay managed by Octomate. A dsh that "
            "refuses one of these exits and fails the start — only octomate's "
            "own `--no-open` is dropped and retried."
        ),
    )
    permission_mode: DeepseekPermissionMode = Field(
        default="workspace-write",
        description=(
            "Permission preset a dsh conversation falls back to when it carries "
            "none of its own. dsh's preset bundles sandbox mode and approval "
            "policy; switched per session via the `/permission` command."
        ),
    )
    agent_preset: str | None = Field(
        default=None,
        description=(
            "Agent preset new sessions are composed from (`session/create`'s "
            "agentPreset). Null takes the deployment's default preset."
        ),
    )
    approval_timeout: float | None = Field(
        default=3600.0,
        description=(
            "Seconds to wait for a human approval/answer before the card expires "
            "and the dsh request is answered `cancelled` (so the turn unblocks). An "
            "hour by default, because not answering is the ordinary case rather than "
            "the exotic one, and an unbounded wait leaves the thread unusable for "
            "good. None waits indefinitely."
        ),
    )
    ready_timeout: float = Field(
        default=60.0,
        gt=0,
        description=(
            "Seconds to wait for the `dsh web:` readiness banner before the "
            "spawn is declared failed."
        ),
    )

    @field_validator("browser_url")
    @classmethod
    def browser_origin(cls, value: HttpUrl | None) -> HttpUrl | None:
        if value is not None and (
            value.username is not None
            or value.password is not None
            or value.path not in {None, "/"}
            or value.query is not None
            or value.fragment is not None
        ):
            raise ValueError(
                "browser_url must be an origin without credentials, path, query, or fragment"
            )
        return value

    def host_base_url(self, section: str) -> str | None:
        if any(
            arg == "--patch" or arg.startswith("--patch=") for arg in self.extra_args
        ):
            return None
        try:
            settings = yaml.safe_load(
                (self.native.dsh_home / "settings.yaml").read_text()
            )
        except FileNotFoundError:
            settings = None
        except (OSError, UnicodeError, yaml.YAMLError):
            return None
        if settings is not None and not isinstance(settings, dict):
            return None
        options = (settings or {}).get(section, {})
        if not isinstance(options, dict):
            return None
        url = options.get("baseURL", os.getenv("DEEPSEEK_BASE_URL"))
        return public_host_url(url) if isinstance(url, str) else None

    def probe_host_provider(self) -> AgentProbeResult:
        executable = shutil.which(self.native.executable)
        if not executable:
            return AgentProbeResult("unavailable")
        try:
            if not dsh_configured(self.native):
                return AgentProbeResult("unconfigured")
        except (OSError, UnicodeError, yaml.YAMLError):
            return AgentProbeResult("check failed")
        status, _ = probe_cli(Path(executable), "--version", login_status=False)
        return AgentProbeResult(
            status,
            HostProvider(self.type) if status == "credentials detected" else None,
        )
