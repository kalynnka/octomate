"""Reset or launch this checkout's isolated Desktop playground."""

import argparse
import fcntl
import os
import shutil
import socket
import subprocess
from pathlib import Path

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("reset", "launch"))
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    profile = root / "desktop/dist/playground"
    if profile.resolve() != profile:
        raise SystemExit("The Desktop playground path must not follow symlinks.")
    profile.parent.mkdir(exist_ok=True)
    with (profile.parent / "playground.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(
                "Quit the Desktop playground before resetting or launching it again."
            ) from None

        if args.action == "reset":
            if profile.exists():
                shutil.rmtree(profile)
            print("Desktop playground reset.")
            raise SystemExit(0)

        env = {
            k: v for k, v in os.environ.items() if not k.upper().startswith("OCTOMATE_")
        }
        if not (root / "app/dist/index.html").is_file():
            subprocess.run(["pnpm", "build"], cwd=root / "app", env=env, check=True)

        profile.mkdir(mode=0o700)
        env["OCTOMATE_DATA_ROOT"] = str(profile)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            env["OCTOMATE__PORT"] = str(listener.getsockname()[1])
        print(f"Desktop playground profile: {profile}", flush=True)
        mode = "--playground"
        while True:
            result = subprocess.run(
                ["pnpm", "--silent", "start", mode, "--reload"],
                cwd=root / "desktop",
                env=env,
            )
            if result.returncode != os.EX_TEMPFAIL:
                raise SystemExit(result.returncode)
            mode = "--playground=resume"
