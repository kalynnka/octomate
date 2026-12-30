---
name: configure-provider
description: Configure an Octomate model provider from the host terminal, including a first Inkling model when no agent CLI is installed. Leave credential entry to the user.
---

# Configure a provider

First distinguish a subscription from an API provider. If the user wants their subscription, use connect-agent for private CLI sign-in. Hosted SBX requires each subscription agent to sign in inside the selected VM. Do not ask for an API key to fix a missing guest login.

Work in the host terminal as the Octomate owner. Confirm the provider name, public endpoint origin, model ID and intended account. Reuse an existing route when possible. Codex needs OpenAI Responses support. Custom hosted API endpoints require HTTPS. Never switch providers or billing accounts silently.

If a model prefix or credential setting is unclear, read the installed version's [Inkling guide](https://kalynnka.github.io/octomate/en/usage/agents/inkling/) and the provider's official model documentation. Look up public names only. Never guess a setting or include private values in a search.

Identify the host, service account and working directory that launch Octomate. If your shell is elsewhere, give the owner the host steps. Use the service's paths and shell syntax. A client, guest or WSL shell may have a different home directory.

- Resolve the config folder from `OCTOMATE_HOME`, then the `config` directory under an explicit `OCTOMATE_DATA_ROOT`. Without either override, check the service working directory's `.octomate/config` before the owner's home equivalent.
- Octomate loads `.env` from its working directory. For a local app launch this is the data root, normally `.octomate` under the owner's home. A managed service may supply credentials through its own environment. Use the existing mechanism.

## Keep credentials with the user

- Ask only for nonsecret choices. Never request a key, token, login URL, device code, screenshot, credential file or terminal transcript. Do not read or edit .env, keychains, credential stores or secret-bearing YAML, even to verify a value.
- Show the setting name and destination. Have the user enter the value in a private local editor outside the agent session. Never route it through a command argument, shell history, clipboard tool, recorded terminal or chat. Pause until the user confirms completion or declines.
- If a secret appears, stop using that output. Never repeat, store or test the value. Advise the user to revoke or rotate it privately before continuing.

## First agent without an external CLI

Offer Inkling and wait for the user's choice. It needs a provider and an accessible model. For example, if they choose Anthropic and the installation uses `.env`, give the user its exact path and this handoff. For a service-managed environment, give the same variable name to the owner to set privately through their service manager.

> In a private terminal, open the confirmed `.env` file in your preferred local editor. Add or update the line `OCTOMATE__PROVIDERS__ANTHROPIC__API_KEY=<your key>`. Replace the placeholder, including the angle brackets, and preserve the other entries. Save and close the editor. Reply only “done” or “skip”.

If they skip, stop here. After “done”, leave the file closed. Do not ask for proof or read the value back. Environment and YAML settings can take precedence over .env. If a setting already exists, let the user resolve it privately. Never source the file.

Merge the following into tentacles.yaml with approval, replacing the placeholder with the chosen model ID. Preserve existing entries. If the file contains secrets or its contents are unknown, give the user the snippet to merge privately. The first model is Inkling's default.

```yaml
tentacles:
  inkling:
    type: inkling
    models:
      - name: "anthropic:<model-id>"
```

For a different provider, use its matching model prefix and credential setting. An agent's `provider:` field cannot pin a route.

## Verify

Have the owner restart Octomate through its usual launcher or service manager when ready. Request permission before any billable test. Confirm the requested provider and model from nonsecret run metadata if available. Otherwise report what remains unverified. Never ask for raw errors, request headers or logs.
