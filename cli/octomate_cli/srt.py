"""Discover and install the local SRT and VSCodium runtimes."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import typer
from octomate_protocol.config import OCTOMATE_DATA_ROOT_ENV, data_root

REH_VERSION = "1.143.17232"
MINIMUM_REH_VERSION = tuple(map(int, REH_VERSION.split(".")))
REH_DIGESTS = {
    "arm64": "b1bd3cf61c96adc18699bda6fb4ced8d92deabf0b49e71ec0f8f5a42aac1278d",
    "x64": "e6b3c23e3cc43964bc7e73352c5122db918fc09aaea00c176e5e87f6b0692621",
}
NPM_DIGEST = (
    "cedb312b1b7f92421a02cfb68b4194e88f8346651dacd6acc5364a25ef5309d4"
    "a32b19616a1ff8aff865e7280c0fa5c0835a99f5cd93368991e2a80ec9da75d2"
)


def parse_reh_version(directory: Path) -> tuple[int, ...] | None:
    """Return the parsed VSCodium REH version tuple if `directory` is runnable."""
    node = directory / "node"
    product = directory / "product.json"
    if (
        not node.is_file()
        or not os.access(node, os.X_OK)
        or not (directory / "out/server-main.js").is_file()
    ):
        return None
    try:
        data = json.loads(product.read_text(encoding="utf-8"))
        raw = data.get("version") if isinstance(data, dict) else None
        if not isinstance(raw, str):
            return None
        parts = tuple(int(piece) for piece in raw.split("-")[0].split("."))
    except OSError, ValueError:
        return None
    return parts if parts >= MINIMUM_REH_VERSION else None


def discover_reh_dir() -> Path | None:
    """Locate the newest installed VSCodium REH runtime on this machine."""
    roots = (
        (
            data_root()
            if os.environ.get(OCTOMATE_DATA_ROOT_ENV)
            else Path.home() / ".octomate"
        )
        / "reh",
        Path.home() / ".local/share/octomate/reh",
        Path("/opt/vscodium-reh"),
    )
    candidates: list[tuple[tuple[int, ...], Path]] = []
    for root in roots:
        if not root.is_dir():
            continue
        if (ver := parse_reh_version(root)) is not None:
            candidates.append((ver, root))
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_dir() and (ver := parse_reh_version(child)) is not None:
                candidates.append((ver, child))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def extract_verified(
    url: str, directory: Path, algorithm: Literal["sha256", "sha512"], digest: str
) -> None:
    archive = directory.with_suffix(".tar.gz")
    subprocess.run(
        ["/usr/bin/curl", "-qfL", "--proto", "=https", "-o", archive, url],
        check=True,
    )
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, algorithm).hexdigest() != digest:
            raise typer.BadParameter(f"Checksum verification failed for {url}.")
    with tarfile.open(archive) as package:
        package.extractall(directory, filter="data")


def install(reh: Path, executable: str | None) -> None:
    """Install missing dependencies for the current account without replacing Node.js."""
    if not reh.exists():
        arch = {"arm64": "arm64", "x86_64": "x64"}.get(platform.machine())
        if not arch:
            raise typer.BadParameter("SRT setup requires Apple Silicon or Intel macOS.")
        typer.echo("Downloading VSCodium REH with Node.js…", err=True)
        reh.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=reh.parent) as work:
            runtime = Path(work) / "runtime"
            extract_verified(
                f"https://github.com/VSCodium/vscodium/releases/download/{REH_VERSION}/vscodium-reh-darwin-{arch}-{REH_VERSION}.tar.gz",
                runtime,
                "sha256",
                REH_DIGESTS[arch],
            )
            runtime.rename(reh)
    if parse_reh_version(reh) is None:
        raise typer.BadParameter(
            f"Expected a complete VSCodium REH {REH_VERSION} or newer at {reh}."
        )
    if executable:
        return
    typer.echo("Installing Anthropic Sandbox Runtime…", err=True)
    with TemporaryDirectory() as work:
        npm = shutil.which("npm")
        if npm:
            command = [npm]
        else:
            extract_verified(
                "https://registry.npmjs.org/npm/-/npm-11.19.1.tgz",
                Path(work) / "npm",
                "sha512",
                NPM_DIGEST,
            )
            command = [
                str(reh / "node"),
                str(Path(work) / "npm/package/bin/npm-cli.js"),
            ]
        subprocess.run(
            [
                *command,
                "install",
                "--global",
                "--prefix",
                str(Path.home() / ".local"),
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                "@anthropic-ai/sandbox-runtime@0.0.83",
            ],
            cwd=work,
            env={
                **os.environ,
                "PATH": f"{reh}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            },
            check=True,
        )
