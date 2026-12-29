"""Opt-in single-user baseline; synthetic load does not represent an agent run."""

import asyncio
import json
import os
import platform
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock

import pytest
import sh
from anyio.streams.buffered import BufferedByteReceiveStream
from pydantic import BaseModel
from uuid_utils.compat import uuid7

from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.habitat import HabitatPool
from octomate.nerve import Nerve
from octomate.schemas.habitat import InvocationScope
from tests.habitat.test_contracts import IMAGE
from tests.integration.sbx import a_home_volume, remove_sandbox
from tests.support.managers import a_workspace_manager


class GuestMemory(BaseModel):
    total_mib: float
    available_mib: float


@dataclass
class HostUsage:
    executable: str
    rss_mib: float
    cpu_seconds: float


async def host_usage() -> dict[int, HostUsage]:
    process = sh.Command("ps")(
        "-axo", "pid=,rss=,time=,comm=", _async=True, _return_cmd=True, _tty_out=False
    )
    await process
    result: dict[int, HostUsage] = {}
    for line in process.stdout.decode().splitlines():
        pid, rss, cpu, executable = line.split(None, 3)
        if Path(executable).name not in {"sbx", "docker-docklet"}:
            continue
        days, _, clock = cpu.rpartition("-")
        seconds = float(days or 0) * 86400
        parts = clock.split(":")
        seconds += sum(float(value) * 60**i for i, value in enumerate(reversed(parts)))
        result[int(pid)] = HostUsage(
            executable=Path(executable).name,
            rss_mib=int(rss) / 1024,
            cpu_seconds=seconds,
        )
    return result


async def sample_load(sandbox: SbxHabitat, pids: set[int]) -> float:
    peak_rss_mib = 0.0
    async with asyncio.TaskGroup() as tasks:
        load = tasks.create_task(
            sandbox.control(
                "exec",
                sandbox.id,
                "python",
                "-c",
                "import hashlib,time; data=bytearray(256*1024*1024); "
                "end=time.monotonic()+5\n"
                "while time.monotonic()<end: hashlib.sha256(data).digest()",
            )
        )
        while not load.done():
            sample = await host_usage()
            peak_rss_mib = max(
                peak_rss_mib, sum(sample[pid].rss_mib for pid in pids & sample.keys())
            )
            await asyncio.sleep(0.25)
    return peak_rss_mib


async def test_load_sampling_allows_a_process_to_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = SbxHabitat(
        mode="hosted",
        config=SbxHabitatConfig(image=IMAGE),
        user_id=uuid7(),
        host_path=tmp_path,
    )
    sampled = asyncio.Event()

    async def load(*args: str) -> bytes:
        await sampled.wait()
        return b""

    snapshots = iter(
        [
            {1: HostUsage("shim", 20, 0), 2: HostUsage("sbx", 10, 0)},
            {1: HostUsage("shim", 25, 0)},
        ]
    )

    async def usage() -> dict[int, HostUsage]:
        sample = next(snapshots)
        if 2 not in sample:
            sampled.set()
        return sample

    monkeypatch.setattr(sandbox, "control", AsyncMock(side_effect=load))
    monkeypatch.setattr(__name__ + ".host_usage", usage)

    assert await sample_load(sandbox, {1, 2}) == 30


@pytest.mark.timeout(600)
async def test_single_user_resource_cost(
    tmp_path: Path, sbx_cleanup: AsyncExitStack
) -> None:
    image = os.environ.get("SBX_TEST_IMAGE")
    if not image:
        pytest.fail("Set SBX_TEST_IMAGE to the immutable SDK image reference")
    config = SbxHabitatConfig(image=image)
    workspaces = a_workspace_manager()
    pool = HabitatPool(
        name="default",
        config=config,
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )
    scope = InvocationScope(user_id=uuid7(), conversation_id=uuid7())
    sandbox = pool.residence(scope).habitat
    assert isinstance(sandbox, SbxHabitat)
    assert (
        sandbox.id
        not in (await sandbox.control("ls", quiet=True)).decode().splitlines()
    )
    before = await host_usage()
    started = monotonic()
    try:
        async with pool.enter(scope, uuid7(), a_home_volume(pool, scope)):
            startup_seconds = monotonic() - started
            invoked = monotonic()
            async with sandbox.resident(
                "python",
                "-c",
                "import os,sys; print(os.getpid(), flush=True); sys.stdin.buffer.read()",
                workdir="/home/agent/workspace",
            ) as stream:
                process_id = int(
                    await BufferedByteReceiveStream(stream).receive_until(b"\n", 64)
                )
                await stream.send_eof()
            invocation_seconds = monotonic() - invoked
            await asyncio.sleep(2)
            idle_start = await host_usage()
            pids = idle_start.keys() - before.keys()
            assert any(
                idle_start[pid].executable == "docker-docklet" for pid in pids
            ), "No new sbx VM docklet found; host accounting needs updating"
            sampled = monotonic()
            await asyncio.sleep(5)
            idle_end = await host_usage()
            pids.intersection_update(idle_end)
            idle_cpu_percent = (
                100
                * sum(
                    idle_end[pid].cpu_seconds - idle_start[pid].cpu_seconds
                    for pid in pids
                )
                / (monotonic() - sampled)
            )
            guest = GuestMemory.model_validate_json(
                await sandbox.control(
                    "exec",
                    sandbox.id,
                    "python",
                    "-c",
                    "import json,sys; from pathlib import Path; "
                    "assert not Path('/proc', sys.argv[1]).exists(), 'Guest process survived disconnect'; "
                    "m={k:int(v.split()[0]) for k,v in "
                    "(line.split(':',1) for line in Path('/proc/meminfo').read_text().splitlines())}; "
                    "print(json.dumps(dict(total_mib=m['MemTotal']/1024, "
                    "available_mib=m['MemAvailable']/1024)))",
                    str(process_id),
                )
            )
            peak_rss_mib = await sample_load(sandbox, pids)
        stopped = monotonic()
        await pool.stop(pool.residence(scope))
        stop_seconds = monotonic() - stopped
        resumed = monotonic()
        async with pool.enter(scope, uuid7(), a_home_volume(pool, scope)):
            resume_seconds = monotonic() - resumed
        report = {
            "host": f"{platform.system()} {platform.machine()}",
            "logical_cpus": os.cpu_count(),
            "image": image,
            "configured_cpus": config.cpus,
            "configured_memory_mib": config.memory_mib,
            "startup_seconds": startup_seconds,
            "process_roundtrip_seconds": invocation_seconds,
            "stop_seconds": stop_seconds,
            "resume_seconds": resume_seconds,
            "idle_processes": {pid: asdict(idle_end[pid]) for pid in pids},
            "idle_host_rss_mib": sum(idle_end[pid].rss_mib for pid in pids),
            "idle_cpu_percent_one_core": idle_cpu_percent,
            "guest": guest.model_dump(),
            "synthetic_load_mib": 256,
            "loaded_host_peak_rss_mib": peak_rss_mib,
            "scope": "surviving new sbx attachment and VM docklet RSS; requires no concurrent sbx workloads; excludes shared daemon, disk and real agent workloads",
        }
        output = tmp_path / "sandbox-resources.json"
        output.write_text(json.dumps(report, indent=2) + "\n")
        print(output.read_text())
        print(f"Resource report: {output}")
    finally:
        for state in pool.residences.values():
            backend = state.habitat
            if isinstance(backend, SbxHabitat) and backend.managed:
                sbx_cleanup.push_async_callback(remove_sandbox, backend)
        sbx_cleanup.push_async_callback(pool.close)
