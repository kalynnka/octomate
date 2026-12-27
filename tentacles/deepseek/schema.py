"""Configuration supplied to the DeepSeek harness process."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal, NotRequired

from pydantic import UUID7, Field, RootModel, SecretStr
from typing_extensions import TypedDict


class FileStorageConfig(TypedDict):
    path: Path


class FileStoragePatch(TypedDict):
    id: Literal["settings", "credentials"]
    config: FileStorageConfig


class SessionStorageConfig(TypedDict):
    root: Path


class SessionStoragePatch(TypedDict):
    id: Literal["session-persistence-jsonl"]
    config: SessionStorageConfig


class AttachmentStorageConfig(TypedDict):
    dshHome: Path


class AttachmentStoragePatch(TypedDict):
    id: Literal["attachment-local"]
    config: AttachmentStorageConfig


class SandboxRunnerConfig(TypedDict):
    runnerCommand: list[str]
    runnerFailureSignatures: list[str]


class WorkspaceConfig(TypedDict):
    capability: Literal["sandbox", "shell", "fs"]
    executable: str
    node: str
    command: list[str]
    root: str
    additional_dirs: tuple[str, ...]


class SandboxRunnerPatch(TypedDict):
    id: Literal["sandbox"]
    name: Literal["@deepseek-ai/dsh-sandbox-local"]
    disabled: bool
    config: SandboxRunnerConfig


class SandboxPolicyConfig(TypedDict):
    mode: Literal["workspace-write"]
    workspaceRoot: NotRequired[str]
    additionalWritableRoots: list[str]


class SandboxPolicyPatch(TypedDict):
    id: Literal["sandbox-policy"]
    name: Literal["@deepseek-ai/dsh-sandbox-policy"]
    disabled: Literal[False]
    config: SandboxPolicyConfig


class SandboxedBackendPatch(TypedDict):
    id: Literal["bash-sandbox", "pwsh-sandbox", "fs-sandbox"]
    name: Literal[
        "@deepseek-ai/dsh-bash-sandbox",
        "@deepseek-ai/dsh-pwsh-sandbox",
        "@deepseek-ai/dsh-fs-sandbox",
    ]
    disabled: bool


class RemoteWorkspaceConfig(TypedDict):
    fd: int
    executable: str
    additional_dirs: tuple[str, ...]


class RemoteWorkspacePlugin(TypedDict):
    id: Literal["remote-workspace"]
    name: Path
    config: RemoteWorkspaceConfig


class WorkspacePlugin(TypedDict):
    id: Literal["workspace-sandbox", "workspace-shell", "workspace-fs"]
    name: Path
    config: WorkspaceConfig


@dataclass(frozen=True)
class DeepseekMcpConnection:
    url: str  # MCP endpoint reachable from the driven runtime.
    conversation_id: UUID7  # Core-owned conversation bound to this process.
    bearer: SecretStr | None = field(
        default=None, repr=False
    )  # Only host-side clients use a bearer.


class McpClientConfig(TypedDict):
    serverName: Literal["octomate"]
    transport: Literal["streamable-http"]
    url: str
    headers: dict[str, str]
    failOnStartupError: Literal[True]


class McpClientPlugin(TypedDict):
    id: Literal["octomate-mcp"]
    name: Literal["@deepseek-ai/dsh-mcp-client"]
    config: McpClientConfig


class DrivenInsertPatch(TypedDict):
    insert: list[WorkspacePlugin | McpClientPlugin | RemoteWorkspacePlugin]


class ApprovalConfig(TypedDict):
    policy: Literal["ask"]


class ApprovalPatch(TypedDict):
    id: Literal["approval"]
    name: Literal["@deepseek-ai/dsh-user-approval"]
    disabled: Literal[False]
    config: ApprovalConfig


class PermissionPreset(TypedDict):
    sandbox: Literal["read-only", "workspace-write", "danger-full-access"]
    approval: Literal["ask", "never"]


class PermissionConfig(TypedDict):
    presets: dict[
        Literal["read-only", "workspace-write", "danger-full-access"],
        PermissionPreset,
    ]


class PermissionPatch(TypedDict):
    id: Literal["permission"]
    name: Literal["@deepseek-ai/dsh-permission-presets"]
    disabled: Literal[False]
    config: PermissionConfig


class DisabledPluginPatch(TypedDict):
    id: Literal["hmr", "plugin-manager", "tool-plugin-manager"]
    disabled: Literal[True]


class PresetIsolation(TypedDict):
    profileContext: Literal[True]


class PresetRegistryPatch(TypedDict):
    id: Literal["agent-preset-registry"]
    isolate: PresetIsolation


class DrivenConfigPatch(
    RootModel[
        list[
            Annotated[
                FileStoragePatch
                | SessionStoragePatch
                | AttachmentStoragePatch
                | SandboxRunnerPatch
                | SandboxPolicyPatch
                | SandboxedBackendPatch
                | ApprovalPatch
                | PermissionPatch
                | DisabledPluginPatch
                | PresetRegistryPatch,
                Field(discriminator="id"),
            ]
            | DrivenInsertPatch
        ]
    ]
):
    pass
