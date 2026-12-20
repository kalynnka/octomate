---
title: Presets & YAML
description: Configure the packaged GitHub MCP OAuth preset via octomate mcp preset or equivalent YAML, and connect user accounts via Trunkline or chat.
---

`octomate-cli` currently ships **GitHub** as its built-in OAuth provider preset (also offered during `octomate service init --prepare`). The packaged preset (`cli/octomate_cli/presets/github.yaml`) supplies GitHub's OAuth endpoints, scopes, and both device-code and browser flows:

| Preset variant | CLI option | Endpoint | Tools offered |
|---|---|---|---|
| GitHub (standard) | *(default)* | `https://api.githubcopilot.com/mcp/` | GitHub's full default remote MCP toolset |
| GitHub (read-only) | `--read-only` | `https://api.githubcopilot.com/mcp/readonly` | Read-only subset of that toolset |

Other providers can be declared directly using Octomate's built-in `oauth`, `bearer`, or `bare` MCP tentacle types (see [MCP Connectors](/en/usage/mcp/)).

## 1. Register a GitHub OAuth App

Create a GitHub OAuth App in GitHub Developer Settings:

1. Enable **Device Flow** (so users can authorize with a one-time code even from chat).
2. Register the Authorization callback URL as `<your-octomate-origin>/oauth/github/callback` (replace `github` if you pick a custom tentacle ID below).
3. Copy the **Client ID** and generate a **Client Secret**.

The callback origin must match `oauth.callback_base_uri` and be reachable from the authorizing user's browser (a private Tailnet origin works fine). The OAuth App belongs to the deployment; each user authorizes their own GitHub account afterward.

## 2. Generate the YAML entry

Run on the server host with `octomate-cli` installed:

```sh
export OCTOMATE_HOME="/absolute/path/to/your/config"
octomate mcp preset github --client-id '<your-oauth-app-client-id>'
```

- Omitting `--client-id` prompts interactively.
- `octomate mcp preset` merges into `$OCTOMATE_HOME/tentacles.yaml`, refuses to overwrite an existing tentacle ID, and rewrites YAML without preserving comments.
- To inspect the generated block before merging, pass `--output /tmp/review-tentacles.yaml` (presets expand into plain tentacle YAML — there is no `preset:` config key).
- To add a separate read-only offering alongside or instead of the standard one:

```sh
octomate mcp preset github --client-id '<your-oauth-app-client-id>' \
  --name github_readonly --read-only
```

Its secret environment variable becomes `OCTOMATE__TENTACLES__GITHUB_READONLY__CLIENT_SECRET` and its callback path becomes `/oauth/github_readonly/callback`. Keep the tentacle ID stable once users install it.

:::note[Read-only tools, unchanged OAuth scopes]
`--read-only` targets GitHub's read-only MCP endpoint, but the preset still requests GitHub's standard OAuth scope list (which includes write scopes). Review the consent screen before approving.
:::

## 3. Supply secrets and restart

1. Provide `OCTOMATE__TENTACLES__GITHUB__CLIENT_SECRET` in the server environment (or set `client_secret:` in the YAML block; if using `.env`, remove any YAML placeholder).
2. Verify `oauth.callback_base_uri` and `oauth.encryption_key` are configured ([Server & Paths](/en/get-started/config/server/)).
3. Run the [read-only configuration check](/en/get-started/config/server/#validate-without-starting) and restart Octomate.

<details>
<summary>Equivalent manual YAML for the standard GitHub preset</summary>

```yaml
tentacles:
  github:
    type: oauth
    url: https://api.githubcopilot.com/mcp/
    client_id: your-oauth-app-client-id
    scopes:
      - repo
      - read:org
      - read:user
      - user:email
      - write:packages
      - project
      - gist
      - notifications
      - workflow
    scope_separator: ","
    invalid_credentials_errors: [invalid_grant, invalid_client, bad_refresh_token, incorrect_client_credentials]
    flows:
      - type: device
        device_authorization_endpoint: https://github.com/login/device/code
        token_endpoint: https://github.com/login/oauth/access_token
      - type: authorization_code
        authorization_endpoint: https://github.com/login/oauth/authorize
        token_endpoint: https://github.com/login/oauth/access_token
        token_endpoint_auth_method: client_secret_post
```

</details>

## 4. Connect a user account & verify

Generating the offering does not sign anyone in. Each user connects their own GitHub account under a personal namespace (such as `github_work`) through either **Trunkline** (`MCP → Tentacles → Install`) or a **chat conversation** ([Trunkline & Chat](/en/usage/mcp/manage/)). Verify with a read-only prompt:

> Use my `github_work` connection to list open issues in `<owner>/<repo>`.
