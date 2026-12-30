---
name: connect-agent
description: Connect Codex, Claude Code or DeepSeek to Octomate. Use for missing CLI sign-in or a subscription that needs separate authentication inside a hosted SBX VM.
---

# Connect one agent

Start with the chosen habitat, mode and authentication method. If undecided, use setup-habitat to offer compatible choices. Recommend workspace when available, or hosted SBX for the strongest host isolation.

- **Native or workspace** — Check the host CLI under the service account and its actual runtime profile. A managed workspace can use a separate profile from the user's interactive shell.
- **Hosted with a subscription** — Check the agent inside its habitat. For SBX follow the private guest steps below. Host or Docker sign-in alone cannot verify a guest subscription.
- **Configured provider** — Verify provider compatibility with configure-provider. Skip subscription login for that route. Never change the billing method without the user's choice.

**Before Claude Code subscription sign-in on hosted SRT**, explain that an approved shell command can read Claude's own login file because the shell shares Claude's sandbox. Read and Edit restrictions alone cannot prevent this. Offer hosted SBX for stronger host isolation and let the user decide before continuing. Never probe the credential file.

If the login flow or profile is unclear, read the relevant [agent guide](https://kalynnka.github.io/octomate/en/usage/agents/) and check the installed CLI's login help. See [Claude Code](https://kalynnka.github.io/octomate/en/usage/agents/claude-code/) for the SRT limitation.

## Check availability

Locate only the requested CLI. Substitute `claude` or `dsh` for `codex` as appropriate. Check for configured executable and profile overrides if the service and terminal disagree. Install software only with approval.

| Shell | Find the executable | Check Codex | Check Claude Code |
| --- | --- | --- | --- |
| POSIX | `command -v codex` | `codex login status </dev/null >/dev/null 2>&1` | `claude auth status </dev/null >/dev/null 2>&1` |
| PowerShell | `Get-Command codex -CommandType Application` | `codex login status *> $null` | `claude auth status *> $null` |

Run the status check noninteractively. Keep output suppressed because it can include account details or a masked key. Read the exit code immediately with `echo $?` in a POSIX shell or `$LASTEXITCODE` in PowerShell after the executable ran. If the executable cannot start, report that instead of interpreting a previous exit code.

A zero exit status indicates that the CLI reports a login. A failed check alone does not establish why. DeepSeek has no equivalent status command. Use `dsh --version` for availability only and ask the user to confirm configuration privately.

## Hand off authentication

If sign-in is needed, give the user the command for the selected CLI. They run it in a separate private terminal and complete browser or device authorization themselves. Wait for “done” or “skip”. Stop that login on “skip”. Never launch interactive login in an agent-controlled session, read credential stores, request codes or links, or ask for screenshots or copied output. If a secret is shared, do not repeat or use it. Recommend private rotation.

### Hosted SBX subscription

Give these steps to the user. They control both the host and guest terminals during login.

1. On the host, run `sbx ls --quiet` as the service account. Find the exact Octomate VM for the selected habitat and owner. Its name follows `octomate-<habitat-name>-<owner UUID without hyphens>`. If missing, have Octomate prepare the chosen habitat first. If ownership is unclear, stop. Never guess, create a replacement VM or ask for the listing.
2. Replace SANDBOX with that exact name. Opening the shell can start a stopped VM.

```sh
sbx exec -it --user agent SANDBOX bash --noprofile --norc
```

3. Inside the guest, target Octomate's persistent profile. Stop if the home is missing or inaccessible.

```sh
test -d "$OCTOMATE_HABITAT_HOME" && cd "$OCTOMATE_HABITAT_HOME" || exit 1
export HOME="$OCTOMATE_HABITAT_HOME"
```

4. Run only the selected agent's login if its guest status is signed out. For Codex use `CODEX_HOME="$HOME/.codex" codex login --device-auth` when device login is supported. For Claude Code use `CLAUDE_CONFIG_DIR="$HOME/.claude" claude auth login --claudeai`. Check the guest CLI's login help for version-specific options. Keep all prompts, codes and links private.
5. Recheck status in the same guest with the same profile variable. Repeat only for other requested subscription agents. Run `exit` to leave the guest. Tell the agent only which sign-ins succeeded or remain pending.

## Connect and verify

- The local app can discover signed-in CLIs at startup. Other deployments may require explicit agent entries. Confirm the active config folder from the service's `OCTOMATE_HOME`, data root or working directory. Explicit entries in `tentacles.yaml` supersede discovery.
- Respect disabled agents. With consent, merge `enabled: true` and `host_provider: true` into the selected CLI's existing entry if needed. Preserve profile overrides. If the file may contain secrets, provide the change for the owner to apply privately.
- Never copy host profiles, cookies or SSH keys into a guest.
- After host discovery or configuration changes, have the owner restart Octomate through its usual launcher or service manager. Recheck only the relevant status. Verify the agent, model and habitat on the next authorized run. Get consent before a paid test. If no CLI is wanted, offer configure-provider for Inkling.
