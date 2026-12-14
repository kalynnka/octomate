# The reflex graph

A message arrives, an answer goes out, and between the two something decides which
agent runs, where, with what context, and what happens when the agent stops to ask.
That something is the reflex graph, a [pydantic-graph](https://ai.pydantic.dev/graph/)
in `octomate/reflex/`. The receiving agent tentacle owns its execution.

## Driven and native turns

In a **driven** turn, Octomate starts or resumes the agent. For an incoming
message, the agent tentacle receives a signal through the signal nerve.
`Awake` identifies the sender and message, `Route` selects the agent and
`React` starts the run.

A **native** turn starts in an external session. As its transcript arrives, the
[tailer](../contributing/agent-tentacle.md#native-ingest) decodes the stream.
The tentacle calls `sense` with a `NativeAwakeSignal` and the live turn's events.
The reflex checks ownership of the existing thread and enters `React` with that
stream. It observes the running agent without starting another invocation or
preparing a workspace. An idle upload or a replay of stored history leaves the
thread asleep.

Both routes use the same active reflex registry and publish run activity on the
outbound event nerve. A console can follow either kind of turn as it happens.
The registry belongs to one process, so separate replicas cannot coordinate
thread ownership through it.

## Declared, not dispatched

The wake signal determines the entry node. From there, each node's `run` return
annotation declares its possible successors. The graph builder follows those
annotations from each entry.

```mermaid
flowchart TD
  START([Signal producer]) --> Signals[Signal nerve]
  Signals --> Sensing[Agent tentacle: sensing]
  Upload([Uploaded transcript]) --> Tailer[Provider tailer]
  Tailer -->|replay| Replay[Publish history without waking]
  Tailer -->|live turn| Sensing
  Sensing -->|driven entry| Awake
  Sensing -->|native entry with attached stream| React
  Sensing -->|live batch| Live[Deliver to the owning request]
  Sensing -->|asleep| Interrupt[Request interruption]
  Awake -->|user message, including ACP| Route
  Awake -->|explicit command| Command
  Awake -->|resolved batch| ResumeDeferred
  Awake -->|native scheme| Scheme
  Awake -->|thread summon API| Summon
  Awake -->|independent summon| React
  Awake -->|thread teleport API| Teleport
  Route --> React
  React -->|another agent selected| Handoff[Publish continuation to signal nerve]
  Handoff --> Signals
  React -->|summon| Summon
  React -->|scheme| Scheme
  React -->|teleport| Teleport
  React -->|waiting on a batch| Deferred([End: suspended])
  React -->|done| Done([End: result])
  Command -->|direct outcome or completed run| Done
  Command -->|summon| Summon
  Command -->|scheme| Scheme
  Command -->|teleport| Teleport
  Command -->|waiting on a batch| Deferred
  Summon --> React
  Scheme --> React
  Teleport -->|current thread bound or continuation requested| React
  Teleport -->|new thread, no continuation requested| Done
  ResumeDeferred -->|batch still incomplete| Deferred
  ResumeDeferred -->|already resumed| Done
  ResumeDeferred -->|answers as tool results| React
```

## The nodes

**Awake** resolves the signal once and writes the source context into state. Six
signals enter here: a user message from a channel or addressed to a selected agent, a resolved action batch coming
back from a card, a spell a native session cast over MCP, and an authenticated
thread operation the console asked for, validated by the gateway, an explicit command
on a resolved conversation, and independent work summoned into a newly opened thread. A thread
operation, and a native session's teleport of its own thread, enter at the thread
they act on and go to `Summon` or `Teleport` directly. `Awake` establishes the source context before handing work to the selected node. A UI teleport opens a fresh turn with an address notice; it
does not fabricate a deferred tool result. A message
enters the thread its address names, or a fresh sub-thread when the address is a
chat room. Independent work gets its own ledger, opener and optional project
workspace in `Awake`, then enters `React` with the selected agent and pending
handoff. Its source conversation keeps running.
See [Threads and chat rooms](../usage/threads.md).

**Route** decides who runs, in order: the agent and optional model explicitly selected by the caller;
the agent a handoff already pinned
on the chat; the channel's default agent when the message is already in a flat
thread; otherwise the channel's default agent, in the same conversation, with no
handoff recorded, because a group's main surface is never pinned. There is no
separate triage pass: the entry agent self-routes with the gateway if it wants to.

**React** consumes one turn's event stream. On the native route it attaches to
the existing conversation. The tailer commits the run and binds its messages
before the reflex publishes a successful completion. Losing the upload ends
observation without committing a partial turn or stopping the external agent.

If the gateway identifies the observed turn as the source of a scheme or
teleport, the reflex can handle that request while the upload continues.
The external agent can receive its tool response before the turn ends.

On the driven route, `React` hands work for another agent to its tentacle through
a continuation signal. The owning tentacle checks the channel's routes, records
any pending handoff and resolves the conversation. It prepares the user's
capabilities, registers the gateway session and runs the agent. The channel
chooses whether to show live events or just the reply.

After a driven run, the gateway decision can lead to `Summon`, `Scheme` or
`Teleport`. Other deferred requests suspend the graph. A plain result ends it.

ACP prompts follow this same `Awake` → `Route` → `React` path with the caller's
selected agent and model recorded on the thread. `Route` validates that selection.
The inbound ACP channel tracks connected sessions; the reflex owns active turns
and publishes their activity to the nerve. Permissions and
questions return through ordinary deferred responses. The selected backend uses
the thread's managed workspace. An idle connection holds no awake task.

**Command** executes the selected runtime command directly, bypassing `Route` and
chat prompt construction. The node enters the manager's `validate` scope, prepares
the user directly, then calls `execute`. The validation scope holds the turn guard
through setup and execution. Refused and replayed deliveries skip user preparation;
execution records the receipt before invoking the agent. A setup failure releases
the guard without recording a command. Direct output is presented as command
feedback and ends
with a `CommandResult` or `CommandError`, without a model run. A command that
starts agent work keeps that same invocation open while Reflex consumes its
events; it never calls `agent.run` a second time. Direct commands leave the summon
decision unset. An agent stream or deferral creates its continuation decision
when needed, preserving the selected agent and model for resume or teleport.

`React` and `Command` use [`ReflexDeps`](../api/reflex/graph.md#octomate.reflex.state.ReflexDeps)
to publish runs, handle deferred approvals and decide what happens after a run.
State records the selected agent, model and conversation. Each invocation gets
its own gateway and approval context. Both streaming and non-streaming channels
receive replies. An agent run started by a command can hand off, scheme or
teleport, and deferred batches resume through the
existing `ResumeDeferred` path. Accepted command attempts save their workspace on
exit; rejected and replayed deliveries do not prepare user tools or save it.
The inner React graph and its stream contract remain dedicated to agent runs.

Commands submitted through the HTTP API enter this graph for both Trunkline and
IM destinations. Reflex publishes direct feedback, agent output and approval
requests on the nerve, where the destination channel draws them and a console
watching the thread sees them; the HTTP caller receives completion after the graph
finishes.

Explicit command receipts stay in the visible ledger but are omitted from pending
chat input and automatic room recaps. Their arguments are not another chat turn.

**Summon** hands the current conversation to the agent the decision names, where
it is, then re-enters `React` with the brief as the receiving agent's prompt.
`React` records the pending handoff for both in-place transfers and independent
work. Carrying existing history elsewhere is `Teleport`'s.

**Scheme** opens the asking user's direct messages with the hint, finds who already
owns that DM or falls back to that channel's default agent, and re-enters `React`
as an ordinary hand-off with the brief.

**Teleport** carries the same agent somewhere else: asks the channel to create a
thread at the prepared address, forks the conversation's messages into the landed thread, binds the
project and forks its workspace if one was named, or carries the source thread's
project and the tree it stands at when none was, relocates the agent's session,
and re-enters `React` when there is more to do there: the console's prompt,
recorded as the user's message, or, when the agent asked to carry on, the teleport
call answered by a sentence saying where it now is. Otherwise the move ends there,
with the handoff recorded and the workspace saved. A failed open refuses the move; it does not resume at the source.
Binding a project workspace to the current thread always re-enters `React`, so
the task continues as soon as the workspace is ready.
For native history, `Awake` asks the receiving agent to validate the source before
entering `Teleport`, so an unusable transcript cannot create or announce a destination.

**ResumeDeferred** takes a resolved batch, rebuilds the target from what the batch
persisted, finds the thread through the conversation rather than the address (a
chat-room kick ran in a sub-thread), restores the user's profile so the resumed run
keeps the same capabilities and prompt prefix, and re-enters `React` with the
batch's answers as tool results and no new prompt.

## Publishing, not presenting

The graph draws nothing. The owning tentacle opens an outbound event stream for
the original surface, and everything the graph does goes out on it as it happens:

- The reflex wakes before anything else and falls asleep last, whatever happened:
  `reflex_awake` and `reflex_asleep` bracket the whole kick. A thread or chat
  room holds one reflex at a time: a kick asked on one whose reflex is still
  awake does not start another graph. Commands receive a busy result; ordinary
  message input stays in its ledger.
- Each agent run is bracketed by `run_started`, which names the thread the run
  reports into, and `run_ended`. One kick can hold several runs: a summon runs the
  new agent after the first, and a teleport can resume where it landed.
- A move leaves its line in the chat it left, a send lands where it was sent, and
  a turn that fails reports its error where it came from.

The graph records before it publishes: a run's reply, a move's line and a send
delivered somewhere else are rows in the ledger before their events go out, and
each event names its row, so the channel that draws it can mark it with the
platform id it got. A rendering that fails cannot fail the turn.

Each event is heard on the thread it happens at, by that channel and by any
console watching the thread, and on the thread the kick was asked on, so a console
follows the kick wherever a move takes it. Something sent to a person's private
surface, a send into their direct messages or an authorization link, is heard
only where it lands. See [Feelers](feelers.md#the-siphon) for how a channel
draws what reaches it.

## Suspending and resuming

A run ends suspended when its output is a set of deferred tool requests the run
could not resolve itself. The suspender classifies them by the metadata each
deferral declares, never by tool name: a `teleport` kind goes back to the graph, and
everything else becomes a persisted **batch** with every address, mode and decision
the graph needs to come back. A teleport has already passed the agent's own
permission check by then, so nothing asks about it again. The batch goes out on
the run's stream as one event, and the channel presents its cards wherever it
draws the run.

The batch is a row. When the cards are answered, possibly after a restart, the
channel publishes the batch response to the owning agent through the signal nerve.
For a resume-mode batch, `ResumeDeferred` rebuilds the state from the row, and
`React` resumes the agent's conversation. Inkling resumes through the
graph with the answers as tool results; a harness that takes no tool result back
is given the answers as its next prompt. An agent that parks a live process
instead, as the harness bridges do, pauses on the suspender rather than ending.
Each batch records which it is: `resume` re-enters the graph; `live` delivers the
answer to the waiting agent. A live batch whose agent is no longer waiting is an
error, never a reason to start another run. The agent is waiting before the
batch's cards are shown, so an immediate response reaches it. Once a batch is
answered, the answer goes out as well, from the live run that takes it or from
`ResumeDeferred`, so a console still showing the cards marks them answered.

## Interrupting a run

An asleep signal asks the owning agent to stop an active thread or invocation.
Sensing delivers the request to its interruption control while the reflex is
running; interruption is not a graph node. The control is shared with the
invocation and retains a stop requested before the harness is ready.

For a native turn, the interruption applies only to observation. The external
session keeps control of its own process.

For a driven turn, the harness uses its interruption operation or a cooperative
cancellation token, then settles its stream and persistence before the reflex finishes as
cancelled. A later message can continue the saved conversation. This differs from
a suspended approval batch, which resumes with the human's answers. Checks at
preparation and transition boundaries prevent a requested stop from starting more
work. Tentacle shutdown has separate cancellation and cleanup behavior.

## The inner graph

Inkling has a second, smaller graph per turn: start or resume, run the agent,
resolve deferrals. A deferral is first offered to the conversation's posture, which
under `dontAsk` or `bypassPermissions` answers it in process, and only what is left
reaches the suspender. That is why an Inkling run can keep going through an
approval that the posture already granted, and why a whole batch goes to the human
when any part of it needs one.

Each reflex runs in a task owned by its agent tentacle, with Logfire spans per
node, and publishes on the outbound stream that tentacle opened. The state
object carries the resolved source, the target, the pending handoff, the user
profile and the prompt; nodes read it and carry only transition discriminators of
their own.
