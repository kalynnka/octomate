---
title: Workflow & Releases
description: Planning conventions, Conventional Commit PR titles, squash merges, three-package Release Please releases, and wire-protocol compatibility.
---

Octomate follows a lightweight written-plan workflow and releases its three Python packages independently through Release Please.

## 1. Planning & reviewable units

Larger changes are written up before implementation as a project plan (covering **TL;DR**, **Outcome**, **Not this**, **What already exists**, **Requirements**, **Direction** including rejected alternatives, **Units**, **Risks**, **Open questions**, and **Acceptance**) and broken down into single-diff reviewable units.

- **Layer order:** split cross-layer changes in reading order — schema and model first, then managers, then call sites.
- **Amending plans:** treat plans as records rather than mutable drafts — strike through superseded decisions and record the dated replacement underneath so future readers know which alternatives were already weighed (only settled open questions are deleted).
- **Branch naming:** `<kind>/<slug>` using `feat`, `fix`, `docs`, `chore`, `refactor`, `test`, or `perf` (never prefix branches with an author or agent harness name).

## 2. Pull requests & Conventional Commits

All pull requests merge with **Squash and merge** (merge commits and rebase merges are disabled). Keep the default squash title (matching the PR title) and empty squash body so each PR produces exactly one clean changelog entry.

The [PR title check](https://github.com/kalynnka/octomate/blob/main/.github/workflows/pr-title.yml) enforces:

```text
<kind>: <lowercase description>
<kind>(<scope>): <lowercase description>
<kind>(<scope>)!: <breaking change description>
```

- **Allowed kinds:** `feat`, `fix`, `docs`, `chore`, `refactor`, `test`, `perf`.
- **Breaking changes (`!`):** place `!` immediately before `:`. Because the squash commit body stays empty, the title must carry `!` and name which package breaks via scope (`core`, `cli`, `protocol`, or comma-separated `core,cli`). Feature scopes like `gateway` or `inkling` (or no scope) apply to `octomate` core.
- **Consumer ranges:** when a breaking change in `protocol` or `cli` affects downstream consumers, update their compatible version ranges in the same PR.

## 3. Independent three-package releases

Three Python distributions release independently from one consolidated Release Please pull request:

| Package | Source path | Git tag |
|---|---|---|
| `octomate` | `octomate/` and root project metadata | `octomate-vX.Y.Z` |
| `octomate-cli` | `cli/` | `octomate-cli-vX.Y.Z` |
| `octomate-protocol` | `protocol/` | `octomate-protocol-vX.Y.Z` |

- Release Please assigns commits by changed path (excluding `tests/`, `docs/`, `trunkline/`, CI, and editor config from triggering server releases — see `release-please-config.json`).
- Before `1.0.0`, breaking changes bump the minor version; features and fixes bump the patch.
- On release PR updates, the workflow runs `uv lock` and commits any lockfile change so full checks run cleanly.
- After merging the release PR, Release Please tags each changed package, CI verifies Python 3.12 and 3.13 plus throwaway server/client wheel installs, and one trusted-publisher job per package publishes to PyPI.

## 4. Wire-protocol compatibility

`octomate-cli` installs without `octomate` server code, and internal package dependencies declare compatible ranges rather than exact pins:

- A compatible server update requires **no** client release.
- Native transcript streams negotiate a **wire protocol number** at handshake (not package versions) and reject mismatches with a clear diagnostic naming both versions.
- Breaking wire changes bump that protocol number alongside the compatible dependency ranges.
- Hook endpoints and the `Octomate MCP` endpoint remain backward-compatible for older clients.

Publishing to PyPI never mutates a running deployment — see [Upgrades & Backups](/en/get-started/operations/upgrading/) for operator upgrade steps.
