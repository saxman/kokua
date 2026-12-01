# Explanation

Understanding-oriented documentation: why Kokua is shaped the way it is. Read these when a rule
elsewhere in the documentation looks arbitrary.

- **[Design principles](design-principles.md)**: why Kokua exists, and the six principles that serve
  that goal, each with the code backing it and what it therefore rules out. Start here.
- **[Architecture](architecture.md)**: the whole map. Module layout, control flow, configuration
  layering, images, MCP, planning, and the web front end.
- **[Getting started](getting-started.md)**: the first run, step by step: a pre-written welcome, a request
  matched to a skill, a deferred conversation switch, the always-in-context profile against retrieved memory,
  and a document collection as a gated capability.
- **[Tool access](tool-access.md)**: availability, residency, and approval, the three questions "which
  tools" splits into, and why each is its own key.
- **[Retrieval](retrieval.md)**: how an agent finds the right passage in your notes and papers. Chunking,
  keyword and vector ranking, rank fusion, an index that keeps up with edits, and granting one folder
  rather than all of them.
- **[Auto-approval](auto-approval.md)**: the optional model reviewer that can answer an approval
  prompt in your place, what it can and cannot do, and how the same idea is built elsewhere.
- **[Reload and restart](lifecycle.md)**: picking up a `config.toml` edit from the chat. What each verb
  waits for, what a reload cannot apply, and the approval it cannot yet show you.

For task-oriented recipes see the [how-to guides](../how-to/index.md); for exhaustive settings see the
[reference](../reference/index.md).
