"""Named execution habitats and their resource budgets."""

from pathlib import Path
from typing import Annotated, ClassVar, Literal, Self

from octomate_protocol.config import HabitatType
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    model_validator,
)

DNS_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"

type HabitatName = Annotated[
    str, StringConstraints(pattern=r"^[a-z][a-z0-9-]*$", max_length=48)
]


def validate_network_domain(value: str) -> str:
    authority = value.removeprefix("*.")
    url = HttpUrl(f"http://{authority}")
    host = url.host
    if host is None or len(host) > 253:
        raise ValueError("Host must contain between 1 and 253 characters")
    if value.startswith("*.") and (
        host == "localhost" or host.startswith("[") or host.replace(".", "").isdigit()
    ):
        raise ValueError(
            "Wildcards require a dotted domain name, not localhost or an IP address"
        )
    # URL parsing expands shorthand IPv4; network rules need the literal host they will match.
    if not host.startswith("[") and host != authority.split(":", 1)[0].lower():
        raise ValueError("Use a full dotted IPv4 address")
    return value


type NetworkDomainPattern = Annotated[
    str,
    StringConstraints(
        strict=True,
        pattern=(
            rf"^(?:\*\.)?(?:localhost|{DNS_LABEL}(?:\.{DNS_LABEL})+|"
            r"\[[0-9a-fA-F:.]+\])(?::[1-9][0-9]{0,4})?$"
        ),
    ),
    AfterValidator(validate_network_domain),
]


class BaseHabitatConfig(BaseModel):
    """The core API endpoint known to an isolated execution environment."""

    type: ClassVar[HabitatType]
    project_scoped: ClassVar[bool] = False

    model_config = ConfigDict(extra="forbid", frozen=True)

    core_address: HttpUrl = Field(
        default=HttpUrl("http://127.0.0.1:8000"),
        description="Core API origin (scheme, host and port), translated by the habitat for its network. Independent of core's listening host and port.",
    )
    rpc_max_message_bytes: int = Field(
        default=16 * 1024 * 1024,
        gt=0,
        strict=True,
        description="Maximum bytes per inbound WebSocket message and per IPC payload on core's habitat RPC connections.",
    )
    idle_timeout: float = Field(
        default=60,
        gt=0,
        allow_inf_nan=False,
        description="Seconds after the last invocation or workspace connection before releasing the habitat runtime; persistent storage is retained.",
    )

    @property
    def device_access(self) -> bool:
        """Whether this habitat grants access to additional host devices."""
        return False


class NativeHabitatConfig(BaseHabitatConfig):
    """Each harness runs directly on the host, inside its own sandbox."""

    type: ClassVar[HabitatType] = HabitatType.native
    provider: Literal["native"] = "native"
    reh_dir: Path | None = Field(
        default=None,
        description="Service-installed VSCodium REH directory (version 1.143.17232 or newer). Required for workspace file connections; native agent execution does not need it.",
    )


def absolute_mount_path(path: Path) -> Path:
    if path.anchor != "/" or not path.name or ".." in path.parts or "\0" in str(path):
        raise ValueError("Use an absolute path below the filesystem root without '..'")
    return path


type MountPath = Annotated[Path, AfterValidator(absolute_mount_path)]


class BubblewrapMount(BaseModel):
    """Operator-provided directory mounted read-only in the project namespace."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: MountPath = Field(
        description="Trusted host directory shared with projects selecting this habitat."
    )
    target: MountPath = Field(description="Destination in the private filesystem.")


class BubblewrapHabitatConfig(BaseHabitatConfig):
    """A Linux workspace selected when creating a project."""

    type: ClassVar[HabitatType] = HabitatType.workspace
    project_scoped: ClassVar[bool] = True
    provider: Literal["bubblewrap"] = "bubblewrap"
    devices: tuple[MountPath, ...] = Field(
        default=(),
        description="Host character devices under /dev exposed at their original paths. Access is shared across projects.",
    )
    read_only_mounts: tuple[BubblewrapMount, ...] = Field(
        default=(),
        description="Extra read-only directories available to all projects using this habitat.",
    )
    environment: dict[
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")],
        Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")],
    ] = Field(
        default_factory=dict,
        description="Non-secret environment defaults for sandbox commands. Workspace paths take precedence.",
    )
    reh_dir: Path | None = Field(
        default=None, description="Trusted VSCodium REH installation for file browsing."
    )

    @property
    def device_access(self) -> bool:
        return bool(self.devices)

    @model_validator(mode="after")
    def validate_mounts(self) -> Self:
        for device in self.devices:
            if not device.is_relative_to("/dev") or device == Path("/dev"):
                raise ValueError("Device paths must be under /dev")
        targets: list[Path] = []
        for mount in self.read_only_mounts:
            if mount.source.parts[1] in {"proc", "sys", "dev"}:
                raise ValueError("Virtual filesystems cannot be shared as directories")
            if mount.target.parts[1] in {
                "bin",
                "dev",
                "etc",
                "home",
                "init.py",
                "lib",
                "lib64",
                "proc",
                "run",
                "sys",
                "tmp",
                "usr",
            }:
                raise ValueError("Mount target conflicts with the sandbox filesystem")
            if any(
                mount.target.is_relative_to(other) or other.is_relative_to(mount.target)
                for other in targets
            ):
                raise ValueError("Read-only mount targets must not overlap")
            targets.append(mount.target)
        return self


class SrtHabitatConfig(BaseHabitatConfig):
    """Owner-scoped host processes confined by the service-installed SRT runtime."""

    type: ClassVar[HabitatType] = HabitatType.workspace
    provider: Literal["srt"] = "srt"
    executable: str = Field(
        default="srt",
        min_length=1,
        description="The srt entry point from the @anthropic-ai/sandbox-runtime npm installation; its adjacent SDK is loaded with Node.js.",
    )
    reh_dir: Path | None = Field(
        default=None,
        description="Shared, service-installed VSCodium REH directory (version 1.143.17232 or newer) containing node and product.json, outside owner-writable storage. Required only when core opens an RPC connection; existing executor paths do not use it.",
    )
    read_paths: list[Path] = Field(
        default_factory=list,
        description="Additional trusted runtime paths readable by sandboxed processes. Never grant the core checkout, operator home or credential stores wholesale.",
    )
    denied_domains: list[NetworkDomainPattern] = Field(
        default_factory=list,
        description="Blocked proxy destinations: ASCII hostnames, *.example.com patterns (all strict subdomain depths), localhost, IPv4 or bracketed IPv6, optionally restricted by :port (1-65535). Unlisted destinations are allowed through the proxy. Direct host loopback access stays disabled.",
    )


class SbxHabitatConfig(BaseHabitatConfig):
    """Each registered user's agents run in one persistent sbx VM."""

    type: ClassVar[HabitatType] = HabitatType.hosted
    provider: Literal["sbx"] = "sbx"
    executable: str = Field(default="sbx", min_length=1)
    version: Literal["0.51.0"] = "0.51.0"
    image: str = Field(
        pattern=r"^[^\s]+@sha256:[0-9a-f]{64}$",
        description="Immutable sandbox agent image reference, matching the host architecture.",
    )
    internet_access: bool = Field(
        default=True,
        strict=True,
        description="Allow outbound TCP through the sbx proxy, subject to host and organization policy; false explicitly denies outbound TCP. Set when creating the sandbox.",
    )
    denied_domains: list[NetworkDomainPattern] = Field(
        default_factory=list,
        description="Blocked outbound destinations, with optional *. subdomains (one label under sbx matching) or :port (1-65535). Unlisted destinations remain allowed subject to host and organization policy. Applied when creating the sandbox; changing this list requires recreating it.",
    )
    cpus: int = Field(
        default=2, ge=1, strict=True, description="Virtual CPU count per sandbox."
    )
    memory_mib: int = Field(
        default=2048,
        ge=512,
        strict=True,
        description="Guest RAM size in MiB, passed to sbx --memory.",
    )
    idle_timeout: float = Field(
        default=300,
        gt=0,
        allow_inf_nan=False,
        description="Seconds after the last invocation finishes before stopping the user sandbox, preserving its disk.",
    )


type HabitatConfig = Annotated[
    NativeHabitatConfig | SrtHabitatConfig | SbxHabitatConfig | BubblewrapHabitatConfig,
    Field(discriminator="provider"),
]
