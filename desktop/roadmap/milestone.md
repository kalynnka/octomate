# Octomate Desktop · Tier 1

**Goal** — On a clean Mac, open Octomate, choose a username and start working locally without a password, cloud account or external messaging channel. Reopening the app returns to the same projects and conversations.

**Next decision** — Agree on how the desktop establishes a session for the local owner. The Electron shell currently needs a running server.

Work through one checkbox at a time. When a unit passes its checks, mark it complete and record the verification beside it. Keep unresolved choices with the unit they affect.

## Boundaries

- One macOS user owns one local service and one local Octomate identity. The app-managed service listens only on loopback. External channels are optional.
- Keep Electron, OS integration, service management and desktop-only onboarding in [desktop/](../). Keep the [React workbench](../../app/) usable in an ordinary browser.
- Desktop selects defaults through normal Octomate configuration. Keep service policies configurable for both standalone and app-managed deployments. Preserve existing standalone settings.
- Keep the service connection separate from the user signed in to it. A future remote connection must be able to coexist with the local one without replacing its owner, session or data.

## 0. Shared app and Electron shell

- [x] Move the React workbench to `app/` and use Octomate as the product name. Keep `TrunklineTentacle` as a static host with `type: web`, a configurable instance name and `static_dir`.
- [x] Launch Electron independently from VS Code or `pnpm --dir desktop start`. Load an existing deployment through `OCTOMATE_DESKTOP_URL` and reuse browser sessions, HTTP and WebSockets.

Verified on branch at `d6ede018` — 579 frontend tests, 422 focused Python tests and 16 Electron checks with a local fixture passed. The shell has no bundled service yet.

## 1. Local identity and session

- [ ] **Discuss the trust boundary first.** Decide how the desktop proves it owns the local service on first launch, reopen and reconnect. Define what a browser visiting the same address can do and what signing out means. Loopback access alone must never grant an owner session.
- [ ] Let the user choose a username during setup. Create one persistent local owner without requiring a password. Relaunching must reuse the same user ID. An existing data directory must never silently change owners.
- [ ] Establish a session without a login prompt. Verify HTTP, WebSockets, project and file ownership, and channel profile linking. Confirm that an unrelated client cannot obtain the session and that ordinary server login still works.

The [user model](../../octomate/schemas/user.py) already permits an unset password hash. [Password login and password changes](../../octomate/managers/auth.py) currently require an existing hash. Local session establishment needs its own design.

## 2. User-scoped data and a bundled service

- [ ] Resolve configuration, SQLite, managed project volumes, attachments and logs under a configurable data root. Default desktop to `~/.octomate/`. Verify identical paths when launched from Finder and a terminal. Preserve external project locations and existing configuration.
- [ ] Prepare a fresh installation with the native habitat by default. Verify first launch and repeat launch using disposable data. Existing installations must retain their selected habitats.
- [ ] Bundle Python, the server, required integrations and the compiled `app/dist/` assets. Verify startup without developer tooling or a separate web server.
- [ ] Start or attach to exactly one service for this installation. Verify readiness, window close, reopen and quit. Refuse to attach to an unrelated service occupying the expected port.

## 3. Agent setup

- [ ] **Next step for provider assignment.** Move provider selection into shared agent configuration, separate the ACP adapter setting and let each agent declare supported API formats. Remove the Codex-specific startup check. Decide how to handle saved selections when an operator removes a provider or disables a habitat mode.
- [ ] Support first launch with no agents. Today [the API channel requires an agent](../../octomate/config/channels.py). Decide how setup remains accessible until one is ready. Test on a clean account.
- [ ] Discover supported agents from the user's existing installations and configuration. Distinguish installed, configured and usable agents. Enable ready agents automatically without copying credentials or overriding explicit choices.
- [ ] Allow manual addition, editing and disabling of agents and providers, including multiple named [ACP agents](../../octomate/config/acp.py). Verify that a rescan and restart preserve manual settings and disabled entries.

## 4. Files and workspaces

- [ ] Reveal a local project or workspace in Finder and open it directly in VS Code when the same directory is accessible on this Mac. Cover native and host-backed SRT workspaces. Retain the existing remote access path for SBX and remote workspaces.
- [ ] Decide how attachments expose their location. Distinguish an original file, a managed copy and a temporary workspace copy. Verify that **Reveal in Finder** opens the intended file and **Save As** works when only content is available.

## 5. Optional channels and background operation

- [ ] Define which tentacles can start, stop or change configuration at runtime. Exercise an agent and a channel through enable, disable and re-enable without duplicate routes or connections. Decide which mount changes require a service restart.
- [ ] Offer background operation with explicit permission. Verify that a channel stays connected after the window closes, registering a per-user service never starts a second instance, and opting out removes automatic startup.

## 6. First-run experience and release

- [ ] Design the shortest setup flow around the decisions above. Show the local username, detected agents and manual setup. Offer optional settings when relevant. Verify both a clean Mac and an existing agent installation.
- [ ] Build a skippable, replayable desktop tour over the real workbench. Spotlight one control at a time, animate focus between steps, and support Back, Next, keyboard navigation and reduced motion.
- [ ] Package and verify the macOS app on a clean machine. Check first launch, offline access to existing local data, upgrade preservation and uninstall behavior. Measure Electron and Python separately at startup, idle, during a live turn and with the window closed.

## Future work outside Tier 1

- Optional GitHub sign-in or another identity provider. Decide how a verified identity can be linked to an existing local owner without losing history.
- A remote Octomate server with its own login alongside the local service. Keep credentials, sessions, projects and native filesystem permissions scoped to each connection. Matching usernames do not imply the same identity.
