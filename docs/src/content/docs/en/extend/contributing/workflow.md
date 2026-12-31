---
title: Workflow & Releases
description: Plan changes, write Conventional Commits, release the Python packages and apps, and promote a Mac beta to a release candidate.
---

Octomate uses one Release Please pull request to review the next versions of three Python packages, the web app, and the Mac app. Each component has its own version and changelog.

## 1. Planning & reviewable units

Larger changes are written up before implementation as a project plan (covering **TL;DR**, **Outcome**, **Not this**, **What already exists**, **Requirements**, **Direction** including rejected alternatives, **Units**, **Risks**, **Open questions**, and **Acceptance**) and broken down into single-diff reviewable units.

- **Layer order:** split cross-layer changes in reading order — schema and model first, then managers, then call sites.
- **Amending plans:** treat plans as records rather than mutable drafts — strike through superseded decisions and record the dated replacement underneath so future readers know which alternatives were already weighed (only settled open questions are deleted).
- **Branch naming:** `<kind>/<slug>` using `feat`, `fix`, `docs`, `chore`, `refactor`, `test`, or `perf` (never prefix branches with an author or agent harness name).

## 2. Pull requests & Conventional Commits

Use **Squash and merge**. Keep the PR title as the squash commit title and normally leave the body empty. When requesting a specific version, keep the `Release-As` footer in the final commit on `main`.

The [PR title check](https://github.com/kalynnka/octomate/blob/main/.github/workflows/pr-title.yml) enforces:

```text
<kind>: <lowercase description>
<kind>(<scope>): <lowercase description>
<kind>(<scope>)!: <breaking change description>
```

- **Allowed kinds:** `feat`, `fix`, `docs`, `chore`, `refactor`, `test`, `perf`.
- **Breaking changes** use `!` immediately before `:`. For Python packages, identify the affected components with `core`, `cli`, `protocol`, or a combination such as `core,cli`. Feature scopes like `gateway` or `inkling` and an omitted scope default to `octomate` core.
- **Consumer ranges:** when a breaking change in `protocol` or `cli` affects downstream consumers, update their compatible version ranges in the same PR.

## 3. Review and publish a release

The [Release workflow](https://github.com/kalynnka/octomate/blob/main/.github/workflows/release.yml) collects releasable changes on `main` into a release PR. Review each proposed version and changelog. **Merge the release PR when you want to publish** the listed components. You can let several changes accumulate first.

| Component | Source paths | Example Git tag |
|---|---|---|
| Server | `octomate/`, `tentacles/`, root project metadata | `octomate-v0.2.0` |
| CLI | `cli/` | `octomate-cli-v0.0.8` |
| Protocol | `protocol/` | `octomate-protocol-v0.0.6` |
| Web app | `app/` | `octomate-web-v0.1.0` |
| Mac app | `desktop/`, bundled Web UI and Python core | `octomate-app-v0.1.0-beta.1` |

Before `1.0.0`, the Python packages and web app increment the minor version for breaking changes and the patch version for features and fixes.

Web fixes and core changes under `octomate/`, `tentacles/`, `pyproject.toml` or `uv.lock` also trigger a Mac release. A Mac-only fix leaves the web and core versions unchanged. Each commit appears once per changelog. A `Release-As` footer for a bundled component applies only to that component.

The workflow runs `uv lock` on the release PR. After merge, Release Please creates the tags and GitHub releases. Once checks pass, CI publishes the selected Python distributions to PyPI and attaches the web `.tar.gz` and Apple silicon `.dmg` to their respective [GitHub releases](https://github.com/kalynnka/octomate/releases), each with a `.sha256` checksum.

### Move the Mac app from beta to RC

The [app configuration](https://github.com/kalynnka/octomate/blob/main/release-please-config.json) starts at `0.1.0-beta.1`. Each subsequent app release increments the suffix automatically. GitHub marks these releases as prereleases.

1. Choose a PR that changes only `desktop/`. In the squash dialog, put the version in the commit body. Keep the blank line shown here.

   ```text
   chore(app): prepare the first release candidate

   Release-As: 0.1.0-rc.1
   ```

2. Check that the **next release PR** proposes `0.1.0-rc.1` for the Mac app. Merge it to publish `octomate-app-v0.1.0-rc.1`. Later app releases advance to `rc.2`, `rc.3`, and so on without another footer.
3. When ready for `0.1.0`, set `packages.desktop.prerelease` to `false` while keeping `versioning` set to `prerelease`. Update the [release tests](https://github.com/kalynnka/octomate/blob/main/.github/release/bundled-web.test.cjs) for the new policy. With a releasable app change pending, verify that the release PR drops the suffix before merging.

:::tip[Build a draft for testing]
Run **Actions → Release app → Run workflow** with an unused RC version to build a DMG for review. The [manual workflow](https://github.com/kalynnka/octomate/blob/main/.github/workflows/release-app.yml) creates an unpublished draft. It leaves the Release Please manifest unchanged. Reserve a different version for the automated release.
:::

## 4. Wire-protocol compatibility

`octomate-cli` installs without `octomate` server code, and internal package dependencies declare compatible ranges rather than exact pins:

- A compatible server update requires **no** client release.
- Native transcript streams negotiate a **wire protocol number** at handshake (not package versions) and reject mismatches with a clear diagnostic naming both versions.
- Breaking wire changes bump that protocol number alongside the compatible dependency ranges.
- Hook endpoints and the `Octomate MCP` endpoint remain backward-compatible for older clients.

Publishing to PyPI never mutates a running deployment — see [Upgrades & Backups](/en/get-started/operations/upgrading/) for operator upgrade steps.
