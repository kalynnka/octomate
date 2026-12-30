---
name: diagnose-environment
description: Diagnose Octomate habitat startup and agent failures from a terminal. Separate host, workspace, sign-in and model issues without exposing credentials.
---

# Locate the first failing step

Keep diagnosis read-only. Identify the Octomate host, OS, service account, shell and working directory. A client, VM, container or WSL shell may have its own filesystem and executable paths. Ask for the habitat name, mode, agent and a short description of the failure.

Never request raw logs, screenshots, full URLs, environment dumps, profiles, keys or codes. Do not inspect .env, credential stores or secret-bearing files. If a secret appears, stop, avoid quoting or testing it and recommend private rotation.

## Check the relevant layer

- **Missing habitat** — Resolve the service's config directory. Use `OCTOMATE_HOME` first, then `config` under an explicit `OCTOMATE_DATA_ROOT`. Otherwise check `.octomate/config` under the service working directory, then the owner's home. Check existence with `test -f` in POSIX shells or `Test-Path -PathType Leaf` in PowerShell. Ask the owner to confirm the named habitat in octomate.yaml and the agent selection in tentacles.yaml. Native can work without octomate.yaml.
- **Mode missing or unexpected** — Use setup-habitat to compare the selected agent and provider with the allowed name and mode pairs. Check personal overrides before editing defaults. Omitting the mode can select hosted on SBX.
- **Not observed or released** — Idle runtimes can stop normally. Confirm the intended route and observe the next authorized run before declaring startup failure.
- **SRT fails** — Check platform eligibility in setup-habitat before inspecting the executable, adjacent SDK or REH files. The service and interactive shell may have different search paths. Propose an absolute executable path if needed. Never grant access to the entire home directory.
- **SBX fails** — Follow the host-specific checks in setup-habitat. Separate OS and architecture, Linux KVM access, CLI version, Docker login, SSH forwarding and image pull failures. Never delete a sandbox as a diagnostic step.
- **Agent fails after startup** — For hosted SBX subscriptions, check each agent’s guest login with connect-agent. Host CLI and Docker sign-ins alone cannot establish this. For a configured API provider, use configure-provider. Check only the public endpoint origin and the relevant network policy. Keep login and secret entry in the user's private terminal.

## Validate configuration privately

If the configuration layout or validation step is unclear, read [Server configuration](https://kalynnka.github.io/octomate/en/get-started/config/server/#validate-without-starting) for the installed version. Keep paths, environment values and errors private.

Have the owner run this in a private terminal from the service's working directory using its Python interpreter and environment. The check requires an IPv4 bind address and an explicit `OCTOMATE_DB_URL` pointing to an absolute SQLite file. The local app usually sets only `OCTOMATE_DATA_ROOT`. For its confirmed default database, set `OCTOMATE_DB_URL` for this check only to `sqlite+aiosqlite:///` followed by the absolute path to `octomate.db` under that root. If the target is uncertain, stop. Never print the URL or override a custom target.

```sh
python -I -B -m octomate_cli.deployment check
```

Ask only whether it passed (exit code zero, checked immediately with `echo $?` in POSIX shells or `$LASTEXITCODE` in PowerShell). The check loads configuration without opening the database, starting agents or verifying sign-in. If it fails, have the owner inspect the error privately and share only the setting name or error category. Distinguish missing deployment prerequisites from invalid YAML. Ask before edits, restarts or paid tests.
