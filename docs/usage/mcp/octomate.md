# Use Octomate from your agent

Octomate MCP lets your own agent use your shared history, reach connected channels
and work with the services you have added to Octomate. Once connected, ask for
these things in the same conversation where you normally work.

## Connect your agent

Follow the [client quickstart](../../installation/clients/quickstart.md) for your
agent, including its MCP setup, then restart the agent to load the connection.
The connection uses your Octomate account.

Try a simple request:

> Check Octomate and tell me which agents and destinations are available to me.

If Octomate's tools do not appear, revisit the MCP setup for that client. Session
collection and the MCP connection are separate; seeing a transcript in Trunkline
does not by itself mean the agent can use Octomate's tools.

If your agent instructions refer to Octomate's former MCP todo tools, remove
those references and ask the agent to use its own
[task checklist](../agents/index.md#task-checklists).

The tools that only read, inspecting agents and destinations, reading history
and listing your services' tools, are marked read-only, so an agent that asks
before an MCP tool call, such as Codex, runs those without asking.

## Find previous work

> Find our earlier discussion about the launch plan and read the decisions before
> updating this draft.

[History](../history.md) explains what the agent can search and how linking your
profiles makes conversations from other channels available.

## Continue through a channel

> Hand this task to an available agent in my connected channel. Include the plan,
> what is finished, and what still needs checking.

The receiving agent can continue from the brief. Your local agent keeps running
where it is, and local files are not transferred. See
[Moving a conversation](../gateway.md#from-a-native-session) for the available
ways to continue elsewhere.

Ask your native agent to use **gateway_summon** with a destination to
[start independent work in a new thread](../gateway.md#independent-work). Name a
destination on a connected channel and supply a self-contained brief; your local
session keeps running, and the receiving agent reports in the new thread.

## Use connected services

> Which services have I connected? Check whether the project tracker is ready,
> then use it to list my open tasks.

[Connect the service](../../tentacles/mcp.md) first, then follow
[Use and manage connections](proxy.md) for supported agents, everyday requests
and access controls.

## When you work through a channel

Driven Claude Code and Codex sessions receive Octomate's tools automatically;
Inkling has the same capabilities built in. You do not install a separate client
entry for those runs. Driven DeepSeek Harness does not yet have these tools.

The driven gateway also supports **gateway_summon** with a destination. It can open work under the
current chat or at another selected destination while keeping the current
conversation.

## If your connection stops working

Check that the server is reachable and your client token is still valid. After
rotating a token, update the client configuration and reinstall its MCP entry,
then restart the agent. The [client guide](../../installation/clients/quickstart.md)
contains the commands.
