"""Run inside the project's private PID namespace with bwrap as PID 1."""

import os
import select
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path


def terminate(pids: list[int]) -> None:
    for pid in pids:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    while any(Path(f"/proc/{pid}").exists() for pid in pids):
        time.sleep(0.05)


def main() -> int:
    if (
        sys.platform != "linux"
        or os.getpid() != 2
        or Path("/proc/1/comm").read_text().strip() != "bwrap"
    ):
        raise RuntimeError("Expected a fresh bubblewrap PID namespace")

    with subprocess.Popen(
        ["/usr/bin/tmux", "-D", "-f", "/dev/null"], stdin=subprocess.DEVNULL
    ) as server:
        with os.fdopen(os.pidfd_open(server.pid), "rb", buffering=0) as pidfd:
            select.select([sys.stdin, pidfd], [], [])
        if (status := server.poll()) is not None:
            return status

        # Keep the PTYs open until the model workers have finished cleanup.
        excluded = {1, os.getpid(), server.pid}
        workers: list[int] = []
        shells: list[int] = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit() or int(entry.name) in excluded:
                continue
            with suppress(FileNotFoundError, ProcessLookupError):
                name = (entry / "comm").read_text().strip()
                group = (
                    shells if name in {"sh", "dash", "bash", "zsh", "fish"} else workers
                )
                group.append(int(entry.name))

        # Closing a shell session leader early sends SIGHUP to its foreground job.
        terminate(workers)
        terminate(shells)
        server.terminate()
        return server.wait()


if __name__ == "__main__":
    sys.exit(main())
