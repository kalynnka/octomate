# ZCode integration

This page records the implementation choices for the whole ZCode integration.
Update it when the integration changes, including later history, fork and child
agent work. It separates upstream constraints from choices made by Octomate.

## Evidence and version boundary

The source review uses ZCode commit
[`a4b4445141eb7d3b3e99eada9292775383bfc44e`](https://github.com/zai-org/ZCode/tree/a4b4445141eb7d3b3e99eada9292775383bfc44e).
That source snapshot and the tested desktop application, **4.1.2**, are different
version identifiers. Neither proves that every other build has the same behavior.
The ACP runtime check currently accepts Agent CLI 0.18.0 and 0.18.3.

The contracts are in the [ZCode API reference](../api/tentacles/zcode.md).
This page explains their consequences, rather than duplicating protocol fields.

## Driven sessions

| Area | Official capability or constraint | Octomate choice and visible effect | Verification |
|---|---|---|---|
| Registration | ZCode exposes its native app-server protocol; its protocol is not ACP. | A distinct `zcode` agent uses the existing ACP bridge. Channels bind to its own identity and model routes. The generic ACP entry remains available. | Registration, binding and catalog tests in `test_tentacle.py`. |
| Runtime | An installed desktop bundle includes an app-server runtime. Distribution and runtime versions are separate concerns. | Use an explicitly prepared runtime and provider configuration. Missing or incompatible dependencies fail clearly. No installation, source build, wizard or image provisioning is performed. | Runtime validation tests and prior local SRT prompt checks. |
| Sandbox | App-server starts the provider and direct tools. A model catalog probe also starts the runtime. | Driven work launches the complete provider inside SRT. Only the workspace habitat is declared compatible; native and sbx configurations are rejected. Catalog discovery currently runs on the host. Native observations do not retroactively sandbox desktop or terminal sessions. | Habitat configuration tests and local SRT integration checks. |
| Ownership | ZCode reads local configuration, provider credentials and account state. | Driven work uses the owner's configuration volume and explicit runtime inputs. Host discovery credentials are not silently copied into another user's habitat. Missing user credentials fail. The observer uses the Octomate CLI identity. | Owner isolation tests and local credential-backed SRT checks. |
| Content and tools | Native events expose text, reasoning, tool progress, requests and results. Supported attachment shapes differ from ACP. | The bridge converts supported content and events to the shared agent interfaces. Unsupported content fails explicitly. Observed display rows retain their source data alongside rendered messages and tools. | Content and record conversion tests; native journal tests. |
| Models and effort | The runtime reports provider-qualified models, allowed reasoning levels and defaults. | Catalog refresh updates routes; selections are checked before sending. The integration does not invent a model or effort absent from the runtime. | Catalog changes, invalid selections and real model discovery checks. |
| Plan and permissions | Plan is an independent execution setting; permission mode governs tool approval. | Turning Plan on does not grant tool access or select a permission mode. Approvals and supported questions use Octomate's shared deferred actions. | Control and approval tests, plus prior real SRT checks. |
| MCP | ZCode supports native MCP configuration. | The CLI manages only Octomate's entry. OAuth credentials remain ZCode-managed, or an explicitly selected API key is installed. Driven gateway access remains scoped to the invocation. | MCP configuration preservation tests and SRT gateway checks. |
| Commands and skills | The runtime exposes command and skill catalogs with different invocation contracts. | Expose supported commands and enabled skills through the shared command interface, validating each selection. | Command catalog and execution tests. |
| Workflow | Upstream has background workflow execution and lifecycle facilities. | Workflow is explicitly unavailable: the current ACP bridge owns a foreground process per invocation and does not own the background lifecycle needed to keep a workflow running and observable. This is an Octomate implementation gap, not proof that ZCode lacks workflows. | Command tests verify the unavailable reason. |

## Native observation

The [official extension contract](https://github.com/zai-org/ZCode/blob/a4b4445141eb7d3b3e99eada9292775383bfc44e/docs/plugins/extension-host.md)
provides read-only session discovery, status, projected rows and paginated history.
The extension requests only session reading. Installation does not grant that
permission: authorize it through ZCode's normal plugin interface. Revocation stops
access at the upstream boundary. Extension code shares a process with other ZCode
extensions; the upstream authorization screen explains that trust boundary.

The desktop observer discovers archived and active sessions with list pagination.
It gives running sessions priority within the official eight-session subscription
limit. Other sessions are polled every 15 seconds and report delayed sync. Reset
and stale notifications trigger a full history read. A changed epoch or revision
between pages prevents an inconsistent history from settling a turn.

The independent entry wraps a newly launched native app-server. Its original
client still answers runtime preferences, approvals and other requests. Observation
uses separate request and connection identities, and its replies stay out of the
client's protocol. It cannot attach to an arbitrary already-running stdio process.
The qualified `session/list` interface has no cursor; discovery increases its limit
until the result fits. Message history uses the official v4 paging interface.
Subscription notifications trigger history reads, including fragmented frames;
this favors one consistent reader over duplicating the upstream frame assembler.

Both sources append versioned display observations to a client journal. The core
resolves the authenticated owner and project, then receives bytes through the
existing transcript stream and file storage. It never opens the client's path.
The journal is scoped by server, owner and configured agent. Keep it to resume
uploads after a network interruption. Starting an observer requires an initial
connection to authenticate and resolve that scope.

The [upstream normalizer](https://github.com/zai-org/ZCode/blob/a4b4445141eb7d3b3e99eada9292775383bfc44e/apps/zcode-cli/packages/bootstrap/src/zcode-protocol-v4/event-normalizer.ts)
uses the persisted trigger message as the product turn identity when available.
The ACP bridge reports that same identity. A raw runtime turn identifier is only
the legacy fallback. The core namespaces stored run keys by agent and session,
rejects conflicting ownership, and excludes turns already owned by driven work.

A row can grow without changing its revision. Octomate therefore compares content
and state, rather than discarding equal-revision records. An epoch change rebuilds
the mirror without minting another run for an already known turn. Historical
backfill is marked as replay. Terminal settlement requires both a complete history
read and successful durable upload. Losing a connection does not mean success,
failure or cancellation.

## What the history means

These records are the official **display projection**. They retain the source and
upstream row fields, but are not a complete model-context transcript. Attachments,
hidden context and runtime-only facts cannot be reconstructed from displayed rows.
Do not use this archive as evidence that a session can be losslessly imported or
forked into another harness.

Native threads are read-only in Octomate. Writing, importing, forking, relocation
and child agent lifecycle mapping remain separate work. Child and artifact display
records are retained in the journal; that does not establish child-run ownership
or transfer referenced attachment bytes.

## Validation status

Focused tests cover paginated discovery and history, subscription overflow,
equal-revision text changes, epoch changes, partial snapshots, duplicate delivery,
owner rejection, durable uploads, unreadable client paths, plugin configuration
preservation and private RPC routing. They exercise the real shared persistence
and file transport, with scripted source events for boundary cases.

Local qualification on desktop **4.1.2** used an isolated local Octomate service:

| Check | Observed result |
|---|---|
| Independent wrapper | Six discoverable sessions and nine existing product turns uploaded. The client's request id and exit status were preserved. The client answered runtime preferences to allow cold recovery. |
| Fresh desktop model turn | GLM-5.4 streamed a new answer and a Bash tool call. The observation journal retained 121 updates, including the completed answer. |
| Tool result | The Bash invocation returned a shell-spawn error. Its arguments and output appeared in Octomate. Upstream marked the display row successful despite the error text; Octomate retains that upstream status rather than inferring success from prose. This does not prove successful shell execution. |
| Service restart during the turn | The unfinished turn stayed unfinished through disconnection. Reconnection restored the journal and settled only after the completed history was uploaded. |
| Restart and second-source replay | Restarting the service and running the independent wrapper again left ten turns in ten runs, all complete. No duplicate turn was created. |
| Trunkline browser | Six native threads were listed. The fresh desktop session showed two runs, historical answers, tool details and a read-only composer. Opening its timeline and tool entry worked; no relevant browser console errors were recorded. |
| Cleanup | The temporary desktop grant was revoked through ZCode, the extension disabled and its temporary registration removed. |

Scripted subprocess tests additionally cover native approval responses,
cancellation, client EOF, nonzero exit status and observation failure isolation.
They are protocol tests, not real model approval or cancellation qualification.

Queued product-turn splitting, large-history transport limits and live browser
rendering throughout an uninterrupted model turn remain unqualified. The browser
check above read the persisted result after reconnect. Fork/import fidelity and
child lifecycle behavior are not implemented by this observation path. No full
test suite is claimed here.
