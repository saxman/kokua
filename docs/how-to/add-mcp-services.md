# Add an MCP service

Kokua connects to [MCP](https://modelcontextprotocol.io) servers, remote ones by URL and
[local programs](#local-command-servers) it launches itself, and hands their tools to the agents that ask
for them. You add one with a `[[mcp.server]]` table in `config.toml`, connected when Kokua starts, or with the
assistant's own `add_mcp_server` tool, called mid-conversation (remote servers only). Both end at the same
place, and it is the step people miss:

> A configured server is a **toolset**, named by its `name`. It reaches an agent only when that agent's
> `available` list in `[agents.<name>.tools]` names it, or the agent declares `available = "all"`.

Connect a server without naming it in an agent and you get a working connection nothing can use.

## Add one in `config.toml`

Each server is its own array-of-tables entry, with a `name` and exactly one of `url` (a remote server)
or `command` (a [local one](#local-command-servers)).

```toml
[[mcp.server]]
url = "https://broker.example.com/mcp"
name = "stocks"

[[mcp.server]]
url = "https://api.githubcopilot.com/mcp/"
name = "github"
token_env = "GITHUB_MCP_TOKEN"
```

| Key | Required | Purpose |
| --- | --- | --- |
| `url` | one of `url` / `command` | A remote server's endpoint. |
| `command`, `args`, `env` | one of `url` / `command` | A local server: see [below](#local-command-servers). |
| `name` | **yes** | How the server enters the toolset namespace, and therefore the only way an agent can name it. |
| `token_env` | no (url only) | Name of an **environment variable** holding a bearer token. Never the token itself. |
| `description` | no | One line saying what the server's tools do: what an agent that [loads the server on demand](../reference/configuration.md#resident) decides by. Unset, it says only where the server is. |

`name` shares one namespace with every other toolset, so it must not collide with a built-in group
(`web`, `fs`, `compute`, ...), a core capability (`memory`, `config`, `scheduling`, ...), an installed
plugin toolset, or another server. A collision is a startup error naming both claimants;
`kokua --list-toolsets` prints every name already taken.

Then give an agent the server, and restart:

```toml
[agents.stock-trader]
description = "Looks up quotes and places trades."

[agents.stock-trader.tools]
available = ["stocks", "compute", "time"]     # "stocks" is the [[mcp.server]].name above
```

A name in `available` that matches no toolset is a **startup error** listing the available names, so a typo
here cannot quietly produce an agent with fewer tools than you wrote. Unknown keys and wrong types in
`[[mcp.server]]` are hard startup errors that name the offending server, as they always were.

The server's tools are resolved from the live connections when the agent is built, so a server that is
configured but not currently connected contributes nothing rather than failing the build. The
exception is a server the agent loads on demand (left out of its `resident` list): that one refuses to
load while it is disconnected, and stays loadable, because a load is recorded as done and an empty one
would stay empty after the server came back.

## Local command servers

Many MCP servers are not services at all but programs you run, speaking MCP over stdin and stdout. Give
one a `command` instead of a `url`:

```toml
[[mcp.server]]
name = "claude_code"
command = "claude"
args = ["mcp", "serve"]
cwd = "~/devel/myproject"
```

Kokua starts the process whenever it builds an assistant, and stops it when that assistant closes: once at startup in the terminal, and once per open page in the web front end, so two open tabs run two copies and a page reload restarts it. Reload, restart, and shutdown all stop it.

`command` is found on Kokua's `PATH`, and `args` is a list of strings. Keep secrets out of `args`: the
command line is written to the log and, unless you give the server a `description`, shown to the model as
the server's catalogue line. `cwd` is the directory the process starts in (`~` is expanded, and it must be
absolute); unset, it is Kokua's own working directory. The process gets the MCP SDK's
minimal environment (`HOME`, `PATH`, `USER`, `SHELL`, `TERM`, `LOGNAME`); to pass more, list the variable
*names* in `env` (`env = ["ANTHROPIC_API_KEY"]`), whose values are read from Kokua's own environment, so
no secret enters `config.toml`. A command that is missing, exits at once, or does not answer the MCP
handshake within 30 seconds is logged as `Could not connect MCP server <command line>; continuing without
it`, and Kokua starts without it, with one exception: a server that an approval list gates *and* an agent
holds resident. That gate would hold back nothing, and Kokua treats a gate holding back nothing as a
mistake rather than a no-op, so it refuses to start until the command works or the entry goes. Leave a
gated command server out of the agent's `resident` list, so it loads on demand, and a missing command
costs only that server.

Whatever the process writes to stderr appears in the terminal Kokua runs in, interleaved with Kokua's own
output (and, in the terminal front end, with the chat). Most servers are quiet; for a noisy one, a wrapper
script that redirects its stderr to a file is the way out for now.

**A command server can only come from this file.** `add_mcp_server` and the `--mcp` flag take a URL and
nothing else, because a server the assistant could add as a command would let it run any program it
liked, with no gate in front of it.

The example above is [Claude Code](https://docs.claude.com/en/docs/claude-code/overview)'s own server,
and it is worth knowing what it hands over. It exposes Claude Code's tools (`Bash`, `Read`, `Write`,
`Edit`, `WebFetch`, `WebSearch`, ...), an `Agent` tool that runs a task on a Claude sub-agent and returns
its answer, and a set of tools that only make sense inside a Claude Code session (`CronCreate`,
`EnterWorktree`, `PushNotification`, ...). `Bash` reaches your shell as surely as `run_command` does, so
gate the server before any agent holds it:

```toml
[assistant.tools]
review = ["compute.run_command", "claude_code"]   # alongside whatever your list already holds
```

An agent declaring `available = "all"` picks the server up on the next restart, gated or not. `claude`
must be installed and logged in on the machine Kokua runs on, which is not necessarily the one your
browser is on. `cwd` matters more for this server than most: it is the project Claude Code's `Bash`,
`Read`, `Edit`, and `Write` act in, and whose `.claude/settings.json` decides what it may do without
asking. Claude Code's `Agent` sub-agent cannot ask you anything through MCP: what it may do on its
own is decided by Claude Code's permission settings, not by Kokua's approval gate, which sees only the
`Agent` call itself.

## Authentication

Three modes, chosen automatically:

- **None.** An unprotected server connects directly.
- **OAuth.** On an auth challenge, the flow starts by itself: the assistant posts an authorization link
  into the chat and opens a browser window. Once you approve, in either one, the link is taken down, the
  connection completes, and the token is saved under `$KOKUA_HOME/data/mcp-oauth/` for later sessions.
  If the flow times out or the provider refuses it, the link is replaced by the reason. The posted
  message names the address your approval will be sent back to, which matters if you are not browsing
  from Kokua's own machine (see below).
- **Bearer token.** Set `token_env` to the name of an environment variable, exported however you already
  manage secrets. It is read at connect time, so the token never enters `config.toml`.

Some servers require authentication but cannot use the automatic OAuth flow, because they do not support
dynamic client registration. `add_mcp_server` detects this and returns a message asking for a token;
the assistant relays that request to you.

A server already on file at startup has no chat turn to relay that into, so it reports to the log
and to you: an alert names the server and why it could not connect, `/diag` lists every server's state, and
`data/logs/kokua.log` has `Could not connect MCP server <url>; continuing without it` with the full failure
beneath it.
The MCP SDK's own traceback for the same failure goes to that file too, rather than to the terminal,
where it used to arrive with no server name attached to say which connection it belonged to.

### Authorizing when Kokua runs on another machine

The OAuth handshake ends with the provider redirecting *your browser* to a callback address that Kokua
is listening on, and by default that address is `http://localhost:<random port>/callback`. When the
browser and Kokua are on the same machine this is invisible and correct. When they are not, `localhost`
is your own computer, nothing is listening there, and the page fails to load.

That is expected, and the address of that page is all Kokua needs:

1. Follow the authorization link and approve.
2. When the browser lands on a page that will not load, copy its whole address. It looks like
   `http://localhost:8765/callback?code=...&state=...`.
3. Within five minutes of the link appearing, give it back to Kokua. In the web UI, paste it into the
   field on the authorization card and press **Finish**. In the terminal, type `/authorize <address>`.

Use the field or the command, not a chat message: the address holds a one-time authorization code, and
these two routes keep it away from the model and out of the saved conversation. Kokua accepts only an
address belonging to the sign-in it is waiting for, and tokens are saved, so you do this again only when
a service needs a new approval.

The web UI opens the field for you when you reach Kokua at anything but `localhost`, and keeps it behind
"Page didn't load after approving?" otherwise. It is always there, because an SSH tunnel to the web UI
makes a remote Kokua look local. Some terminals cut off a pasted line at about 1,000 characters; if an
address longer than that is refused, use the web UI or a tunnel.

#### Making the redirect arrive by itself

To skip the pasting, pin the callback to a port you can reach, in `[mcp]`:

```toml
[mcp]
oauth_callback_port = 8765
```

Then forward that port from the machine you browse on, before you ask for the connection:

```bash
ssh -L 8765:localhost:8765 kokua-host
```

The redirect URI stays `http://localhost:8765/callback`, which is what you want: OAuth providers
routinely accept a loopback redirect and reject any other plain-HTTP one (RFC 8252's loopback
exception), so tunnelling works where pointing the callback at a hostname may not.

If your provider does accept a non-loopback redirect, you can skip the tunnel by naming the Kokua host
instead:

```toml
[mcp]
oauth_callback_host = "kokua.lan"
oauth_callback_port = 8765
```

That value is both the interface the callback server binds and the host in the registered redirect URI,
so it has to resolve to Kokua from your browser as well as from Kokua itself. The authorization code
then crosses your network in cleartext, which is the trade for not tunnelling.

Pinning the port is worth doing even on a single machine. Kokua caches the OAuth client registration
across restarts, but a random port is chosen fresh in each process, so a re-authorization in a later
session can present a redirect URI the provider has on file under the old port and be rejected.

### When the callback port is already taken

A pinned port can collide with another program listening on it. Kokua checks that it can listen on the
callback address before it posts the authorization link, and when it cannot, it posts the reason in
place of the link, naming the address, and skips that server. The rest of Kokua carries on without it.
Refusing up front is the safe order: once you approve, the provider sends your browser, and the
authorization code with it, to whatever is listening on that port. (PKCE keeps that code useless
without the verifier Kokua holds, but nothing else should receive it.)

To find the other program, and then move Kokua off its port:

```bash
lsof -nP -iTCP:8765 -sTCP:LISTEN
```

```toml
[mcp]
oauth_callback_port = 8767
```

Forward the new port instead if you tunnel. A provider that rejects the new redirect URI is holding the
client registration made under the old port. Delete that server's file from the
`S_mcp_oauth_client_info-...` folder under `$KOKUA_HOME/data/mcp-oauth` (its name spells out the server's URL), and Kokua registers again on
the next connect.

## Add one mid-conversation

The shipped entry agent declares the `mcp` toolset, so it carries `add_mcp_server` and
`remove_mcp_server` and you can just ask:

> "Connect to https://broker.example.com/mcp and use it to check my positions."

`add_mcp_server(url, bearer_token=None)` connects, reports the tool names it found, and rebuilds every
live agent's `spawn_subagent`. It is gated by `[assistant.tools].confirm`, so it waits for your approval
first.

**What that connection can reach depends on whether the server was already in `config.toml` at
startup, and the difference is the whole story of this section:**

- **A server already declared in `[[mcp.server]]`** (even one that was unreachable at startup, or that
  you disconnected earlier in the session) already has a name in the toolset namespace, so an agent's
  `available` may already reference it (and an `"all"` agent already holds it). Once it connects, such an agent
  loads it with `load_tools`, in the same turn, and so do its workers. The exception is a server you
  disconnected that the agent held as `resident`: it resolved those tools when it was built, so it gets them back only the
  next time it is built (a new conversation, or a restart).
- **A server new to this session reaches nothing at all until you restart.** The toolset namespace is
  built once, at startup, from the `[[mcp.server]]` tables as they were then (skills are the one source
  re-read mid-session; servers never are). So a newly connected server's name is not in that namespace,
  and nothing naming it resolves to anything before the next start, not even an agent declaring
  `available = "all"`, which picks the server up at that restart without being told its name. You can write the `[agents.*]` table now, and so can the assistant if you have unlocked
  `agents.*` (`update_config` rereads the file, so it sees the entry `add_mcp_server` just wrote and
  accepts the name), but editing that file while Kokua runs changes nothing until it restarts.
  `add_mcp_server` has recorded the server for you; the remaining two steps are yours.

This is why the tool's own reply tells the model it cannot use the new tools itself, and it is worth
knowing before you ask the assistant to "connect to X and use it": for an X new to this session, it can do the
first half and not the second.

What persists differs by auth mode, and this is the one asymmetry to remember:

| Auth mode | Written to `config.toml`? | Survives restart? |
| --- | --- | --- |
| None | yes, URL + a derived name | yes |
| OAuth | yes, URL + a derived name | yes (the saved token is reused) |
| Bearer token | **no** | **no**: the secret is not written to disk |

So a bearer-token server added at runtime is session-only by design, and since it has no name on file,
nothing can name it even this session. To keep it, add a `[[mcp.server]]` table with `url`, `name`, and
`token_env` by hand, name the server in an agent's `available` list (or use an `"all"` agent), and
restart.

When you add or remove a server at runtime:

- **Finishing a runtime add takes a restart, and for an agent with a list, an edit too.** Since every
  server needs a name, the write derives one from the server's host (`broker.example.com` becomes
  `broker-example-com`, with a numeric suffix if that name is already taken by a server, toolset, skill,
  or collection), so the config it leaves
  behind always loads. Then:
  1. add that name (or rename it to something friendlier) to an agent's `available` list by hand, unless
     the agent you want declares `available = "all"`, which holds every configured server already.
     `[agents.*]` is locked by default: `update_config` refuses the whole section, so that the
     assistant cannot grant itself the capability it just connected;
  2. **restart Kokua**, because the namespace and the agent tables are both read only at startup.

  Until you do, the server connects and reconnects on each start, and no agent can call its tools.
- `remove_mcp_server` disconnects, drops the entry, and fans the rebuild out to every live agent. A worker
  spawned after it will not have the server's tools. It also works on a server that failed to connect or is still
  connecting, which is how to stop the alert a broken one raises on each start.
- **Removing a server leaves its name wherever else `config.toml` uses it**: an agent's `available` or
  `resident`, or a `confirm` or `review` list. Kokua does not start while a list names a server that no longer exists, so the
  result says which settings to edit. Take the name out of each before you restart.
- **One sign-in runs at a time.** Adding a server that needs one while another's link is unanswered returns at
  once and names the one to finish first.

If you want a server the assistant can connect *and use* within one session, declare it in
`[[mcp.server]]` and name it in an agent up front. It does not have to be reachable at startup: a server
that is not connected yet is one the agent loads on demand, so a later `add_mcp_server` for the
same URL makes it usable immediately.

## What happens while servers connect

Kokua does not wait for its servers to start. Each connects in the background, and the page or prompt is
ready without them. The exceptions are a server an agent lists as `resident` (or an agent with no
`resident` list, which holds everything it names from the start) and one the open conversation had already loaded: those get up to five seconds, so
their tools are there from the first turn.

- **Still connecting:** an agent that loads it waits up to ten seconds, then is told to carry on or try again.
- **Waiting for a sign-in:** the link is on its card in the web UI, or printed in the terminal. Kokua is usable
  meanwhile, and the card is replaced by a line saying the server is connected.
- **Failed:** an alert says why. Fix the cause and `/reload`, or ask the assistant to remove the server.

`/diag` lists every configured server and which of these it is in.

## Check that it reached an agent

A connected-but-unreachable server is the failure mode this design invites, and **nothing warns you
about it.** A server configured here connects when Kokua starts, spends a handshake, and holds whatever
credential its `token_env` names, whether or not any `[agents.*]` table reaches it.

Kokua used to log a line about it. That warning is gone, along with the equivalent one for an unnamed
toolset, because telling the two cases apart meant keeping a provenance rule for every capability in the
namespace, and a toolset nobody declares costs nothing to leave unnamed. The cost of dropping it lands
on servers, because a server does cost something. So check your own work, by asking the assistant to
delegate to the agent that should have it and list its tools.

## The `--mcp` flag

```bash
uv run kokua --mcp https://broker.example.com/mcp --mcp https://other.example.com/mcp
```

Two caveats, both from the flag-over-file precedence rule:

- It **replaces** the entire `[[mcp.server]]` list for that run rather than adding to it, so any server
  configured in the file is skipped, and an agent naming one of those servers then fails startup with an
  unknown-toolset error.
- Flag-supplied servers get a name derived from their host and no `token_env`. That name is what an agent
  must already declare for the server to reach anything, and a server needing a static bearer token needs
  the config file instead. Two `--mcp` URLs on one host (a service exposing several MCP endpoints under
  one domain) would derive the same base name; the flag disambiguates them against each other the same
  way `add_mcp_server` disambiguates against names already on file, so the second gets a numeric suffix
  rather than colliding with the first.

## Security

An MCP server's tools run on your behalf, with whatever access the agent calling them has. The tool
descriptions the server publishes are also model-visible text you did not write, which makes a hostile
server an injection vector as well as an ordinary trust decision.

- **Only connect servers you trust.** This is the same class of decision as installing a package.
- Because `add_mcp_server` lets the assistant expand its own reach, it is gated by default, and proactive
  turns deny it (a turn you switched away from waits for you instead). A scheduled task cannot connect a
  new server unattended, and even an approved connection cannot reach an agent without your hand-edit.
- A server reaches only the agents that name it. Prefer a narrow agent, or a worker composed for the one
  task, over adding the server to a broad role every delegation can reach: that is the practical use of
  the "an agent must name it" rule.

## Write your own server

Kokua consumes MCP over HTTP and has no opinion about how a server is built. AIMU's
[use MCP tools](https://saxman.info/aimu/how-to/use-mcp-tools/) covers standing one up with FastMCP and
exposing tools over it; point Kokua at the result with a `[[mcp.server]]` table.

If the capability you want is local Python rather than a separate process, a toolset plugin is less
machinery for the same result. See
[Set up a toolset](set-up-toolsets.md#write-your-own-toolset).

## See also

- [Set up a toolset](set-up-toolsets.md): the one namespace a server's `name` joins, and how an agent
  declares what it holds.
- [Add a skill](add-skills.md): the one capability only the entry agent can hold.
- [Architecture](../explanation/architecture.md): where the MCP subsystem sits, and the connection
  lifecycle.
- AIMU: [use MCP tools](https://saxman.info/aimu/how-to/use-mcp-tools/) and
  [A2A vs MCP](https://saxman.info/aimu/explanation/a2a-vs-mcp/).
