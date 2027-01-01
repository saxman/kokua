# Security Policy

## Reporting a vulnerability

Report privately through GitHub: open this repository's **Security** tab and choose **Report a
vulnerability**. That opens a private advisory visible only to you and the maintainer.

Please do not open a public issue, pull request, or discussion for a suspected vulnerability, and
please do not post a working exploit anywhere public.

Kokua is maintained by one person, as a project for learning how agentic systems work. Reports are read
and answered on a best-effort basis. No response time is promised, and none should be inferred from
this document.

## Supported versions

Only the `main` branch. There is no published release yet, so there are no maintained older versions
and no backports.

## What Kokua is, before deciding what counts as a bug

Kokua runs a language model on your own machine with broad capability. It can author and run Python and
shell scripts as ordinary subprocesses with your user's privileges and no sandbox, connect to remote
MCP servers, and call whatever tools those servers expose. That is by design, and
[README.md](README.md#security) says so.

So the interesting question is never "can the assistant do something dangerous". It can. The
question is whether it can do so *around* one of the barriers below, which exist so that the dangerous
things stay your decision.

## In scope

A report is in scope if it shows one of these barriers failing.

**The tool-approval gate.** The `confirm` and `review` lists of `[assistant.tools]` (or of an agent's
own `[agents.<name>.tools]`) name the tools that need your approval before each call. A gated tool that
runs without approval is a vulnerability. Nothing gated runs unattended: a scheduled or proactive turn
has nobody who will ever come to approve its calls, so it denies every gated call outright, before any
reviewer is consulted and with no review budget opened for it (invariants 4 and 8 in
[`core/turns.py`](src/kokua/core/turns.py)), and a gated call that runs in one is in scope. A turn you
started and then switched away from is different, because you are coming back to it: its gated calls
wait, and are asked only in their own conversation once you open it, so a reply that answers a call in a
conversation you are not looking at is in scope. With `[security.auto_approval]` enabled, a reviewer may
approve a call in a `review` list while you are in another conversation; every such approval raises an
alert card naming the call and the reviewer's reason, and is recorded on the conversation beside the
call, so an off-screen auto-approval with no card or no record is in scope too. Gating is by tool name
and binds a sub-agent's call as much as the entry agent's, so a worker slipping a gated call past you is
in scope.

**The config write policy.** `[security] locked_config_keys` decides which keys the assistant's own
`update_config` may write, and the key holding that list is locked unconditionally so the assistant
cannot unlock itself in a single call. In scope: a write that lands on a locked key, any route into
`config.toml` that skips `config/store.py`'s `locked_by`, and any way for the assistant to widen its own
capability without a hand-edit you made. See [Who may change which
key](docs/reference/configuration.md#who-may-change-which-key).

**Agent capability boundaries.** An agent holds exactly the toolsets its `[agents.<name>].tools` names,
plus the delegate a non-empty `delegates_to` earns it. An agent or worker obtaining a tool its table
never declared is in scope.

**Path traversal in the web front end.** `/download/{name}` and `/images/{name}` serve files from
`$KOKUA_HOME/data/downloads` and `$KOKUA_HOME/data/images`. Anything that makes either route serve a
file from outside its folder is in scope.

**The web origin check.** The chat WebSocket accepts a browser connection only from Kokua's own page or an
origin in `[web].allowed_origins`. A page on another website that gets a working connection is in scope, except
through DNS rebinding, which the check does not cover.

**The email recipient lock.** `[email].to` is the only address Kokua can send to, and that lock is what
makes ungated sending safe. Anything that mails a different address is in scope.

**Secret disclosure.** `KOKUA_EMAIL_PASSWORD`, an MCP server's bearer token named by its `token_env`,
and `$GITHUB_BACKUP_TOKEN` are read from the environment and are never meant to reach `config.toml`, a
saved conversation, a log file, or a tool result, with one named exception: a variable you have
listed in `[compute] command_env_passthrough` is meant to reach a `run_command` result, because
listing it there is how you asked for that. A path that writes one of them into any of those, for a
variable you did not list there, is in scope.

## Out of scope

These are not vulnerabilities. They are the program working as documented.

- **A model you configured running code you approved.** Unsandboxed execution with your privileges is
  the feature. If you approved the call, the outcome is yours.
- **Prompt injection that leads to an action you then approved.** Injection is a known and stated risk,
  and [README.md](README.md#security) describes it crossing conversations. Hardening against it is
  welcome as an ordinary issue. It becomes a security report only when it *defeats* a barrier above,
  rather than persuading you to open one.
- **Document text steered out through a tool that reaches the network.** A document collection puts
  your notes in front of the model, and a passage (or a fetched page) can carry instructions to send them
  somewhere: a URL passed to `get_web_content`, an email, an MCP tool, a worker holding `web`. Those
  calls are ungated by default, so this is injection persuading an ungated tool, not defeating a
  barrier. [Retrieval](docs/explanation/retrieval.md#privacy) says how to narrow it: grant collections
  only where they are needed, and gate the network routes on an agent that holds a private one.
- **Anything requiring an attacker who can already edit `config.toml` or run code as your user.** That
  file is the trust root: it decides which agents exist and what each one may call. Someone who can
  write it has already won, and no check inside Kokua can change that.
- **The web front end having no authentication.** It binds to `127.0.0.1` by default and is documented
  as having no auth layer. Binding it to a reachable interface hands the assistant to anyone who can
  reach the port. That is your call to make, and the [configuration
  reference](docs/reference/configuration.md#web) says so.
- **An MCP server you chose to connect doing what its tools do.** Kokua does not vet remote tools.
- **Third-party front ends and toolsets** installed through the `kokua.frontends` and `kokua.toolsets`
  entry points. They run as first-class code by design; report those to their authors.
- **A dependency advisory with no demonstrated path through Kokua.** A version bump is an ordinary
  issue.

## Tightening your own install

Three settings do most of the work, and all three are in
[`config.toml`](docs/reference/configuration.md):

- Add to `[security] confirm_tools` rather than removing from it. Adding `read_conversation` and
  `search_conversations` is the usual next step if cross-conversation injection worries you, at the
  cost of unattended scheduled runs that read history.
- Leave `agents.*` in `[security] locked_config_keys`. Removing it hands the assistant its own
  capability table.
- Keep `[web] host` on loopback unless you have put something in front of it.
