---
name: setup-habitat
description: Help a user choose Native, SRT or SBX and a supported execution mode for an Octomate agent. Use for first setup, switching habitats, isolating workspace tools or moving the whole agent into a VM.
---

# Choose and set up a habitat

Start with one agent. Find out where the user wants its tools to run and whether they use a CLI subscription or a configured provider. Ask only for the method. Keep credentials, login links and device codes out of chat, tool output and command arguments.

## 1. Find the available choices

Run these read-only commands on the Octomate host as the service account. If the CLI is bundled, substitute the installation's Python executable followed by `-I -B -m octomate_cli.main` for `octomate`.

```sh
octomate --version
octomate habitat setup --help
```

Check the host OS, architecture and installed version. A guest, WSL session or client may describe a different machine. If you cannot reach the host, give the owner just the relevant checks and ask for pass or fail.

If a mode, isolation boundary or prerequisite is unclear, read [Habitats & Volumes](https://kalynnka.github.io/octomate/en/concepts/architecture/habitats-and-volumes/) for the installed version. Check examples against the host's CLI help and available choices. If they disagree, explain the mismatch before proposing changes.

If you have an already authorized Octomate client, read `GET /api/agents/options`. For the selected agent and provider, collect distinct `habitat.name` and `habitat.mode` pairs from `catalogs[].choices`. Exclude `unavailable` pairs. The response describes configured choices before personal preferences. Never extract a token or browser cookie to make this request.

For a new installation or a missing backend, use this compatibility table and the host checks below. Distinguish choices that need setup from choices ready to use. Filter out modes disabled by the named habitat. Use the actual configured name, which can differ from its type.

| Agent | Native | SRT | SBX |
| --- | --- | --- | --- |
| Codex, DeepSeek | native | workspace | workspace, hosted |
| Claude Code | native | hosted | hosted |
| Inkling | native | workspace | workspace |
| ACP agent | native | unavailable | hosted |

## 2. Let the user decide

Present only compatible pairs. Put the recommendation first, explain where the agent runs and mention any extra login before asking. Wait for the choice before installing or changing anything. Honor a supported choice the user has already made.

- **Recommend workspace for everyday use** when supported. The agent runs on the host and workspace operations run inside SRT or the SBX VM. Prefer an already configured workspace. If both are available, explain the difference and let the user pick. A managed host profile can still require its own sign-in.
- **Recommend SBX hosted for the strongest host isolation** when supported. Both the agent and its tools run inside a persistent VM. The user must sign in privately inside that VM for each subscription-backed agent unless its guest profile is already signed in. Docker login alone is insufficient. A compatible configured API provider is a separate billing choice.
- **SRT hosted** runs the agent and tools inside the host OS sandbox. **Native** runs directly on the host without extra habitat setup.

**Warn before offering or setting up hosted SRT for a Claude Code subscription**, even if the user already chose it. Claude and its shell share one sandbox. Octomate denies Claude's Read and Edit tools access to `.claude/.credentials.json`, but a shell command approved in that same run could still read Claude's own login file. Advise reviewing each shell command. Offer hosted SBX for stronger host isolation and explain the separate guest sign-in. Never try to demonstrate the risk by reading the file.

If the requested isolation is unavailable, explain why and ask whether to change agents or choose another supported pair. Never silently reduce isolation or switch billing methods.

Example for Codex on a host with only Native and SBX available

> I recommend SBX workspace for daily use. Codex stays on the host and its workspace tools run in the VM. SBX hosted also moves Codex into the VM for stronger isolation and requires a separate subscription sign-in there. Native runs directly on the host. Which would you like?

## 3. Prepare only the chosen backend

Skip installation for Native. Get approval for software installs, file changes and restarts. A successful check verifies prerequisites only.

### SRT

Octomate currently requires macOS for SRT. Locate `npm` and `srt` with `command -v`. If needed, install Node.js with npm and run `npm install -g @anthropic-ai/sandbox-runtime`. The resolved srt entry needs its adjacent SDK index.js.

Locate [VSCodium REH](https://github.com/VSCodium/vscodium/releases) 1.143.17232 or newer for the host architecture. Check for executable node and product.json in the same directory. Use its absolute path in both the check and the config.

```sh
octomate habitat setup srt --check --reh-dir "/absolute/path/to/reh"
```

### SBX

Check `uname -s` and `uname -m`. On macOS require Apple Silicon and version 14 or newer (`sw_vers -productVersion`). On Linux require Ubuntu 24.04 or newer, x86_64 or aarch64, and `test -r /dev/kvm && test -w /dev/kvm` as the service account. Other hosts cannot run local SBX in this version.

Use [SBX 0.51.0](https://github.com/docker/sbx-releases/releases/tag/v0.51.0) without sudo and a trusted matching agent image pinned by digest. For hosted mode the image must contain the desired agent CLI. Agents sharing one named habitat share that user's VM.

```sh
sbx version
octomate habitat setup sbx --check
```

- If Docker access fails, have the user run `sbx login` in a separate private terminal. Wait for “done” or “skip”. Stop on “skip”.
- If `sbx settings get ssh.agentForwardingEnabled` reports enabled, explain the impact on other sandboxes. With approval run `sbx settings set ssh.agentForwardingEnabled false` then `sbx daemon restart`.
- Repeat the check after the relevant fix. Stop on unresolved failures. This command does not create the user's VM or sign in an agent.

## 4. Apply the selected pair and verify

Confirm the service's active config directory. Use `OCTOMATE_HOME`, then `config` under an explicit `OCTOMATE_DATA_ROOT`, otherwise `.octomate/config` in the service working directory or owner's home. If a file may contain credentials, give the user the proposed change to merge privately.

For a new backend, merge only the chosen entry into octomate.yaml. Keep Native and other existing entries. Replace example paths and the image with verified values, including the real 64-digit SHA-256 digest.

```yaml
habitats:
  native: {type: native}
  srt:
    type: srt
    reh_dir: /absolute/path/to/reh
  sbx:
    type: sbx
    image: "registry/repository@sha256:<digest>"
```

For a personal choice, use an already authorized client. Fetch `GET /api/system/profile/preferences` immediately before the approved change. Replace just `agents[agent_id].habitat` with the chosen name and mode, then send the full merged document to `PUT /api/system/profile/preferences`. A partial PUT loses other preferences. Without authorized access, give the owner the pair to apply and leave it pending.

Ask before changing a deployment default shared by other users. For an approved default, merge **both** fields under the existing agent in tentacles.yaml. Omitting mode can select hosted on SBX. Preserve other fields and avoid changing the pool's mode order. Creating an explicit agent entry can override automatic discovery.

```yaml
habitat:
  name: sbx
  mode: workspace
```

Replace both values with the selected pair. After config edits have the owner restart Octomate through its normal launcher. Confirm the effective pair, including saved preferences. For hosted SBX subscriptions follow the private guest sign-in in connect-agent once Octomate has provisioned the VM. For API credentials use configure-provider. Ask before any billable test. Report the agent, habitat, mode and whether a new run verified them or which step remains.
