# Trunkline — the Octomate web console

React + TypeScript + Vite implementation of the **Trunkline Console** design
(Claude Design project, Lonetrail design system). One screen, five panels:
threads sidebar · Control rail · review dossier · chat ledger · timeline,
over a status bar. See `DESIGN.md` for the visual world and `PRODUCT.md` for
product truth.

```bash
pnpm install
pnpm dev        # http://localhost:5173 — proxies /api and /oauth to 127.0.0.1:8000
pnpm build      # tsc -b && vite build
pnpm lint       # oxlint
```

The console is live-only for thread data: when the Octomate server is down
the status bar shows `relay offline` and the ledger surfaces stay empty
(only the shell's channel/control/status panels keep their mock
stand-ins). With the backend running it is an entry and a reader: every channel's threads and ledgers are read live from
`/api/trunkline`, directives create or continue threads on the trunkline
channel itself, and other channels' threads are read-only views. In production there is a single entry —
`octomate service serve` serves the enabled Trunkline channel's
`static_dir` at `/` alongside the API. Build with `pnpm build`, then set
`static_dir` in `channels.yaml` to the compiled `dist/` directory. Leaving it unset
keeps the console API available without static files; the Vite dev server is only
for HMR.

Use `octomate service serve --reload` for backend development. This runner starts
tentacles after the API listener opens and stops them before it closes, so runtime
hooks can be delivered during both phases. A direct Uvicorn factory launch serves
only the API; it does not enter tentacle contexts.

## Checking UI changes

Run commands from `trunkline/`. Start with the affected Node tests, lint and
TypeScript. These checks run without opening a browser.

```sh
node --test tests/workspace.test.ts     # example for workspace RPC changes
pnpm lint
pnpm exec tsc -b
```

Use `pnpm test` for all Node tests. This is the test command in Trunkline CI.
For a change that depends on rendering or interaction, run the relevant browser
cases together once the change is ready. Check desktop and mobile layouts when
both are affected. Small edits do not each need a browser run.

Install Google Chrome (stable) and run `uv sync --locked` from the repository
root to install the fixture dependencies. Playwright launches Chrome in
headless mode with a temporary profile. It starts Vite on port 5174 and a
fixture server on port 8765. The browser tests need neither a running Octomate
service nor a database.

```sh
pnpm test:browser workspaceExplorer.spec.ts -g 'breadcrumb picker'
pnpm test:browser --list                # list cases without launching Chrome
pnpm test:browser                       # full browser suite
```

The runner uses one worker and stops at the first failure. If Chrome crashes
on launch, check the installation and process permissions before trying again.
Verify that the test browser and both fixture servers have exited. Leave other
browser sessions alone.

## Organization

```
trunkline/
├── index.html                  # entry + design direction contract (comment)
├── public/fonts/               # vendored Lonetrail faces (Novecento, Plus Jakarta)
└── src/
    ├── main.tsx                # styles + root render
    ├── App.tsx                 # query client, theme bootstrap, the auth gate
    ├── styles/
    │   ├── lonetrail.css       # DS tokens (verbatim): colors, type, shape, both themes
    │   ├── motion.css          # DS motion (verbatim): lt-* utilities, keyframes
    │   ├── decorators.css      # DS decorators (verbatim): gridpaper, dotband
    │   └── console.css         # console layer: trk-* tokens, rails, hover utilities
    ├── components/             # DS primitives: Icon, Button, BarChart, TriStripe,
    │   └── …                   #   Fold/Disclose, text style helpers
    ├── lib/
    │   ├── api/
    │   │   ├── types.ts        # console domain types (render shapes)
    │   │   ├── events.ts       # wire types: 1:1 mirror of the trunkline SSE union
    │   │   ├── client.ts       # /api/trunkline endpoints + SSE reader
    │   │   ├── auth.ts         # /api/auth endpoints; apiFetch (CSRF header, refresh-on-401)
    │   │   ├── live.ts         # wire payloads → render shapes (threads, feelers)
    │   │   ├── index.ts        # api = live thread data + mock shell surfaces
    │   │   ├── hooks.ts        # TanStack Query hooks
    │   │   ├── fold.ts         # TurnFold: wire events → ledger cards (live + replay)
    │   │   └── mock/           # shell-surface stand-ins (channels, control, status)
    │   ├── queryClient.ts      # shared QueryClient (store invalidates after runs)
    │   └── useRailDrag.ts      # drag-to-resize for the four rails
    ├── state/
    │   ├── console.ts          # zustand store: selection, panels, theme, ledger
    │   │                       #   overlays, feelers, live run driving
    │   └── auth.ts             # session store: boot/restore, sign in/out, expiry
    └── features/
        ├── auth/               # AuthGate, LoginPage, RegisterPage (invitation
        │                       #   link/code), AccountPanel (API keys)
        ├── shell/              # ConsoleShell (layout, thread boot), StatusBar
        │                       #   (live health, account, sign out)
        ├── threads/            # ThreadsSidebar: channel letter-rail + thread tree
        ├── chat/               # ChatMain, ChatHeader, Project/NewThread strips,
        │                       #   ChatLog + cards (tool/think/plan/feelers/files…),
        │                       #   Composer (assistant-ui), SessionBar, runtime.tsx
        ├── review/             # ReviewPanel: dossier tabs, diff/clean, line
        │                       #   quotes + comments that ride the next send
        ├── timeline/           # TimelinePanel: per-session event index
        └── control/            # ControlRail + ControlPage (Agents/MCP/Profile/
                                #   Dashboard/Settings)
```

Architecture rules of thumb:

- **Domain shapes mirror the backend** (`Thread`, sessions ≈ `Conversation` +
  `Handoff`, feelers ≈ `DeferredAction`, projects ≈ `Project`). Swapping a
  mock for a real endpoint is a change in `lib/api`, never in features.
- **`@assistant-ui/react`** owns the chat runtime: the ledger's chat turns
  feed an external-store runtime (`features/chat/runtime.tsx`), the composer
  is `ComposerPrimitive`, and send flows through `onNew` into the store's
  send path. The ledger DOM itself is bespoke — it is an auditable ledger,
  not a bubble list.
- **Live turns** stream over `POST /api/trunkline/threads/{key}/messages` as
  the backend's native event union (`lib/api/events.ts`), folded into ledger
  cards by `lib/api/fold.ts`. Thinking and tool cards live for the length of
  that stream: history reloads as the chat ledger alone, because the transcript
  they would be rebuilt from is the agent's own and never leaves the relay.
  Other channels' threads are read-only views of the same ledger.

## Accounts (`/api/auth`)

The console is private to a local account. `AuthGate` boots
by asking `/api/auth/me`; a 401 anywhere is met with one `POST /refresh` and a
retry (shared across concurrent requests, since the refresh token is
single-use), and a 401 that survives that returns the console to the login
page with a "session expired" notice. A `/#invitation=…` link from
`octomate service invite --url` opens the registration page with the token filled in
and struck from the address bar; a bare code can be pasted instead. The status
bar carries `@username` (opens the Profile page, which hosts the account panel:
identity and API keys — issue with scopes and expiry, copy once, revoke) and
Sign out, which also clears the
query cache and the console's selection. Every write carries
`X-Octomate-Request: 1`, which the relay requires of cookie-authenticated
requests.

| Endpoint | Use |
| --- | --- |
| `GET  /me` | session restore on boot; the signed-in identity (name, `@username`) |
| `POST /login` · `POST /register` | the login and registration pages; cookies are the reply |
| `POST /refresh` | one rotation per lapsed access token, shared by every request that met the 401 |
| `POST /logout` | the status bar's Sign out |
| `GET · POST /api-keys` · `DELETE /api-keys/{id}` | the Profile page's key list, issue (name, scopes, expiry), and revoke |

## Backend endpoints used today (`/api/trunkline`)

The reads answer with the backend's own rows (`octomate/schemas/`), not a
console-shaped copy, and they nest the way the domain does — thread ›
conversation › run. `lib/api/events.ts` mirrors them field for field. All of
them are private to the signed-in account.

| Endpoint | Use |
| --- | --- |
| `GET  /health` | status-bar relay chip (offline/degraded/nominal), 15s poll |
| `GET  /routes` | new-thread agent·model picker; the pick rides only a thread's first directive (routes are fixed after that — re-routing awaits a manual handoff verb) |
| `GET  /permissions` | each registered agent's approval vocabulary, in the order ⇧⇥ steps through it — a provider's own scale, never a shared one — plus the configured default a conversation declaring nothing runs under. Absent agents cannot be switched: a tailed runtime's posture is read, not set |
| `GET  /agents` | the Agents page: every registered agent with its whole catalog — each model, what that route claims to be for, the effort levels it takes, its gateway half, and the sessions it is driving or reading. `/routes` answers the composer's narrower question and keeps only the entry agent's default |
| `GET  /profile` | the Profile page: the signed-in account, every channel identity bound to it, and every registered OAuth connector with this user's grant. `/api/auth/me` stays the boot read and answers the first alone |
| `GET  /threads` | every channel's threads (sidebar), newest first, each with its handoffs — without its messages |
| `GET  /threads/{id}` | one thread and its handoffs, by row id — any channel's |
| `GET  /threads/{id}/messages` | the chat ledger, oldest first; fetched when a thread is opened, never with the listing |
| `GET  /threads/{id}/conversations` | the thread's conversations, each carrying its runs — where each run ran (`cwd`), and which are a subagent's |
| `GET  /threads/{id}/project` | the project the work is in, or null; read-only and frozen on the thread |
| `GET  /threads/{id}/batches` | feelers still waiting, so a reload re-renders the cards a run is blocked on |
| `POST /threads/{id}/messages` | send a directive; SSE of the native run events — a fresh id creates the thread, an existing id continues it. `{id}` here is the platform thread key, not the row id the GETs take. Carries the posture picked for a thread that has no row yet |
| `PATCH /conversations/{id}/permission-mode` | switch a live conversation's approval posture; a run reads it as it starts, so the switch lands on the next turn |
| `POST /batches/{id}/resolve` | answer a feeler; SSE of the resumed run |

The MCP page reads two endpoints outside this prefix, because the rows are the
account's own rather than the console's: `GET /api/mcp` lists the MCP servers
this account installed (enabled and disabled alike) and `GET /api/mcp/tentacles`
the configured tentacles that can supply one. The console only reads them —
installing, enabling and revoking are the agent's own management tools, and a
second door onto them would be a second place to keep correct.

The SSE payloads are pydantic-ai's own `AgentStreamEvent` union plus
octomate's extension events, serialized natively (see
`octomate/capabilities/harness/events.py` (`WireEvent`) and its mirror
`src/lib/api/events.ts`). The dev server proxies same-origin
(`vite.config.ts`) because the backend ships no CORS middleware; production
serves `dist/` from the same FastAPI app.

## APIs the console needs that don't exist yet

Grounded in the current backend (`octomate/schemas/`, `octomate/managers/`):
the domain models exist, the HTTP surface doesn't. Now served by
`/api/trunkline`: thread list/detail with sessions and pending batches,
directive streaming with implicit thread create/continue, route list, and
feeler resolve (the old items 2, 3, 6, 7). Still missing:

1. **`GET /api/channels`** — channel tentacles with label/kind/health
   (`Octomate.channels`; sidebar channel rail and status-bar chips still use
   the static mock channel list).
2. **Server-paged ledger history** — `GET /threads/{id}/messages` answers with
   the whole ledger, and the console pages it client-side (latest page first,
   earlier on scroll-up). A `?before=` cursor is wanted once one thread's
   ledger outgrows one response.
3. **Running indicators for threads outside the open panel** — the thread list
   already watches user-topic metadata changes, and the open thread has its own
   live stream. Lifecycle notifications for the other threads remain to be added.
4. **Thread create with a project** — a directive registers the thread but
   carries no workspace binding, so a console thread is never in a project.
   The new-thread strip says so rather than offering a picker: a thread's
   project is written with the thread, from the directory its session ran in,
   and is frozen after (`GET /threads/{id}/project` reads it).
5. **`GET /api/projects`** — the registry itself (`ProjectManager.projects`),
   for a reader that wants every known root rather than one thread's. No
   registration endpoint is wanted: a project is discovered from the native
   session found running in it. Plus **git state per project** (branch, dirty,
   ahead/behind), which no backend component provides — the project strip
   leaves the chip out until one does.
6. **Agent pool and hook state** — `GET /api/trunkline/agents` answers the
   models, effort ranges, gateway half and live session counts, which is what
   the Agents page shows. What it still leaves out is the harness pool: how many
   runtime slots an agent holds and which native hooks are attached, neither of
   which any component reports.
7. **MCP warm/cold status and per-tool budgets** — the MCP page reads
   `GET /api/mcp` and `/api/mcp/tentacles` for the rows and
   `GET /api/trunkline/profile` for connector grants, so a server's
   configuration and a grant's standing are live. Whether a client is *warm* is
   not: `McpManager` holds the pooled clients in process and nothing publishes
   their state, so the page reports `enabled`/`disabled` — the configured fact —
   and no latency, which nothing measures.
8. **`GET /api/users`** — the whole registry: users, their linked channel
    profiles and grant state (`UserManager`). No page wants it today — Profile
    answers for the signed-in account alone (`GET /api/trunkline/profile`) — so
    this is for a roster view that does not exist yet.
9. **Writing a profile** — the Profile page is a reader. `/api/auth` changes a
    password and issues keys; a display name, a handle and a reply-route
    preference have no endpoint and no column, so the page shows the identity
    rather than offering to edit it.
11. **`GET /api/stats` · `GET /api/activity`** — dashboard tiles, gateway-verb
    counts, relay feed (no aggregation exists; needs counters or queries over
    threads/runs/handoffs).
12. **`GET /api/settings`** — provider/hook/observability snapshot of the
    resolved `OctomateConfig` (Settings page).
13. **`GET /api/spills/{handle}`** — read a spilled tool output
    (`SpillStore` exists with no HTTP surface; spill chips link to it).
14. **Dossier review** — file artifacts with revisions and line comments
    (review panel): no backend concept yet; closest seam is conversation
    artifacts + a `plan.apply_edits`-style tool contract.
15. **Gateway destinations** — Teleport and Summon are wired through the chat
    header. Incoming Trunkline crossings and destination visibility still need
    work; see the [Trunkline guide](../docs/usage/channels/trunkline.md).
16. **Auth + CORS** — invited local accounts use HttpOnly
    sessions and private thread access, and the console signs in through them
    (see Accounts above). The console and API share an origin; cross-origin
    access is not enabled. Password reset and channel-account binding remain
    backend follow-ups, so the console has no page for either.
17. **A title on the thread row** — the sidebar names each thread by its
    surface (the platform thread key), because a listing carries no messages
    and reading one line per thread would be a request per row. The fix is a
    column on the thread, written from its first human message.
