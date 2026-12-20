---
title: Skill Packs
description: Install user-owned Agent Skill Packs from GitHub, Vercel npx skills add, ZIP archives, or file maps and expose them to agents via Octomate MCP.
---

A **Skill Pack** is a validated snapshot of standard Agent Skills (`SKILL.md` plus relative supporting files) stored privately under your Octomate account and served through `Octomate MCP` (FastMCP `SkillManifestProvider`) so both driven and local agents can discover and read skills on demand.

## Supported installation sources

Install skills through `Trunkline` (**Settings → Skills**) or ask an agent to call `skill_install`:

| Source | How to install | Safety & validation rules |
|---|---|---|
| **GitHub URL** | Pass a public repository or skill subdirectory URL | Fetches a static snapshot at a pinned commit using restricted Git — never runs repository scripts |
| **Vercel `npx skills add`** | Paste an `npx skills add ...` command (`source: vercel`) | Parses the source specification without ever executing `npx`; `--skill <name>` selects one skill, omitting it installs the whole pack |
| **ZIP archive** | Upload a standard skill ZIP in `Trunkline` | Up to 512 unencrypted regular files, 16 MiB maximum, validated entirely in memory |
| **Direct file map** | Pass a `{path: content}` map containing `SKILL.md` (`utf-8` or `base64`) to `skill_install` | Validated by FastMCP as a complete pack before persisting atomically |

> Install this GitHub skill directory into my account and confirm its `SKILL.md` is discoverable.

## Ownership and removal

- **Per-user isolation:** Every installed Skill Pack belongs strictly to your Octomate account and is shared across your `Trunkline`, linked IM channels, and local native agents connected to `Octomate MCP`.
- **Per-skill removal (`skill_remove`):** Remove an individual skill by ID (or from `Trunkline`) without affecting sibling skills in the same pack. Removing the last remaining skill automatically prunes the empty pack.
- **Pinned snapshots:** Skills are validated and stored at install time, so agents read them reliably without hitting external networks during a run.
