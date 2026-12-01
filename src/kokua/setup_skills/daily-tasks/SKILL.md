---
name: daily-tasks
description: Set up recurring daily or weekly tasks for the user. Use when the user asks for daily tasks, a morning briefing, a recurring reminder, or something done on a schedule.
---

# Set up daily tasks

If the user asked to start a conversation for this, call `start_conversation` with `skill` set to
`daily-tasks`, and do not begin here. If this conversation opened with "Use the `daily-tasks` skill to begin.",
you are already in that conversation: do not call `start_conversation`, and begin at step 1.

Work one question at a time, and wait for each answer.

## Steps

1. Ask the user to describe a normal weekday: when it starts, what they check first, what they dread
   forgetting.

2. Propose two or three tasks that fit, each in one line with the time it would run. Good candidates are a
   morning briefing, a weekly review, or a reminder. Ask which to create. Create nothing they did not
   accept.

3. Load the `scheduling` toolset with `load_tools`. Then, for each accepted task, call `schedule_task`
   with a short kebab-case `name` and a `prompt` that stands on its own: the task starts with no memory
   of this conversation. For a task every day, pass `schedule_type="daily"` and `time_of_day="HH:MM"`
   (24-hour, for example "07:30"). For a weekly one, pass `schedule_type="weekly"`, `time_of_day`, and
   `weekday` as one of mon, tue, wed, thu, fri, sat, sun.

4. Explain once: a task runs unattended, with nobody there to answer a prompt. Any tool that asks first
   (writing a file, running a command, editing the profile) is refused inside a task. Write each task's
   prompt so it needs only tools that do not ask. If a task needs one that asks, say so now.

5. List what you created, with the next run time of each, and tell the user how to change or remove one
   by asking you.
