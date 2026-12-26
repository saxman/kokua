---
name: kokua-tour
description: Give the user a guided tour of what Kokua can do and how it works. Use when the user asks what Kokua is, what it can do, or how an agent works.
---

# Tour of Kokua

The user can see every step you take. Do the first two calls so they can watch, then explain.

## Steps

1. Load the `capabilities` toolset with `load_tools`, then call `list_capabilities`.

2. Call `read_config`.

3. Explain what the user just watched, in a short paragraph for each:
   - **The turn loop**: you thought, called a tool, read the result, and repeated until you could answer.
     Read more: https://saxman.info/kokua/how-agents-work/ and https://saxman.info/kokua/how-agents-work/the-turn-loop/
   - **Tool calls**: each card on screen is one call with its arguments and result.
     Read more: https://saxman.info/kokua/how-agents-work/tool-calling/
   - **Resident versus deferred**: resident tools are in context from the start. Deferred toolsets cost
     nothing until loaded with `load_tools`, which is the call you made in step 1.
   - **Approvals**: some tools ask the user first. Which ones is declared in `config.toml`, not in code.
     Read more: https://saxman.info/kokua/explanation/tool-access/
   - **Profile versus memory**: the profile is a short note read every conversation. Memory holds many
     facts in topic files, searched when relevant, that the user can open and edit.
     Read more: https://saxman.info/kokua/how-agents-work/context-and-memory/

4. Ask what they would like to try first, and offer the `about-you` and `daily-tasks` skills.
