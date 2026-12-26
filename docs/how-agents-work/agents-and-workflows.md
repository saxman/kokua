# Agents and workflows

**In an agent, the model decides what happens next. In a workflow, your code does. Most useful systems are some of each.**

## The idea

In [the turn loop](the-turn-loop.md), the model chooses every step: which tool, in what order, and when to stop. That suits
problems whose steps you cannot list in advance. It also means that anything you need to happen every time is only something you
hope the model chooses.

A **workflow** fixes the order in code. Step one runs, then step two, and each step may be a model call. The model fills in the
content, and it cannot skip a step, because skipping is not one of its options.

A few shapes come up again and again:

- **A chain.** Each step's output is the next one's input, such as an outline and then a draft.
- **A router.** One call sorts the request, and code sends it to the right place.
- **Parallel.** Several calls work at once, and code combines them.
- **Draft and review.** One call writes and another checks. If the check fails, the writer tries again, up to a limit.

These are not opposites. A step in a workflow can be a whole agent, with its own tools and loop, and an agent can start a workflow
as one of its actions. The question for each decision is who should make it. If you can write the rule down, code will follow it
every time. If the right step depends on what turns up, let the model choose.

**Why review needs a separate call.** Asking a model to check the answer it just wrote is weak, since everything that led it there
is still in its context. A reviewer that starts fresh, seeing only the request and the result, has no such attachment. It is still a
model, and can be wrong in its own way.

## Watch it

`/plan` is Kokua's workflow: plan, review the plan, carry it out, review the result. We turned on both automatic reviews and the
pause for approval, and asked for something small (`anthropic:claude-opus-5-5`, Kokua commit `e73fb05`, startup messages and most of
the plan left out):

```text
> /plan Using my notes collection, write a two-sentence reminder about the heating for a house guest.
[turn 1]
Plan:

## Plan: Heating reminder for a house guest
[...]
### Steps

1. **Load the notes tool.** Use `load_tools("documents")`. [...]
2. **Find your notes collection.** [...]
3. **Search for heating notes.** [...]
4. **Read the matching notes in full.** [...]
[...]
### What I'll verify before finishing
- It's exactly two sentences.
- Every fact (temperature, location, times, dos and don'ts) matches the notes, and I'll name which notes I used.
[...]
[plan] Reply 'approve', 'reject', or 'edit: <revised plan>'.
> approve
Here's your reminder:

> **The heating runs on a timer: the radiators drop to 14 degrees at 11pm and warm back up to 19 degrees at 6:30am. So if the flat feels cool late at night or first thing in the morning, that's normal and nothing is broken.**
[...]
```

Then the same request without `/plan`. The model decided for itself what to do, and finished with this:

```text
Here's the reminder:

> "The heating is on a timer: the radiators drop to 14°C at 11 pm and warm back up to 19°C at 6:30 am. Nights can get a bit chilly, so feel free to grab an extra blanket. Please leave the thermostat as it is."
[...]
[assistant] ended: answered at round 6 of 25
```

**We asked for two sentences.** The planned version has two. The other has three, and nothing pointed that out. In the planned run,
"exactly two sentences" was written into the plan, where both the model and the reviewer could see it.

**You could step in at the cheap moment.** The plan arrived before any of the work, and `edit:` would have changed it.

**It cost more.** The planned turn used 9 model calls and 51 seconds. The plain one used 6 calls and 16 seconds. They read about the
same number of tokens, and the planned one wrote nearly four times as many. One run of each shows
the direction and proves nothing about quality in general. For a two-sentence note, the longer route was hardly worth it.

## In Kokua

The order of a planned turn is ordinary Python. Shortened, from
[`workflows/planning/runner.py`](https://github.com/saxman/kokua/blob/main/src/kokua/workflows/planning/runner.py):

```python
            plan = await self._make_plan(msg, mode)
            critique: Optional[list[str]] = None
            if self._settings.plan_review_agent:
                plan, critique = await self._plan_review_rounds(msg, plan, mode, events)
            ...
            if self._settings.plan_review:
                approved = await self._review_with_human(plan, critique)
                if approved is None:
                    await self._ui.send("(plan rejected)", reply_to=msg)
                    return WorkflowResult(committed=False)
            ...
            return await self._execute_with_review(msg, approved, mode, events)
```

The model has no say in whether the review happens. An `if` decides, and the setting is yours. Inside the steps, it is an agent again:
carrying out the plan is one ordinary run of the turn loop, with the usual tools and the usual approvals.

Every review is off in the shipped config, so a plain `/plan` drafts a plan and carries it out. In `[planning]`:

- `plan_review` pauses for you.
- `plan_review_agent` has a separate reviewer check the plan.
- `result_review` has one check the answer before you see it.
- `review_rounds` limits how often either can send the work back. If the answer still fails after that, you get it with the
  unresolved issues listed underneath.

The reviewer is a new agent with no view of your conversation. It can search the web and do arithmetic, so it can check a claim. It
cannot reach your files or memory, or change anything.
[`[reviewers.plan]` and `[reviewers.result]`](../reference/configuration.md#reviewersname) set its model and instructions.

An agent gets the `/plan` command by declaring the `planning` toolset, the same way it gets a tool.

## What it costs

**Time and tokens.** Each review is at least one more model call, and a rejection repeats the work. Use a workflow where a mistake costs
more than the wait.

**Rigidity.** A fixed order cannot take a shortcut when the task turns out to be easy, or change course when the plan turns out to be
wrong.

**A reviewer adds confidence and not certainty.** It can approve a mistake, or reject good work over a detail. Reviewers on the same
model as the writer tend to share its blind spots, so a different model is worth trying.

**Less to see in the terminal.** Reviews and phases show as cards and headings in the web UI. The terminal shows the plan and the
answer. `show_reasoning` streams every step in the web UI, drafts included.

**Start without one.** An agent with good tools handles most requests. Add a workflow when you notice that the same step keeps being
skipped and that it matters.

## Go deeper

- [The turn loop](the-turn-loop.md): what runs inside each step.
- [Delegation](delegation.md): an agent handing over work because it chose to.
- [When it goes wrong](when-it-goes-wrong.md): the mistakes a review is there to catch.
- [Architecture: workflows](../explanation/architecture.md#workflows): how a workflow plugs in.
- [Set up a toolset](../how-to/set-up-toolsets.md#or-carry-a-workflow-instead-of-tools): adding a workflow of your own.
- AIMU: [Agents versus workflows](https://saxman.info/aimu/explanation/agents-vs-workflows/) and [Plan, execute, evaluate,
  replan](https://saxman.info/aimu/how-to/plan-execute-evaluate/).
