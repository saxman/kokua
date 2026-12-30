"""Running a turn: reactive (the user sent something) and proactive (a scheduled task fired).

## Concurrency invariants

Every rule here was learned from a bug. Read them before changing anything in this module.

1. **One gate hold per task, taken exactly once.** ``TurnGate`` is writer-preferring: a waiting
   exclusive() blocks new readers, so a task that holds a reader and takes a *second* one deadlocks
   against a concurrent exclusive() waiting for a count the outer hold will never release. Every path
   below takes exactly one ``gate.turn(...)`` and calls no path that takes another; do not wrap a call to
   ``reactive`` or ``proactive`` in a gate hold. An unattended run's hold is taken by ``_run_unattended``
   and the child task it starts takes none; the per-conversation lock is an ``asyncio.Lock``, which has
   no owning task, so holding it around a child is sound.
   ``ConversationBook``'s ``delete``, ``retitle``, and ``truncate`` each take that one conversation's own
   ``gate.turn``, so a path here that deletes has to run outside its own hold, which is why
   ``_prune_task_conversations`` runs after ``_run_unattended`` returns. ``truncate`` also drops the
   conversation's cached agent while a queued turn may still hold it (``reactive`` fetches its agent
   before taking the gate), so that turn would finish on a replaced agent and have its output discarded
   by ``persist``. The running-turn refusal in ``Assistant.truncate_conversation`` keeps this out of
   reach; GitHub issue #1 is the deeper fix.
   The ``profile`` toolset's ``update_profile`` is deliberately not a holder: it rewrites the calling agent's system
   message in place, so a turn queued behind it runs on the new profile (``toolsets/profile.py`` says why that is safe).
   (Regressions: ``test_proactive_new_session_holds_at_most_one_gate_turn``,
   ``test_delete_does_not_wait_for_a_turn_on_another_conversation``,
   ``test_a_turn_queued_behind_a_profile_write_runs_on_the_new_profile_and_is_saved``.)

2. **Pin for the whole turn.** The agent registry evicts LRU. Without a pin, another conversation's
   turn can evict this one's agent mid-run, and persisting afterwards would rebuild a stale agent
   from the store and silently lose this turn's output. Pin before the gate, unpin in a ``finally``.

3. **``streaming_conversation`` is set for every turn, unconditionally.** Two readers depend on it:
   the web channel mutes frames from a turn that isn't the conversation being viewed, and the
   approval gate holds a gated call until that turn's conversation is shown (invariant 12). The terminal
   needs it too, so a turn on the conversation in view reads as foreground; since the terminal can switch
   conversations (``/new``, ``/switch``), a gated call in a CLI turn the user left waits exactly as a web
   one does. The terminal does not mute, deliberately: it has nowhere else to put a background turn's
   frames, so it keeps printing them where the user now is, as the switch command's reply says.
   ``subagent_events``, ``current_metrics`` (``core/metrics.py``), ``current_requests``
   (``core/requests.py``), ``current_artifacts`` (``core/artifacts.py``), and ``current_approval_log``
   (``core/approval_log.py``) follow the same discipline: set before the turn's first ``await`` and reset
   only in the ``finally``, so a spawn, model call, tool publish, or gate decision racing the window is
   never attributed to a finished turn or to none. On the unattended path ``_run_unattended`` sets
   ``subagent_events``, ``current_artifacts``, and ``current_approval_log``, while ``_unattended_body``
   opens and resets its own ``current_metrics`` and ``current_requests`` around its whole body, since it
   runs in a child task with no shared ``finally``.
   The channel's catch-up record is opened in the same place but *ended by ``_persist``*: the store and
   the record stand for the same output, so ending it beside the write that supersedes it keeps a
   switch-in from replaying both. Every turn opens one, unattended runs included (a firing in its own
   conversation streams muted like any background turn). An unattended run opens its record *inside* the
   gate, because a firing queued behind a turn on the same conversation would otherwise replace that
   turn's record while it still stands in for live output.
   (Regressions: ``test_a_firing_in_its_own_conversation_streams_its_activity``,
   ``test_an_unattended_turn_opens_a_catch_up_record_for_the_conversation_it_runs_in``.)

4. **A proactive run never touches the active pointer.** It is not "switching" to a conversation,
   just running a turn on one: the registry looks up any conversation's agent by id. Leaving the
   pointer alone is what makes everything else consistent: a message the user sends during the run
   still binds to the conversation they are actually looking at, and there is no active id for a
   concurrent switch to race or for a ``finally`` to clobber back. The run's gated tool calls are
   denied by ``proactive_turn``, not by which conversation is in view: a backgrounded reactive turn's
   calls wait for the user (invariant 12), but a firing has nobody to wait for, and one that fell back
   to the viewed conversation would otherwise look foreground and prompt.

5. **Record a turn's sub-agent events before its own notification send, in every branch.**
   ``_record_provenance`` is synchronous, but a cancelled or failed turn still awaits once more (the
   "(stopped)" notice, or the failure message) before the shared ``_persist``; a second cancellation
   during that send would propagate past a record placed after it and drop the turn's events. So every
   branch (cancelled, connection error, generic error, success) records as its first action. Every path
   resolves the index it records under with ``resolve_user_index``, not the pre-run length, since a first
   turn seeds the system message ahead of the user message. A workflow's index cannot come from its
   ``WorkflowResult`` (a cancelled or failed run raises instead of returning one), so a workflow
   publishes it through ``WorkflowContext.publish_user_index`` as it commits and the workflow branch
   reads ``ctx.user_index`` back in a ``finally``. The unattended path holds a failed run's error in
   ``_unattended_body`` rather than letting it propagate, so the record and the snapshot happen before
   ``proactive`` reports the failure.
   (Regressions: ``test_a_second_cancellation_during_the_stopped_send_still_records``,
   ``test_a_cancelled_rich_workflow_still_records_its_published_events``,
   ``test_a_failed_rich_workflow_still_records_its_published_events``,
   ``test_a_first_turns_cards_anchor_to_its_user_message_past_the_system_message``.)

6. **An unattended turn never lets an exception escape.** A scheduled firing has no user awaiting it
   and runs inside a scheduler job with no handler of its own, so a propagating error would take the
   scheduler down with it. Report it on the channel and swallow it. Invariant 7 is the same rule for
   the one cancellation that is not an error.

7. **A stop ends a firing; a shutdown ends the process. Both arrive as a cancellation.** Cancelling the
   task a firing runs *in* is the scheduler's job (``Scheduler.cancel``), and that unregisters the job
   too, so stopping a run that way would silently disarm the task's schedule. So ``_run_unattended``
   runs the turn in a child task, registers *that* in the ``TurnTracker`` (keyed by conversation, and
   carrying the task id a stop looks it up by), and a stop cancels the child; the scheduler job then
   returns and re-arms as if the run had finished. Cancellation cascades into the awaited task, so the
   child is cancelled either way and its state cannot tell a stop from a shutdown;
   ``asyncio.current_task().cancelling()`` can, since it counts only cancellations aimed at this task. A
   stop becomes an ordinary return (invariant 6's shape), while a cancellation aimed here keeps
   propagating. The child records and persists its partial turn either way (invariant 5).
   The tracker entry is added *inside* the gate, like the catch-up record: a firing queued behind a turn
   on this conversation would otherwise overwrite that turn's entry, the one ``/stop`` reaches, so a
   queued firing is not yet stoppable. The converse applies on a channel with no conversation list,
   where a firing shares the viewed conversation: a reactive turn is tracked when *submitted* rather
   than when it takes the gate, so a message sent during a firing replaces the firing's entry. One entry
   per conversation is what keeps a finished turn from ever cancelling a live one. Every reactive turn is submitted
   through ``Assistant._submit_turn``: by the serve loop, ``retry_turn``, ``_start_opening`` (a conversation Kokua
   opened), and ``_deliver_background`` (a completion turn). A message typed just after one of the last three can find
   the new entry before its bus exists, which ``Assistant._offer_message``'s ``bus is None`` check answers by running
   the message as its own turn.
   Known gap: on the terminal, ``/switch`` mid-firing points ``/stop`` at the conversation moved to, and
   the unmuted firing keeps printing wherever the user went. Both terminal gaps come from a channel whose
   ``supports_conversations`` is false sharing the viewed conversation with a scheduled run (GitHub
   issue #9).

   Shutdown must not follow the one-entry rule, because replacing an entry does not end the turn it
   replaced: it cancels and awaits ``TurnTracker.live()`` instead. A turn left out would be cancelled by
   the event loop after the store closed, and its invariant-5 record would raise ``I/O operation on
   closed file`` from an unwatched task, losing its partial answer. Teardown cancels pending openings
   (``Assistant._open_pending``) first, since one would submit a turn after that list is read, and sets
   ``Assistant._closing`` before doing so, so a turn finishing meanwhile cannot start an opening the
   cancel loop never saw (``_handle`` reads the flag). A turn cancelled there ends stopped, and a stopped
   turn opens nothing. Background workers are cancelled and awaited after the turns and before the store
   closes (``BackgroundWorkers.shutdown``), each owing its "stopped" outcome rather than starting a turn.
   (Regressions: ``test_a_running_firing_is_tracked_under_its_task_so_it_can_be_stopped``,
   ``test_shutdown_cancellation_still_takes_the_firing_down_with_it``,
   ``test_shutdown_waits_for_a_turn_a_later_message_displaced``,
   ``test_a_turn_finishing_during_shutdown_starts_no_opening``,
   ``test_shutdown_owes_a_stopped_outcome_for_each_running_worker``.)

8. A reactive turn owns its auto-approval budget, opened as ``current_review_context`` (``core/auto_approval.py``)
   for the turn's duration and absent outside one. Per turn rather than per gate, because concurrent turns on
   different conversations would otherwise share one counter and one conversation's retry loop could spend
   another's. Absent in an unattended turn on purpose: a gated call there is denied before a reviewer is asked, so
   the missing context is a second, structural reason nothing is auto-approved in a turn nobody asked for. (A
   reactive turn the user has switched away from does open one, and is reviewed off screen: someone asked for it,
   and invariant 12 says what they are shown.) A background worker and a completion turn open one too, judging
   against the spawning turn's request, never the result's text, which is a model's words; a completion turn's is
   marked (``ReviewContext.completion``) so ``compose_subagent`` starts no background work from it. The one thing it
   may start is its next wake-up, which carries the same request and is limited (``WAKE_UP_LIMIT``). A turn begun
   by a message the model wrote is marked too (``ReviewContext.model_written``): it is not reviewed, and starts neither.
   (Regressions: ``test_the_worker_judges_against_the_spawning_request_with_its_own_budget``,
   ``test_a_completion_turn_judges_against_the_spawning_request``,
   ``test_background_is_refused_inside_a_completion_turn``, ``test_a_retried_opening_message_is_still_the_models``,
   ``test_a_woken_turn_can_set_the_next_wake_up_and_keeps_the_request``.)

9. **A message typed mid-turn reaches the running turn or becomes the next one, never both and never neither.**
   ``MessageBus.send`` and ``close`` are both synchronous and asyncio is single-threaded, so the serve loop cannot
   observe a bus as open in the same tick the ``finally`` shuts it. A message accepted after the loop's last drain
   is never read, so ``close`` hands it back and this path runs it as a follow-up turn. "Never both" rests on the
   entry agent's run opening the conversation's own cursor (``ENTRY_SOURCE``): ``close`` measures leftovers from
   that cursor's position, so handing this run a worker's independent source would re-run every *delivered* message
   as its own turn. A stop is the deliberate exception: someone who cancelled the turn is not asking for one more,
   so those messages are reported as undelivered instead. A background worker's result is not the user's and is
   never re-submitted here: on every ending, a stop included, it is owed (invariant 14).
   Known window: the re-submit runs after the ``finally`` has released the gate, so an exception escaping that block
   (from ``_persist``, the gate's ``__aexit__``, ``_notify_if_backgrounded``, or a cancellation landing in
   ``_report_undeliverable``) drops the leftovers, which is "neither". Moving the re-submit into the ``finally``
   would await during a cancellation and re-run a gate-cancelled turn's messages, which is worse.
   ``_report_undeliverable`` catches everything but cancellation so that an invariant-10 notice cannot widen this
   window.
   A scheduled firing carries the same bus and guarantee, differing in three ways that follow from its shape.
   ``_run_unattended`` opens the bus, since the child task copies the context at creation, and ``close`` must be
   reached outside the gate hold: the follow-up turn takes a hold of its own, and a re-submit from inside would wait
   on the firing's own per-conversation lock (invariant 1). The window above is wider, because a firing reports a
   failure rather than catching it, so a failed run's leftovers are lost. And a stopped firing drops its leftovers
   silently, with no "not delivered" notice, even where ``echo_reply`` puts its output in front of a reader.
   (Regressions: ``test_a_message_the_entry_agent_never_read_runs_as_a_follow_up_turn``,
   ``test_the_entry_agents_run_opens_the_conversations_own_cursor``,
   ``test_a_stopped_turn_does_not_resubmit_its_undelivered_messages``,
   ``test_a_user_message_no_reader_matched_still_runs_as_a_follow_up_turn``,
   ``test_a_message_an_unattended_firing_never_read_runs_as_a_follow_up_turn``.)

10. **A message addressed to an agent is delivered to a matching reader at its next round boundary, or reported
    undeliverable because no matching reader took it, never both and never neither.**
    ``close`` splits by who a message was *from*, not who it was for: a user's message to a run nothing answered for
    is re-submitted (invariant 9), while an agent's cannot become a turn, because that would put words in the user's
    mouth, so its fallback is a sentence.
    "A matching reader" is the weak reading on purpose: a bare label naming several runs is satisfied by any one of
    them, because the drain record is per message rather than per address. The stronger rule would need to know
    which addresses are still running, which AIMU's protocol does not say (see ``MessageBus._register``), so a
    sender can be told a message was accepted and later that nothing took it, never that a particular run read it.
    The bus records which messages a reader drained; a cursor position cannot carry that, since every cursor
    advances past every message whether its filter matched or not. ``close`` returns the user's messages to re-run
    and the agents' to report, and this path reports before re-running, so the notice reads ahead of the follow-up
    turn's output.
    **Where the report goes follows from who is watching, not from which path ran.** The report is display-only and
    lands after ``_persist`` and after the ``finally`` has reset ``streaming_conversation``, so sent to a channel
    showing another conversation it would be lost, not just misplaced. ``_report_undeliverable`` therefore compares
    the turn's conversation with the active one and raises a ``ChannelUI.alert`` when they differ. A scheduled
    firing is backgrounded by construction (invariant 4), so it alerts, except on a channel with no conversation
    list, where it shares the viewed conversation.
    The sentence has three known gaps: an exception escaping the outer ``finally`` (invariant 9's window), a stopped
    turn (the report sits after the ``finally``, the cancelled branch returns before it, and an await cannot move
    inside a cancellation), and a firing whose own run failed (the error raises past the report). A message to an
    address that never existed this turn is reported like any other undeliverable one; refusing it at send time
    belongs with whatever lets a sender write an address.
    **The record has no such gaps: ``_record_undelivered`` persists the same list
    (``ConversationBook.record_undelivered``) from inside the outer ``finally`` on both paths, right after the
    ``bus.close()`` that discovers it, so every ending reaches it.** The write is synchronous, which is why it can
    sit there and the report cannot. A firing's index is resolved in a child task that raises on two of its three
    endings, so ``_unattended_body`` publishes it (see :class:`_PublishedIndex`). Both calls catch: a store error
    must not replace a cancellation propagating out of that ``finally``, nor skip the teardown below it and leave
    the turn's pin and contextvars set for the life of the process.
    **The write takes no hold of its own, so a delete racing it is :meth:`ConversationBook.record_undelivered`'s own
    guard to refuse** (its docstring says why that suffices). ``_record_provenance`` runs inside the hold and has no
    such exposure; the re-submit takes a whole new hold, sequential rather than nested, which invariant 1 allows.
    (Regressions: ``test_close_reports_an_undelivered_agent_message_rather_than_resubmitting_it``,
    ``test_a_message_every_cursor_passed_over_is_reported_rather_than_lost``,
    ``test_a_bare_label_one_of_two_readers_drained_is_delivered_not_reported``,
    ``test_an_undelivered_agent_message_is_reported_and_not_rerun``,
    ``test_a_backgrounded_turns_report_is_logged_rather_than_sent_to_the_wrong_conversation``,
    ``test_a_channel_that_cannot_take_the_report_still_leaves_the_resubmit_to_run``,
    ``test_a_stopped_turn_still_records_an_undelivered_agent_message``,
    ``test_a_stopped_firing_still_records_an_undelivered_agent_message``,
    ``test_a_delete_racing_the_undelivered_record_does_not_resurrect_the_conversation``.)

11. **A reload or restart drains on a task outside every turn, holds the drain until teardown, and no turn starts
    while it is pending.** The drain is ``TurnGate.exclusive()``, which waits for the reader count to reach zero.
    The lifecycle tool asks from inside a turn whose reader is in that count, so a tool taking the hold itself would
    wait on its own turn forever and, the gate being writer-preferring, freeze every other conversation too
    (invariant 1's deadlock; see ``SettingsApplier.apply_one``). So ``Assistant.request_lifecycle`` only records the
    request and starts ``LifecycleRunner._carry_out`` as a task of its own, which takes the hold once the asking
    turn has saved its reply (``_persist`` runs inside the turn's hold) and every other turn, sub-agents and firings
    included, has finished.
    On success the hold is kept until ``Assistant.run``'s teardown cancels the task: releasing it as the serve loop
    ends would let a queued firing through onto an assistant about to close its store. While the request is pending,
    every route that starts or joins a turn refuses instead of queuing, because a queued message is lost to a
    restart and a new turn extends a wait that has no timeout: the serve loop replies to a typed message or a
    workflow command (above the mid-turn delivery to ``_offer_message`` and the submit), and
    ``Assistant.retry_turn`` raises ``LifecyclePending``. Approval and decision replies still pass, since a
    waited-on turn may be waiting on one, and ``/stop`` then reaches every live turn rather than the viewed one. A
    backgrounded turn waiting for its conversation to be shown (invariant 12) holds the drain like a prompt on
    screen; selecting a conversation is not refused, so the drain ends once the user opens it and answers, or stops
    the turn.
    Every other front-end operation that takes the gate (deleting, truncating, or renaming a conversation,
    regenerating a title, applying settings, running a task now) refuses through
    ``LifecycleRunner.refuse_while_pending``: writer preference would queue it behind the drain on the web front
    end's socket-reading task, where an approval reply behind it could never be read, so the drain would never
    finish. A tool-queued rename (``schedule_rename``) and a task's pruning of old runs take unguarded paths, since
    neither runs on a front end's task; each queues behind the drain and is cancelled at teardown if the request is
    carried out.
    A scheduled firing is refused at entry, in ``Assistant._proactive`` before a target is resolved, so it mints no
    empty conversation; the model's ``run_scheduled_task`` is refused by ``TaskService.run_now`` and told so. A
    firing already queued on the gate when the request arrived is left to teardown. Both refusals raise an alert
    naming the task, since the scheduler retires a one-shot as spent whether or not it ran.
    ``Assistant._open_pending`` drops an opening it finds a request pending for, and ``Assistant._start_opening``
    leaves the opening owed for a later select.
    The drain also waits for background workers (``BackgroundWorkers.wait_idle``; ``start`` refuses while pending),
    ``/stop`` while pending reaches them too, and a result arriving while pending is owed
    (``ConversationBook.owe_background``) rather than started as a turn.
    Known gap: a message the bus accepted before the request and no run read is re-submitted by
    ``_resubmit_messages`` after the finishing turn's hold has released; it queues behind the drain and is cancelled
    at teardown, so it is lost.
    (Regressions: ``test_tool_request_waits_for_its_own_turn``,
    ``test_a_firing_queued_during_the_wait_never_runs``, ``test_new_message_refused_while_pending``,
    ``test_stop_while_pending_cancels_every_waited_turn``,
    ``test_an_approval_reply_still_reaches_a_waited_turn``, ``test_gate_taking_operations_refuse_while_pending``,
    ``test_a_firing_arriving_while_pending_mints_no_conversation``,
    ``test_a_firing_refused_while_pending_raises_an_alert_naming_the_task``,
    ``test_a_restart_waits_for_background_workers``, ``test_stop_while_pending_reaches_background_workers``,
    ``test_a_result_arriving_while_pending_is_owed_and_runs_after_start``.)

12. **A gated call waits for its own conversation to be shown, and only the shown conversation's replies answer
    it.** Switching away never cancels a reactive turn or costs it a capability:
    ``HumanGate.approve`` raises one card per waiting call and sleeps until ``HumanGate.show_waiting`` says that
    conversation has been drawn, then prompts there. Denying instead would leave the user coming back to calls
    refused by a decision they never made. Two halves keep the wait honest.
    *Shown* is not *in view*: a front end repaints after a switch and wipes a prompt sent before the repaint, so a
    conversation the user left counts as shown again only once its front end has called
    ``Assistant.show_waiting_prompts`` after that repaint (the web front end's ``_sync_view``, the core's switch
    report on the terminal), naming the conversation it repainted; a show arriving after the user has moved again
    counts for nothing. *Answered* is scoped to the screen: a typed reply naming no prompt answers only the oldest
    waiting call of the conversation in view, and a reply naming another conversation's prompt is consumed and
    answers nothing, so a "y" typed in one conversation never approves a call in another. A switch away puts a
    prompt back to waiting (``HumanGate.leave``); a call stops waiting without the user only when its turn is
    cancelled (``/stop``, deleting its conversation, shutdown, or the web connection closing), recorded as
    ``stopped``. The auto-approval reviewer needs no view: it runs as the call arrives, inside invariant 8's budget,
    and an off-screen approval raises its own card. A workflow decision waits by the same rule. A waiting call holds
    its turn, so it holds a pending reload (invariant 11); it would hold a settings save's drain while its answer
    queued behind the save, so ``Assistant.apply_settings`` refuses with ``DecisionWaiting`` while anything waits;
    and deleting a conversation cancels every turn on it, displaced ones included, since an older waiting turn holds
    the slot the delete waits for. A reactive call whose turn names no conversation (which invariant 3 rules out) is
    denied rather than left waiting for a show that cannot come, and a decision takes its default. A background
    worker's gated calls wait by the same rule: it keeps the spawning conversation as its
    ``streaming_conversation``.
    (Regressions: ``test_background_turn_waits_until_its_conversation_is_shown``,
    ``test_approve_backgrounded_waits_without_prompting``,
    ``test_switching_away_takes_a_waiting_approval_back``,
    ``test_a_typed_reply_never_answers_another_conversations_call``,
    ``test_a_reply_naming_another_conversations_prompt_answers_nothing``,
    ``test_a_typed_y_in_another_conversation_leaves_the_call_waiting``,
    ``test_a_review_ending_between_the_switch_back_and_the_repaint_waits_for_the_repaint``,
    ``test_a_switched_away_decision_waits_and_asks_once_shown``,
    ``test_switching_in_draws_a_waiting_prompt_after_the_history_frame``,
    ``test_a_settings_save_is_refused_while_a_call_waits``,
    ``test_deleting_a_conversation_ends_a_displaced_turn_waiting_on_a_gated_call``,
    ``test_a_show_for_a_conversation_already_left_again_does_nothing``,
    ``test_a_gated_call_with_no_turn_conversation_is_denied_rather_than_left_waiting``,
    ``test_the_worker_keeps_the_spawning_conversation_as_its_streaming_conversation``.)

13. **A background worker takes no conversation lock and no gate reader, is waited for by the lifecycle drain alone,
    and owns its own per-turn contextvars** (``core/background.py``). A lock or a reader would block chat, and a
    settings save's drain, for the worker's whole life. The turn's sinks it would otherwise inherit are recorded
    when that turn ends, so events written there later are lost: its card and approval decisions join the spawning
    turn's list and log (``TurnSpawns``) until that turn records, and are merged into the store at the recorded
    index after. ``_record_provenance`` marks the turn recorded before reading the list.
    (Regressions: ``test_the_worker_does_not_write_into_the_spawning_turns_contextvars``,
    ``test_events_of_a_worker_finishing_before_its_turn_records_join_that_turns_list``,
    ``test_events_of_a_worker_finishing_after_its_turn_recorded_are_merged_at_its_index``,
    ``test_a_workers_approval_decisions_merge_at_the_index_of_a_turn_that_recorded``,
    ``test_a_spawning_turn_records_its_index_for_its_background_workers``,
    ``test_a_settings_save_does_not_wait_for_a_background_worker``.)

14. **A worker's outcome, or a wake-up that is due, reaches a running turn or becomes a turn of its own, never both,
    never neither, never as the user's words, and never as the request a reviewer judges against.** A wake-up due
    while neither may start stays pending instead of being owed (``core/wakeups.py``). An outcome travels
    as a ``BACKGROUND`` message, which ``close`` hands back undrained like a user's (invariant 9), not reported like an agent's (invariant 10):
    it is work someone asked for, and a sentence would lose it. A workflow turn's bus refuses one, since a planner's
    rolled-back draft would drain it and keep nothing to owe; it is owed instead, since a turn of its own would take
    the workflow's tracker entry from ``/stop`` (invariant 7). A delivery that
    raises owes it. The turn's ``finally`` keeps each one owed (``_owe_results``) on every ending, reactive and
    unattended alike, rather than re-submitting it: joined to the user's follow-up, a model's text would enter the
    request auto-approval judges, and run inline it would start a turn from a task that a shutdown, a delete, or a
    model switch may have cancelled. A completion turn ending before it commits its message owes its own outcome
    again, so a shutdown or a restart never loses it. ``Assistant._handle`` (``_proactive`` for a firing) starts
    what is owed only after a turn that ended well, so a stop never re-runs what it stopped. A completion turn's
    message is tagged ``PROVENANCE_BACKGROUND``.
    (Regressions: ``test_a_background_result_nobody_read_is_resubmitted_not_reported``,
    ``test_an_undrained_user_message_runs_and_a_background_result_is_owed``,
    ``test_a_stopped_turn_owes_its_unread_background_result``,
    ``test_a_background_result_an_unattended_firing_never_read_is_owed``,
    ``test_a_completion_turns_message_is_tagged_and_its_record_stored``,
    ``test_a_result_arriving_mid_turn_is_delivered_into_it``,
    ``test_two_results_finishing_together_both_reach_the_model``,
    ``test_a_completion_turn_cancelled_before_it_commits_is_owed_not_lost``,
    ``test_a_stopped_turns_owed_results_wait_for_the_next_good_turn``,
    ``test_a_result_arriving_during_a_workflow_turn_runs_as_its_own_turn_after_it``,
    ``test_a_delivery_that_raises_is_owed_and_the_registry_still_empties``.)

Request and ending frames (``TurnRequests``' ``notify``) are scheduled from AIMU's synchronous sink
onto the event loop as tasks that copy the turn's context. Markers are emitted when a call completes, so
each follows the output it explains; delivery relative to other frames is not guaranteed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Optional, Union
from uuid import uuid4

from aimu import PROVENANCE_KEY, PROVENANCE_PROACTIVE
from aimu.aio import ModelConnectionError, ModelNotInstalledError, ModelRefusalError, RunHandle
from aimu.aio.channels.base import ChannelMessage
from aimu.sessions import SessionSummary

from kokua import attachments
from kokua.channels.web import proactive_turn, streaming_conversation
from kokua.config.file import thinking_request
from kokua.core.auto_approval import ReviewContext, current_review_context
from kokua.core.background import BackgroundOutcome, TurnSpawns, current_turn_spawns
from kokua.core.build import model_label
from kokua.core.conversations import turn_numbers
from kokua.core.errors import describe_error
from kokua.core.approval_log import ApprovalLog, current_approval_log
from kokua.core.artifacts import ArtifactSink, current_artifacts
from kokua.core.messages import (
    PROVENANCE_BACKGROUND,
    PROVENANCE_MIXED,
    PROVENANCE_OPENING,
    PROVENANCE_OPENING_MESSAGE,
    answer_stranded_tool_calls,
    derive_title,
    last_assistant_index,
    resolve_message_indices,
    resolve_user_index,
)
from kokua.core.messaging import ENTRY_SOURCE, Message, MessageBus, current_bus
from kokua.core.metrics import TurnMetrics, current_metrics, record_event
from kokua.core.requests import TurnRequests, current_requests
from kokua.core.subagents import subagent_events
from kokua.core.turn_registry import TurnInfo
from kokua.scheduling import FiringResult, RunOutcome, current_task
from kokua.workflows import SettingsView, WorkflowContext, is_rich

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProactiveTarget:
    """Which conversation an unattended run uses, and how it reports itself.

    A firing normally mints its own conversation, which the user is by definition not looking at, so
    instead of echoing a reply into nowhere it announces that the run finished. On a channel with no
    conversation list there is nowhere else to put it, so it runs in the conversation being viewed and
    echoes the reply there.

    ``prunes_for_task`` is the task whose retention cap this run should enforce afterwards, set only on
    the minting path: a firing that fell back to the viewed conversation minted nothing, and that
    conversation belongs to the user rather than to the task.

    ``task_id`` is which task is firing, and unlike ``prunes_for_task`` it is set on both paths: it is
    what a stop looks the run up by, and a firing is no less stoppable for having run in the conversation
    the user was already looking at.
    """

    conversation_id: str
    echo_reply: bool
    announce: Optional[str] = None
    prunes_for_task: Optional[str] = None
    task_id: Optional[str] = None


@dataclass
class _PublishedIndex:
    """Where an unattended turn's own user message landed, handed back by a body that may raise.

    A stop and a failure of ``_unattended_body`` both raise, so a return value would reach
    ``_run_unattended`` on only one of its three endings, yet the caller needs the index on all three to
    key what the turn's bus hands back, and it never sees ``agent.model_client`` to resolve the index
    itself. So the body publishes it as it commits, as the workflow branch of ``reactive`` does with
    ``WorkflowContext.publish_user_index``.

    ``-1`` is what the store reads as "no turn to key this under"
    (:meth:`ConversationBook.record_undelivered`), so a run that raised before committing anything
    records nothing rather than recording against the wrong turn.
    """

    value: int = -1


def _holds_no_report(session: SessionSummary) -> bool:
    """Whether a task's conversation holds nothing the user would keep over another run's output.

    The retention order in :meth:`TurnRunner._prune_task_conversations` reads this: a run that has no
    report to show is what a cap evicts first, so a task that fails repeatedly cannot cost the user
    the last firing that actually produced something.

    Two ways to hold nothing, because a recorded failure only covers one of them: the reason is keyed
    to the turn's user message, so a firing that raised before its user turn reached the transcript (an
    agent that would not build, a client that failed to construct) has no turn to key one to, and shows
    up as an empty transcript instead. ``message_count`` rather than ``messages`` because the caller
    passes summaries from ``ConversationBook.sessions_for_task``, which carry no messages.
    """
    return bool(session.metadata.get("failure")) or session.message_count == 0


def _describe_refusal(exc: ModelRefusalError, subject: str) -> str:
    """The fragment every refusal message is built from: "declined <subject> (<category>): <why>".

    Not in ``core/errors.py`` with ``describe_error``, which is deliberately provider-agnostic
    (it inspects only the exception chain, never a library's types) and would stop being so the
    moment it read the two attributes only AIMU's refusal carries. ``category`` is the provider's
    own classifier label and leads, because it is the part that tells a user which rephrasing
    might work; both it and ``explanation`` are routinely absent, so neither may reach the text
    as a literal "None".
    """
    label = f" ({exc.category})" if exc.category else ""
    detail = f": {exc.explanation}" if exc.explanation else "."
    return f"declined {subject}{label}{detail}"


def _describe_unavailable(exc: Union[ModelConnectionError, ModelNotInstalledError]) -> str:
    """The fragment for a model that could not be used at all: "couldn't reach ..." or "couldn't use ...".

    One fragment for both, because both mean the same thing to the user (nothing was asked, so
    rephrasing will not help) and land in the same three places. They differ in the remedy. AIMU's own
    ``ModelNotInstalledError`` message names library remedies (``aimu.pull()``, ``pull=True``) that a
    Kokua user has no way to reach, so this builds the sentence from the error's ``model`` and
    ``endpoint`` instead. An AIMU client does not download a missing model, so this is what naming an
    uninstalled Ollama model produces.
    """
    if isinstance(exc, ModelNotInstalledError):
        server = exc.endpoint or "the default host"
        return (
            f"couldn't use {exc.model!r}: it is not installed on the model server at {server}. "
            f"Install it there (`ollama pull {exc.model}` on an Ollama server) and try again"
        )
    return f"couldn't reach the model server: {describe_error(exc)}"


#: How much of one undelivered message's text the notice and the record keep: the same cap
#: ``core/transcripts.py`` puts on a single message on read, since this is the same kind of payload.
#: Truncated rather than spilled to a payload file (as ``core/subagents.py`` does), because the text is
#: one line of context in a sentence, not a tool response somebody may need whole.
UNDELIVERED_TEXT_CHARS = 2_000


def _capped_message_text(text: str) -> str:
    """One undelivered message's text, cut with a note saying how much is missing.

    Feeds both the live notice and the stored record, and the record is why the cap exists:
    ``session.metadata["undelivered"]`` is durable, and its text is written by a model
    (``toolsets/messaging.py``'s ``send_message``) behind nothing but a non-blank check.

    The note matters as it does in ``transcript_export``'s ``_capped``: a silent cut reads as a
    complete short message. Worded like ``core/transcripts.py``'s, so one idiom covers both.

    The number of undelivered messages per turn is deliberately uncapped: each send spends one of the
    sender's rounds, so the round budgets already bound it.
    """
    if len(text) <= UNDELIVERED_TEXT_CHARS:
        return text
    return f"{text[:UNDELIVERED_TEXT_CHARS]}... [message truncated, {len(text)} chars total]"


def _new_run_id(agent_name: Optional[str]) -> str:
    return f"{agent_name or 'assistant'}-{uuid4().hex[:8]}"


def _card_request_entry(record: dict) -> dict:
    keys = (
        "round",
        "payload_ref",
        "payload_chars",
        "message_count",
        "tool_count",
        "endpoint",
        "model",
        "stop_reason",
        "response_ref",
        "tool_call_count",
    )
    return {"kind": "request", **{key: record[key] for key in keys}, "error": record["error"], "agent": record["agent"]}


def _card_ending_entry(record: dict) -> dict:
    keys = ("ended_by", "round", "max_iterations", "error", "truncated")
    return {"kind": "ending", **{key: record[key] for key in keys}}


class TurnRunner:
    def __init__(
        self,
        book,
        ui,
        gate,
        config,
        *,
        tracker,
        decide,
        push_conversations,
        delete_conversation,
        spawn_title,
        state=None,
        reporter=None,
        toolset_of=lambda agent, tool: None,
    ):
        self._book = book
        # Where a sub-agent's request and ending entries are appended to its card.
        self._reporter = reporter
        # Frame tasks scheduled from AIMU's synchronous sink, held until done so none is garbage collected.
        self._frame_tasks: set[asyncio.Task] = set()
        # Where a firing registers itself while it runs, so a stop can reach it. The reactive path's own
        # entries are added by `Assistant._submit_turn`, which owns the handle it starts.
        self._tracker = tracker
        self._ui = ui
        self._gate = gate
        self._config = config
        # Handed to a workflow through its context, so the core never learns any workflow's reply
        # vocabulary.
        self._decide = decide
        self._push_conversations = push_conversations
        # The assistant's own delete, not the book's: it also cancels the conversation's turns, takes its
        # cards down, and switches the view away, which matters when a firing prunes the run the user is reading.
        self._delete_conversation = delete_conversation
        # Starts the background write of a generated title, once a conversation has derived its
        # placeholder one. The assistant's, because the task outlives this turn and shutdown has to be
        # able to end it; all this module knows is the moment a conversation first gets a title.
        self._spawn_title = spawn_title
        # Names the toolset that gave an agent a tool, so each of the entry agent's calls is recorded
        # under the toolset that served it (see `_call_toolsets`).
        self._toolset_of = toolset_of
        # Shared toolset state, passed through to a workflow's context. Assigned after construction by
        # the composition root, which builds it later (see Assistant.create).
        self.state = state

    def _notify_request(self, kind: str, record: dict) -> None:
        """Show one request or ending record: on the channel for the entry agent's run, and in the
        card whose id is the run's id for a sub-agent's. Called synchronously from AIMU's sink, so the
        frames are scheduled; each task copies the current context, which is what carries the turn's
        ``streaming_conversation`` (background muting) and ``subagent_events`` (recording)."""
        requests = current_requests.get()
        # A record counts as the entry's only when the turn named one: a workflow-shaped turn names none, and
        # a record with no run id would otherwise match that None.
        is_entry = (
            requests is not None and requests.entry_run_id is not None and record["run_id"] == requests.entry_run_id
        )
        in_card = record["parent_run_id"] is not None
        if not is_entry and not in_card:
            return  # a critic's run, or any run of a turn with no named entry: recorded, not shown live
        loop = asyncio.get_running_loop()
        coroutines = []
        if kind == "request":
            if is_entry:
                coroutines.append(self._ui.show_request(record))
            elif self._reporter is not None:
                coroutines.append(self._reporter.append(record["run_id"], _card_request_entry(record)))
        else:
            coroutines.append(self._ui.show_ending(record))
            if in_card and self._reporter is not None:
                coroutines.append(self._reporter.append(record["run_id"], _card_ending_entry(record)))
        for coroutine in coroutines:
            task = loop.create_task(coroutine)
            self._frame_tasks.add(task)
            task.add_done_callback(self._frame_task_done)

    def _frame_task_done(self, task: asyncio.Task) -> None:
        self._frame_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Showing a request or ending frame failed.", exc_info=task.exception())

    # --- reactive -------------------------------------------------------------------------------

    async def reactive(
        self, msg: ChannelMessage, *, conversation_id: str, workflow=None, tid: Optional[int] = None
    ) -> bool:
        """Run a user-initiated turn and send its reply. See the module's concurrency invariants.

        Returns whether the turn ended well: True only when it succeeded and was not stopped, which is
        what ``Assistant._handle`` reads before opening a conversation the turn asked for. A follow-up
        turn (invariant 9) runs inside this call and its result, a stop included, is folded into this
        one, since its own ``reactive`` catches everything.
        """
        started = time.monotonic()
        agent = self._book.agent_for(conversation_id)
        # Resolved once so the run and the record cannot disagree. A per-turn request (the web composer's
        # picker, the CLI's /think) applies only to the entry agent's own run; a workflow drives its agents
        # at the efforts their tables declare, so recording a request there would claim an effort never used.
        declared = self._config.thinking_for(self._config.entry_agent)
        # `or {}` guards a message from an unknown channel; no known channel sets metadata to None.
        requested = thinking_request((msg.metadata or {}).get("thinking")) if workflow is None else None
        thinking = declared if requested is None else requested
        workflow_command = workflow.command if workflow is not None else None
        # The front end's id for the message it drew, echoed back when the turn reaches the store so the
        # front end can match the two. Not the contextvar reset `token` below.
        bubble_token = (msg.metadata or {}).get("token")
        # Set on a completion turn: the outcome record of the background worker whose result this is (invariant 14).
        background = (msg.metadata or {}).get("background")
        if background is not None and not all(isinstance(background.get(key), str) for key in ("request", "label")):
            # Before the pin, so nothing is held. Refused, not run: the only request left to judge against would be
            # the result's own text (invariant 8).
            logger.warning("Refused a completion turn with a malformed background record: %r", background)
            self._ui.end_catch_up(conversation_id)
            return False
        self._book.pin(conversation_id)  # invariant 2
        token = streaming_conversation.set(conversation_id)  # invariant 3
        turn_events: list[dict] = []
        collector_token = subagent_events.set(turn_events)
        # Shares the turn's list, so a background worker finishing before this turn records lands in it (13).
        spawns = TurnSpawns(events=turn_events, approvals=ApprovalLog())
        spawns_token = current_turn_spawns.set(spawns)
        artifacts_token = current_artifacts.set(self._artifact_sink(conversation_id))
        approvals_token = current_approval_log.set(spawns.approvals)
        metrics = TurnMetrics()
        metrics_token = current_metrics.set(metrics)
        # Named before the run so the entry agent's records can be told from a critic's, which is also
        # unparented. Only a plain turn has one: a workflow drives its own agents.
        entry_run_id = _new_run_id(self._config.entry_agent) if workflow is None else None
        requests = TurnRequests(
            payloads_path=self._config.payloads_path,
            capture=self._config.capture_requests,
            notify=self._notify_request,
            entry_run_id=entry_run_id,
        )
        requests_token = current_requests.set(requests)
        # Invariant 8. The request is described rather than raw: a reviewer reads it as the user's own words, so an
        # attached document's text there would let the document speak for the user. A completion turn's text is a
        # model's, so it judges against the spawning turn's request instead, and starts no background work (14).
        request = background["request"] if background else attachments.describe(msg.text or "")
        model_written = bool((msg.metadata or {}).get("model_written"))
        review_context = ReviewContext(request=request, completion=background is not None, model_written=model_written)
        review_token = current_review_context.set(review_context)
        # Open for the turn's whole life so a message typed while it runs reaches it (invariant 9). The serve loop
        # routes by this conversation's tracker entry, which exists before this line runs, so a message drained in
        # the same loop step can find the entry with no bus yet; `Assistant._offer_message` handles that. A late
        # reader is harmless: the bus is append-only. Carries `review_context` because a send arrives on the serve
        # loop's task, where this turn's contextvar is invisible. A workflow's takes no background result (14).
        bus = MessageBus(review_context=review_context, takes_background=workflow is None)
        bus_token = current_bus.set(bus)
        self._tracker.attach_bus(conversation_id, bus)
        # Wired on both: the client for events emitted outside a run, and the agent so AIMU installs it as
        # the run's scoped sink, which stamps agent name, round, and run id on every event and carries the
        # loop's own events (`RunFinished`, `ToolCalled`). The forwarder holds no turn state; the
        # contextvars above keep other conversations' turns out of this record. Assigned per turn rather
        # than at build time so a test can inject its own client.
        agent.model_client.events = record_event
        agent.events = record_event
        # Record this turn's output for a user who switches into its conversation before it finishes;
        # ended below by `_persist` (and again in the `finally`, for a turn that never got that far).
        opening = bool((msg.metadata or {}).get("opening"))
        self._ui.begin_catch_up(
            conversation_id,
            msg.text,
            msg.images,
            token=bubble_token,
            opening=opening,
            background=background,
        )
        succeeded = False
        # Belt-and-braces: the cancelled branch returns before the re-submit, but this flag keeps a stopped
        # turn's leftovers from re-running even if that early return is refactored away.
        stopped = False
        failure_reason = ""  # set on error, so a backgrounded turn's notification can carry the reason
        # Where this turn's sub-agent cards anchor, and where the messages the user sent into the turn
        # landed. Settled in a `finally` on every branch (invariant 5); -1 means no user message was
        # committed, and recording no-ops.
        user_index = -1
        message_indices: list[int] = []

        def record() -> None:
            # Invariant 5: each branch's first action, reading the indices as they stand when it runs.
            self._record_provenance(
                conversation_id,
                user_index,
                thinking=thinking,
                workflow=workflow_command,
                metrics=metrics,
                requests=requests,
                started=started,
                message_indices=message_indices,
                spawns=spawns,
                background=background,
            )

        try:
            async with self._gate.turn(conversation_id):  # invariant 1
                logger.info("turn %s gate entered (%s)", tid, conversation_id)
                try:
                    # Counted inside the gate, where the store holds every earlier turn (each persists
                    # before releasing it) and not yet this one, so the number is one past what is stored.
                    if self._ui.shows_turn:
                        session = self._book.get(conversation_id)
                        await self._ui.show_turn(1 + len(turn_numbers(session.messages, session.metadata)))
                    if workflow is not None:
                        ctx = self._workflow_context(agent, msg, workflow, conversation_id)
                        runner = workflow.build(ctx)
                        try:
                            if is_rich(runner):
                                result = await runner.run_turn()
                                self._book.record_workflow_metadata(result, conversation_id)
                            else:
                                await self._drive_base_tier(runner, msg, ctx)
                        finally:
                            # Read from the context, not a result: invariant 5.
                            user_index = ctx.user_index
                            # What this finds depends on how the workflow committed. A `/plan` turn on
                            # the shipped `[planning]` defaults executes through `_execute_streaming`,
                            # which keeps the executor's messages, so deliveries record as in a plain
                            # turn; with `result_review` or `show_reasoning` on, `_execute_with_review`
                            # collapses the execution to one user/assistant pair and `[]` is recorded.
                            # Either way the planner's rounds are rolled back (`_make_plan`), so a
                            # message delivered while drafting shows live and in the catch-up record
                            # but is gone on reload.
                            message_indices = resolve_message_indices(agent.model_client.messages, user_index)
                            self._tag_agent_messages(agent, bus, message_indices)
                    else:
                        # Taken inside the gate: it is the lower bound the turn's user message is searched
                        # from, so anything another turn appended first must be behind it.
                        base_len = len(agent.model_client.messages)
                        try:
                            stream = await agent.run(
                                msg.text,
                                stream=True,
                                images=msg.images,
                                thinking=thinking,
                                inbox=ENTRY_SOURCE,
                                run_id=entry_run_id,
                            )
                            await self._ui.send(stream, reply_to=msg)
                        finally:
                            # Resolved after the run, on the cancelled path too (invariant 5).
                            user_index = resolve_user_index(agent.model_client.messages, base_len)
                            message_indices = resolve_message_indices(agent.model_client.messages, user_index)
                            # Before `_persist`, which is what the tag has to reach.
                            self._tag_agent_messages(agent, bus, message_indices)
                            if (opening or background) and user_index >= 0:
                                # Says who wrote it without making it any less a turn (see PROVENANCE_OPENING).
                                tag = PROVENANCE_OPENING_MESSAGE if model_written else PROVENANCE_OPENING
                                tag = PROVENANCE_BACKGROUND if background else tag
                                agent.model_client.messages[user_index].setdefault(PROVENANCE_KEY, tag)
                except asyncio.CancelledError:
                    # `/stop` (or shutdown). Record before the "(stopped)" send (invariant 5), keep the
                    # partial state the agent snapshotted, and return so the daemon keeps serving.
                    stopped = True
                    record()
                    logger.info("turn %s cancelled after %.1fs", tid, time.monotonic() - started)
                    # A stop does not re-submit (invariant 9), so say what went unread. Peek, not
                    # `close`: the `finally` below still has to see those messages.
                    pending = bus.peek_undelivered()
                    notice = "(stopped)" if not pending else "(stopped; your last message was not delivered)"
                    try:
                        await self._ui.send(notice, reply_to=msg)
                    except Exception:
                        pass
                    await self._persist(conversation_id, user_index, token=bubble_token)
                    return False
                except (ModelConnectionError, ModelNotInstalledError) as exc:
                    # before the send: invariant 5
                    record()
                    logger.exception("turn %s connection error after %.1fs", tid, time.monotonic() - started)
                    failure_reason = _describe_unavailable(exc)
                    await self._ui.send(f"The request {failure_reason}", reply_to=msg)
                except ModelRefusalError as exc:
                    # before the send: invariant 5
                    record()
                    # info, not exception: the model answered, so there is no fault to trace.
                    logger.info("turn %s declined by the model after %.1fs", tid, time.monotonic() - started)
                    failure_reason = _describe_refusal(exc, "this request")
                    await self._ui.send(f"The model {failure_reason}", reply_to=msg)
                except Exception as exc:
                    # before the send: invariant 5
                    record()
                    logger.exception("turn %s error after %.1fs", tid, time.monotonic() - started)
                    failure_reason = f"failed: {describe_error(exc)}"
                    await self._ui.send(f"Sorry, the request failed: {describe_error(exc)}", reply_to=msg)
                else:
                    record()
                    logger.info("turn %s done after %.1fs", tid, time.monotonic() - started)
                    succeeded = True
                await self._persist(conversation_id, user_index, token=bubble_token)
        finally:
            current_metrics.reset(metrics_token)
            current_requests.reset(requests_token)
            current_review_context.reset(review_token)
            current_bus.reset(bus_token)
            resubmit, undeliverable = bus.close()
            resubmit = self._owe_results(conversation_id, resubmit)
            if background is not None and user_index < 0 and not succeeded:  # never committed: owed again (14)
                self._owe(conversation_id, background, msg.text or "")
            # Here rather than beside the report, so every ending is recorded; caught so a store error
            # neither replaces a propagating cancellation nor skips the resets below (invariant 10).
            try:
                self._record_undelivered(conversation_id, user_index, undeliverable)
            except Exception:
                logger.warning("A message no run read could not be recorded", exc_info=True)
            subagent_events.reset(collector_token)
            current_turn_spawns.reset(spawns_token)
            current_artifacts.reset(artifacts_token)
            current_approval_log.reset(approvals_token)
            streaming_conversation.reset(token)
            # Normally already done by `_persist`; this covers a turn that raised before reaching it,
            # whose record would otherwise linger and replay a phantom user bubble on the next switch-in.
            self._ui.end_catch_up(conversation_id)
            self._book.unpin(conversation_id)
        await self._notify_if_backgrounded(conversation_id, succeeded=succeeded, failure_reason=failure_reason)
        # Ahead of the re-submit, so the notice reads before the follow-up's output; safe only because
        # the report swallows channel errors, so a failing channel cannot cost the user the turn below.
        await self._report_undeliverable(conversation_id, undeliverable, reply_to=msg)
        if resubmit and not stopped:
            # The user's messages the turn ended before reading (invariant 9).
            followed = await self._resubmit_messages(conversation_id, resubmit, like=msg)
            return succeeded and followed
        return succeeded

    async def _report_undeliverable(
        self, conversation_id: str, messages: list[Message], *, reply_to: Optional[ChannelMessage] = None
    ) -> None:
        """Say that an agent's message reached no run, which is the only fate it can be given.

        An agent's message cannot become a turn (invariant 10), so the user is told; the sender's run has
        ended, so there is nobody else to tell. Sender, selector, and text are all named, since no two of
        them identify the message; the text is capped as the record caps it (:func:`_capped_message_text`).

        **A backgrounded turn raises an alert instead of sending** (invariant 10 says why). ``alert`` rather
        than a log, because ``CLIChannel`` does not mute and prints a card as text, which is why the text names
        the conversation in words. No ``group``: two turns each losing a message are two things to know.

        ``Exception`` is caught and ``CancelledError`` deliberately is not: this await sits ahead of the
        re-submit, so a failing channel must not cost the user their follow-up turn, while a cancellation
        still has to propagate (invariant 9's known window, no wider).
        """
        if not messages:
            return
        lines = "\n".join(
            f"- from {message.sender} to {message.to}: {_capped_message_text(message.text)}" for message in messages
        )
        try:
            if conversation_id == self._book.active_id:
                await self._ui.send(
                    f"(a message this turn's agents sent was not delivered)\n{lines}", reply_to=reply_to
                )
            else:
                title = self._book.get(conversation_id).metadata.get("title") or "a conversation"
                await self._ui.alert(
                    f"In '{title}', a message one of the turn's agents sent was not delivered.\n{lines}",
                    conversation_id=conversation_id,
                )
        except Exception:
            logger.warning("A message no run read could not be reported:\n%s", lines, exc_info=True)

    async def _resubmit_messages(
        self, conversation_id: str, messages: list[Message], *, like: Optional[ChannelMessage] = None
    ) -> bool:
        """Run messages the turn never read as an ordinary follow-up turn on the same conversation, and
        return whether it ended well (see ``reactive``).

        The messages become one turn, so only the first one's front-end bubble carries the turn's
        controls (its token is the turn's), as a replay does for a turn that drew several bubbles; the
        rest keep their mark as belonging inside the turn. Callers always pass at least one message, and
        only the user's: a background result is owed instead (:meth:`_owe_results`).

        ``like`` is the finishing turn's message, used as a template so the follow-up keeps its
        ``sender`` and ``channel``, which a channel may route a reply by and a bus message does not carry
        (see :class:`kokua.core.messaging.Message`). ``images`` is cleared because a mid-turn message is
        text only, and ``metadata`` is replaced so nothing riding the original (a per-turn reasoning
        effort, say) is re-applied unasked. A scheduled firing passes nothing: it was started by a prompt,
        not a message.
        """
        template = like if like is not None else ChannelMessage(text="")
        return await self.reactive(
            replace(
                template,
                text="\n\n".join(message.text for message in messages),
                images=None,
                metadata={"token": messages[0].token},
            ),
            conversation_id=conversation_id,
        )

    def _owe_results(self, conversation_id: str, messages: list[Message]) -> list[Message]:
        """Keep each background result in ``messages`` as owed, and return the user's messages.

        Owed rather than run, on every ending (invariant 14): this runs in the turn's ``finally``, where the task
        may be cancelled, and a cancelled task may not start a turn. Synchronous, so the cancelled path reaches it.
        """
        for message in messages:
            if message.background is not None:
                self._owe(conversation_id, message.background, message.text)
        return [message for message in messages if message.background is None]

    def _owe(self, conversation_id: str, record: dict, text: str) -> None:
        """Keep one outcome record as owed; with no body, the framed ``text`` stands in (worse, but not lost)."""
        if "body" not in record:
            logger.warning("Background result %s arrived with no body.", record.get("handle"))
        try:
            body = record.get("body", text)
            self._book.owe_background(conversation_id, BackgroundOutcome.from_record(conversation_id, record, body))
        except Exception:
            logger.warning("A background result no run read could not be kept for later.", exc_info=True)

    def _workflow_context(self, agent, msg: ChannelMessage, workflow, conversation_id: str) -> WorkflowContext:
        """One turn's context for ``workflow``.

        ``commit_user_message`` is bound here rather than implemented by the workflow because finding
        the committed user message is the core's own subtlety: a first turn seeds the system message
        ahead of it, so its position cannot be assumed from a pre-run length (see ``resolve_user_index``).
        """

        def commit_user_message(base_len: int, text: str) -> None:
            index = resolve_user_index(agent.model_client.messages, base_len)
            ctx.publish_user_index(index)
            if index >= 0:
                agent.model_client.messages[index]["content"] = text

        ctx = WorkflowContext(
            agent=agent,
            ui=self._ui,
            config=self._config,
            # The carrying toolset's own config section, which is why this is keyed by the workflow's
            # name: build_command_map refuses a workflow whose name differs from its toolset's.
            settings=SettingsView(self._config.toolset_settings.get(workflow.name, {})),
            msg=msg,
            state=self.state,
            conversation_id=conversation_id,
            decide=self._decide,
            commit_user_message=commit_user_message,
        )
        return ctx

    async def _drive_base_tier(self, runner, msg: ChannelMessage, ctx: WorkflowContext) -> None:
        """Stream a plain ``AsyncRunner`` into the reply. Not persisted.

        A *self-contained* runner (one that never touches ``ctx.agent``) appends nothing to the agent's
        own transcript, so ``resolve_user_index`` publishes -1 and the reply reaches the channel only;
        reloading the conversation will not show it. A runner that runs ``ctx.agent`` directly appends
        and persists normally. Whether a self-contained exchange should persist is an open product question.

        Nothing here passes ``inbox``, so a base-tier runner gets no mid-turn messages unless it runs
        ``ctx.agent`` itself with ``inbox=ENTRY_SOURCE`` (from ``kokua.core.messaging``).
        """
        base_len = len(ctx.agent.model_client.messages)
        try:
            stream = await runner.run(msg.text, stream=True, images=msg.images)
            await self._ui.send(stream, reply_to=msg)
        finally:
            ctx.publish_user_index(resolve_user_index(ctx.agent.model_client.messages, base_len))

    @staticmethod
    def _tag_agent_messages(agent, bus: MessageBus, message_indices: list[int]) -> None:
        """Mark the mid-turn messages that came from an agent, so none of them wears the user's role.

        AIMU appends a delivery as a plain ``user`` message with no provenance (its loop tags only the
        nudges it composes), so this is the only place a worker's note can be told from the user's words.
        It writes onto the message dicts ``_persist`` snapshots, so it must run before that: wherever a
        turn resolves its indices, not in the outer ``finally`` that closes the bus after the store write.

        **A delivery is paired with the message it became by position**, since each non-empty entry
        drain appends exactly one message and ``message_indices`` lists them in order. The counts can
        disagree on the ``/plan`` path, whose planner rounds are rolled back (``workflows/planning``),
        leaving more deliveries than indices and every pair off by one. The fallback must only
        under-tag, never tag an index no delivery produced: with deliveries to spare it tags every index
        only if the whole turn's deliveries were agent-only; with fewer deliveries than indices, some
        index came from no delivery, so nothing is tagged.

        ``tag_for_delivery`` decides each answer; see it for why under-tagging is the safe direction.
        An untagged gap is still covered on both sides: :func:`kokua.core.messaging._for_model` protects
        the model reading the turn live, and :meth:`kokua.core.messaging.MessageBus.is_mixed_delivery`
        writes :data:`kokua.core.messages.PROVENANCE_MIXED` so an export or a search does not count an
        agent's words as the user's.
        """
        deliveries = bus.entry_deliveries()
        if len(deliveries) < len(message_indices):
            # Some index came from no delivery, so no answer can be broadcast safely.
            deliveries = []
        elif len(deliveries) > len(message_indices):
            whole_turn = [message for delivery in deliveries for message in delivery]
            deliveries = [whole_turn] * len(message_indices)
        messages = agent.model_client.messages
        for index, delivery in zip(message_indices, deliveries):
            tag = bus.tag_for_delivery(delivery)
            if tag is not None:
                messages[index][PROVENANCE_KEY] = tag
            elif bus.is_mixed_delivery(delivery):
                messages[index][PROVENANCE_KEY] = PROVENANCE_MIXED

    def _record_provenance(
        self,
        conversation_id: str,
        user_index: int,
        failure: Optional[str] = None,
        *,
        thinking: Optional[Union[bool, str]],
        workflow: Optional[str],
        metrics: Optional[TurnMetrics],
        requests: Optional[TurnRequests],
        started: Optional[float],
        message_indices: list[int],
        spawns: Optional[TurnSpawns],
        background: Optional[dict],
    ) -> None:
        """Persist what produced this turn: whatever its spawns reported, the model that answered, the
        reasoning effort it ran at, why it stopped early if it did, and what it cost. Synchronous, so it
        also runs on the cancelled path where an await could be cut short.

        Every keyword-only argument is required with no default, because a caller that omitted one would
        record a plausible falsehood nothing downstream could detect:

        - ``thinking``: what the turn *did* run at, which a per-turn request can make differ from the
          config. Each caller resolves it once and hands the same value to the run and to this record.
        - ``metrics`` and ``started``: the turn's sink and start rather than a finished record, so
          wall-clock time is measured at recording and a failed turn reports what it cost until it stopped.
        - ``requests``: drained here alongside ``metrics``; omitted, the turn would show no calls.
        - ``message_indices``: where the user's mid-turn messages landed (see ``resolve_message_indices``).
        - ``workflow``: the command word that ran the turn, or None; omitted, a retry of a ``/plan`` turn
          would silently run without its workflow.
        - ``spawns`` and ``background``: the turn's ``TurnSpawns`` and a completion turn's outcome record (None
          on the unattended path); omitted, a late worker's card or a result's label would be lost.
        """
        if spawns is not None:
            # Before the events are read: a worker finishing from here on merges at this index (invariant 13).
            spawns.user_index, spawns.recorded = user_index, True
        usage = None
        if metrics is not None and started is not None:
            usage = metrics.record(wall_seconds=time.monotonic() - started)
        sink = current_artifacts.get()
        approvals = current_approval_log.get()
        self._book.record_turn_provenance(
            subagent_events.get() or [],
            self._answering_model(conversation_id),
            user_index,
            conversation_id,
            thinking=thinking,
            workflow=workflow,
            failure=failure,
            usage=usage,
            messages=message_indices,
            requests=requests.record() if requests is not None else None,
            toolsets=self._call_toolsets(conversation_id, user_index),
            artifacts=sink.items if sink is not None else None,
            approvals=approvals.decisions if approvals is not None else None,
            background=background,
        )

    def _artifact_sink(self, conversation_id: str) -> ArtifactSink:
        """A turn's sink, placing each artifact by the conversation's newest assistant message.

        The agent is looked up when an artifact arrives rather than captured here, because the
        unattended path sets the sink before it fetches the agent, so there is none to capture yet. The
        turn pins its conversation (invariant 2), so the agent found then is the one running the turn.
        """
        return ArtifactSink(
            self._ui,
            position=lambda: last_assistant_index(self._book.agent_for(conversation_id).model_client.messages),
        )

    def _call_toolsets(self, conversation_id: str, user_index: int) -> dict[str, str]:
        """The toolset behind each of this turn's tool calls, by call id, for a reload or an export to
        show as ``toolset.tool``.

        Resolved now, while the registry still holds the tools the turn ran with, because asking again
        on reload would answer for whatever is installed by then: a removed MCP server would turn its
        calls bare, and a renamed toolset would claim calls it never served. Only the entry agent's own
        calls are here; a worker's ride its card's entries (``SubagentReporter``). A call no toolset
        recorded is left out rather than stored as a guess.
        """
        if user_index < 0:
            return {}
        toolsets: dict[str, str] = {}
        for message in self._book.agent_for(conversation_id).model_client.messages[user_index:]:
            for call in message.get("tool_calls") or []:
                toolset = self._toolset_of(self._config.entry_agent, call.get("function", {}).get("name") or "")
                if toolset and call.get("id"):
                    toolsets[call["id"]] = toolset
        return toolsets

    def _record_undelivered(self, conversation_id: str, user_index: int, messages: list[Message]) -> None:
        """Persist what one of this turn's own agents sent and no reader took, so a reload still shows it.

        Separate from :meth:`_record_provenance` because ``messages`` is ``MessageBus.close()``'s second
        list, which exists only in the turn's ``finally``, after provenance is recorded. Converted to plain
        dicts so ``core/conversations.py`` need not import ``core.messaging``, with the text capped
        (:func:`_capped_message_text`) because the words are a model's and the record is durable.
        """
        self._book.record_undelivered(
            conversation_id,
            user_index,
            [
                {"sender": message.sender, "to": message.to, "text": _capped_message_text(message.text)}
                for message in messages
            ],
        )

    def _answering_model(self, conversation_id: str) -> str:
        """The model behind this conversation's agent, as a string for the stored record.

        ``conversation_id`` is unused: every conversation's agent is the entry agent, but a caller should
        not have to know that to ask.
        """
        return model_label(self._config, self._config.entry_agent)

    async def _notify_if_backgrounded(self, conversation_id: str, *, succeeded: bool, failure_reason: str) -> None:
        """The user switched away before this turn finished: tell them, since its reply went out muted.

        A cancelled turn returns before this point, so it never notifies. On failure the reason rides along,
        because the muted error message is not persisted and so is not visible on switching back in.
        """
        if conversation_id == self._book.active_id:
            return
        title = self._book.get(conversation_id).metadata.get("title") or "a conversation"
        if succeeded:
            await self._ui.notify(f"Reply ready in '{title}'.", conversation_id=conversation_id)
        else:
            await self._ui.notify(f"A reply in '{title}' {failure_reason}.", conversation_id=conversation_id)

    # --- proactive ------------------------------------------------------------------------------

    async def proactive(
        self,
        prompt: str,
        *,
        task_name: Optional[str] = None,
        task_id: Optional[str] = None,
        max_conversations: int = 0,
    ) -> FiringResult:
        """Run an unattended turn with ``prompt``, surface the result, and report how it ended.

        The substrate for scheduled tasks: the scheduler fires this with the task's instruction. The
        firing runs in a conversation minted for it and stamped with ``task_id``, so a front end can
        group a task's runs under it and retention knows which conversations the task owns. A channel
        with no conversation list has nowhere to put such a conversation, so there the run falls back
        to the one being viewed and stamps nothing: that conversation belongs to the user.

        ``max_conversations`` is how many of this task's conversations survive the firing, ``0``
        meaning unlimited. Pruning happens whether or not the run succeeded, and whether or not it was
        stopped (see :meth:`_prune_task_conversations`).

        A stop (invariant 7) withholds the announce, since there is no output to send the user to; the
        prune and the refreshed list happen as for a run that finished.
        """
        spec = self._resolve_target(prompt, task_name, task_id)
        report: Optional[str] = None
        outcome = RunOutcome.FAILED
        finished_at: Optional[datetime] = None
        try:
            stopped, finished_at = await self._run_unattended(prompt, spec)
        except (ModelConnectionError, ModelNotInstalledError) as exc:  # invariant 6
            logger.exception("proactive turn connection error")
            report = f"A scheduled task {_describe_unavailable(exc)}"
        except ModelRefusalError as exc:  # invariant 6
            logger.info("proactive turn declined by the model")
            report = f"The model {_describe_refusal(exc, 'a scheduled task')}"
        except Exception as exc:  # invariant 6
            logger.exception("proactive turn error")
            report = f"A scheduled task failed: {describe_error(exc)}"
        else:
            outcome = RunOutcome.STOPPED if stopped else RunOutcome.COMPLETED
            report = None if stopped else spec.announce
        result = FiringResult(
            outcome,
            # The fallback ran in the user's own conversation, which a task's history must not claim.
            spec.conversation_id if spec.prunes_for_task else None,
            finished_at or datetime.now().astimezone(),  # a failure raised past the run's own stamp
        )
        await self._prune_task_conversations(spec, max_conversations)
        # Every path clears the running marker the run put on its conversation when it started.
        await self._push_conversations()
        if report:
            await self._report(report, spec)
        return result

    async def _prune_task_conversations(self, spec: ProactiveTarget, cap: int) -> None:
        """Keep the firing task's newest ``cap`` conversations and delete the rest, once this run is done.

        Runs on every path, so a task that always fails still cannot pile up conversations, and always
        *after* ``_run_unattended`` returns, because the delete takes its own ``gate.turn`` and the
        firing's own conversation is a candidate: inside the hold it would wait on a lock this task owns
        (invariant 1).

        Eviction order is failed runs before successful ones, then oldest first, so at a cap of 1 a
        failure never displaces the last good report, while a success still replaces the previous run.

        Failures are swallowed the way the run's own are (invariant 6): the user may have deleted a
        run themselves between firings, and a task must not stop firing over a conversation nobody has.
        """
        if not spec.prunes_for_task or cap <= 0:
            return
        owned = self._book.sessions_for_task(spec.prunes_for_task)  # oldest first
        owned.sort(key=_holds_no_report, reverse=True)  # stable, so oldest-first survives within each group
        for session in owned[: max(0, len(owned) - cap)]:
            try:
                await self._delete_conversation(session.key)
            except Exception:
                logger.warning("Could not prune a conversation a scheduled task replaced", exc_info=True)

    def _resolve_target(
        self,
        prompt: str,
        task_name: Optional[str],
        task_id: Optional[str] = None,
    ) -> ProactiveTarget:
        """Mint the conversation this firing runs in, or fall back to the viewed one.

        The fallback is for a channel that pushes no conversation list: it can announce a new
        conversation only with a sentence, and a firing given its own would print into whatever the user
        is reading anyway. Giving the terminal its own firing conversation is more than flipping the flag
        (``/stop`` reaches only the viewed conversation, and a firing's frames are not muted there); see
        GitHub issue #9.
        """
        if not self._ui.supports_conversations:
            return ProactiveTarget(conversation_id=self._book.active_id, echo_reply=True, task_id=task_id)

        title = task_name or derive_title([{"role": "user", "content": prompt}]) or "Scheduled task"
        session = self._book.new_session(title=title, task_id=task_id)
        title = session.metadata.get("title") or "Scheduled task"
        return ProactiveTarget(
            conversation_id=session.key,
            echo_reply=False,
            announce=f"Scheduled task '{title}' finished; open the '{title}' conversation to review.",
            prunes_for_task=task_id,
            task_id=task_id,
        )

    async def _run_unattended(self, prompt: str, spec: ProactiveTarget) -> tuple[bool, datetime]:
        """Run one unattended turn, returning whether it was stopped instead of allowed to finish, and when
        it ended.

        The body runs in a child task, which is what a stop cancels, so the scheduler job survives and
        re-arms (invariant 7). The end is stamped before any follow-up turn runs a message the firing
        never read, since that turn is the user's, not the task's.
        """
        conversation_id = spec.conversation_id
        token = streaming_conversation.set(conversation_id)  # invariant 3
        collector_token = subagent_events.set([])
        artifacts_token = current_artifacts.set(self._artifact_sink(conversation_id))
        approvals_token = current_approval_log.set(ApprovalLog())
        proactive_token = proactive_turn.set(True)  # gated tools auto-deny for the whole run
        # Reset with the rest below, so a follow-up turn is not mistaken for the task's own.
        task_token = current_task.set(spec.task_id) if spec.task_id is not None else None
        # Opened here rather than in the body, so the child task inherits it and `close` is reached outside
        # the gate hold (invariant 9). No review context: invariant 8.
        bus = MessageBus()
        bus_token = current_bus.set(bus)
        self._book.pin(conversation_id)  # invariant 2
        published_index = _PublishedIndex()
        stopped = False
        try:
            async with self._gate.turn(conversation_id):  # invariant 1: the firing's only hold
                handle = RunHandle.start(self._unattended_body(prompt, spec, bus=bus, index=published_index))
                # Tracked inside the gate (invariant 7), before the first await so the entry exists by the
                # child's first statement. The bus rides the entry, so unlike a reactive turn there is no
                # window in which a live entry has no bus.
                self._tracker.add(
                    conversation_id,
                    TurnInfo(
                        handle=handle,
                        started=time.monotonic(),
                        preview=prompt[:120],
                        task_id=spec.task_id,
                        bus=bus,
                    ),
                )
                try:
                    await handle.result()
                except asyncio.CancelledError:
                    # A stop (the child was cancelled) or a shutdown (this task was); see invariant 7.
                    if asyncio.current_task().cancelling():
                        handle.cancel()  # already cascaded, except if we were cancelled outside the await
                        raise
                    logger.info("scheduled firing in %s was stopped", conversation_id)
                    stopped = True
                finally:
                    self._tracker.remove_if(conversation_id, handle)
        finally:
            # Ahead of `end_catch_up`, which calls into the channel: a front end raising there must not
            # leave the bus open, routing later messages into a finished turn.
            current_bus.reset(bus_token)
            resubmit, undeliverable = bus.close()
            resubmit = self._owe_results(conversation_id, resubmit)
            # The only place all three endings reach; caught for the same reasons (invariant 10).
            try:
                self._record_undelivered(conversation_id, published_index.value, undeliverable)
            except Exception:
                logger.warning("A message no run read could not be recorded", exc_info=True)
            self._book.unpin(conversation_id)
            # Normally already done by `_persist`; this covers a run that raised before reaching it.
            self._ui.end_catch_up(conversation_id)
            proactive_turn.reset(proactive_token)
            if task_token is not None:
                current_task.reset(task_token)
            subagent_events.reset(collector_token)
            current_artifacts.reset(artifacts_token)
            current_approval_log.reset(approvals_token)
            streaming_conversation.reset(token)
        finished_at = datetime.now().astimezone()
        if stopped:
            return True, finished_at
        # Reached only by a firing that finished (a failure raises past); see invariant 10 for where the
        # report goes.
        await self._report_undeliverable(conversation_id, undeliverable)
        if resubmit:
            # Invariant 9; a failed firing never gets here, so its leftovers are lost.
            try:
                await self._resubmit_messages(conversation_id, resubmit)
            except Exception:
                # Not allowed out, where it would read as the firing failing and suppress the announce.
                # `reactive` reports what it catches, so this is only what escaped it (invariant 6).
                logger.warning("A message a scheduled firing never read could not be run", exc_info=True)
        return False, finished_at

    async def _unattended_body(
        self, prompt: str, spec: ProactiveTarget, *, bus: MessageBus, index: _PublishedIndex
    ) -> None:
        """One unattended turn, inside its caller's gate hold. See the module's concurrency invariants.

        Ends cancelled when it was stopped, having first recorded and persisted as much of the turn as it
        got; ``_run_unattended`` turns that back into an ordinary return.

        ``bus`` is passed rather than read from ``current_bus``: the contextvar is for tool calls deep in
        the run, and a parameter leaves no absent case to guard. ``index`` receives this turn's user-message
        index as soon as it is resolved (see :class:`_PublishedIndex`).
        """
        conversation_id = spec.conversation_id
        started = time.monotonic()
        # Opened here rather than by the caller (invariant 3).
        metrics = TurnMetrics()
        metrics_token = current_metrics.set(metrics)
        entry_run_id = _new_run_id(self._config.entry_agent)
        requests = TurnRequests(
            payloads_path=self._config.payloads_path,
            capture=self._config.capture_requests,
            notify=self._notify_request,
            entry_run_id=entry_run_id,
        )
        requests_token = current_requests.set(requests)
        try:
            # Pushed at the start, marked as running, so the task panel can offer Stop against it.
            await self._push_conversations()
            # Opened inside the gate (invariant 3), so a switch-in sees the muted work so far and a
            # spawn's later `append` frames have a card to update.
            self._ui.begin_catch_up(conversation_id, prompt)
            agent = self._book.agent_for(conversation_id)
            # As in `reactive`.
            agent.model_client.events = record_event
            agent.events = record_event
            # The agent doesn't reset on run (the system prompt lives on the client), so the
            # pre-run length is a stable start index for the exchange.
            start = len(agent.model_client.messages)
            # The error is held, not propagated, so the record and the snapshot below run on every path
            # (invariant 5); the client appends the prompt before sending, so even a firing that got no
            # answer leaves it on the transcript. Re-raised afterwards so `proactive` logs and reports
            # it. Not a `finally`: a store failure raised from `_persist` there would replace this error.
            error: Optional[BaseException] = None
            failure: Optional[str] = None
            stopped = False
            try:
                # `ENTRY_SOURCE`: the conversation's own cursor (invariant 9).
                if spec.echo_reply:
                    # The terminal: nothing is muted where its user is reading, so a streamed loop would
                    # print over whatever they are doing. The reply alone.
                    reply = await agent.run(prompt, inbox=ENTRY_SOURCE, run_id=entry_run_id)
                    await self._ui.send(reply)
                else:
                    # Streamed like a reactive turn: muted while nobody views it, folded into the
                    # catch-up record, and live for a user who switches in.
                    stream = await agent.run(prompt, stream=True, inbox=ENTRY_SOURCE, run_id=entry_run_id)
                    await self._ui.send(stream)
            except asyncio.CancelledError:
                # Stopped: recorded and snapshotted like a failure, re-raised below.
                stopped, failure = True, "stopped"
            except (ModelConnectionError, ModelNotInstalledError) as exc:
                error, failure = exc, _describe_unavailable(exc)
            except ModelRefusalError as exc:
                error, failure = exc, _describe_refusal(exc, "this request")
            except Exception as exc:
                error, failure = exc, f"failed: {describe_error(exc)}"
            # An agent's message to the firing must not read as a turn somebody took, which is what
            # `is_user_turn` makes of a proactive tag. The agent tag assigns where the echo tag only
            # defaults, so it wins in either order; it goes first as the more specific claim.
            proactive_index = resolve_user_index(agent.model_client.messages, start)
            # Published ahead of every ending below (see :class:`_PublishedIndex`).
            index.value = proactive_index
            message_indices = resolve_message_indices(agent.model_client.messages, proactive_index)
            self._tag_agent_messages(agent, bus, message_indices)
            if spec.echo_reply:
                self._tag_echoed_firing(agent.model_client.messages, start, proactive_index)
            # The reason is recorded here because `_report`'s alert does not land in this conversation.
            # Before the persist (invariant 5).
            self._record_provenance(
                conversation_id,
                proactive_index,
                failure=failure,
                # No user message, so no per-turn request: the configured effort is what it ran at.
                thinking=self._config.thinking_for(self._config.entry_agent),
                workflow=None,
                metrics=metrics,
                requests=requests,
                started=started,
                message_indices=message_indices,
                spawns=None,
                background=None,
            )
            await self._persist(conversation_id, proactive_index)
            if (stopped or error is not None) and not spec.echo_reply:
                # The stream broke off before its terminator, so close it or a viewing page keeps its
                # working indicator up. The outcome itself is `_report`'s alert.
                try:
                    await self._ui.finish_stream()
                except Exception:
                    pass
            if stopped:
                if spec.echo_reply:  # the user is watching this conversation, as the CLI's one user is
                    try:
                        await self._ui.send("(stopped)")
                    except Exception:
                        pass
                raise asyncio.CancelledError
            if error is not None:
                raise error
        finally:
            current_metrics.reset(metrics_token)
            current_requests.reset(requests_token)

    @staticmethod
    def _tag_echoed_firing(messages: list[dict], start: int, prompt_index: int) -> None:
        """Mark the two messages of a firing that landed in the conversation the user is reading.

        Only the echoing path calls this. A firing in its own conversation needs no message tags: the
        conversation's metadata carries the task id, which is the true granularity. Where the firing runs
        in the conversation the user is reading, the prompt nobody typed and the reply echoed back are the
        only record that anything arrived on its own.

        Two messages, not every one the run appended: AIMU's contract is that ordinary assistant turns
        carry no provenance, so tagging every round would replay a dozen-round task as a dozen proactive
        messages.

        ``setdefault``, not assignment: the agent loop's own tags on turns it injects (``continuation``,
        ``final_answer``) are how a transcript tells a nudge from the user's words, and overwriting them
        would replay every nudge as a user bubble.
        """
        appended = messages[start:]
        prompt = messages[prompt_index] if 0 <= prompt_index < len(messages) else None
        # A firing that failed or was stopped mid-loop ends on a tool result: nothing was echoed.
        push = appended[-1] if appended and appended[-1].get("role") == "assistant" else None
        for message in (prompt, push):
            if message is not None:
                message.setdefault(PROVENANCE_KEY, PROVENANCE_PROACTIVE)

    async def _report(self, text: str, spec: ProactiveTarget) -> None:
        """Raise an unattended run's own status line as an alert, tolerating a channel that cannot
        take it.

        An alert rather than a bubble, since the run happened outside whatever the user is reading. The
        card links to the run's conversation but is grouped by task, because every firing mints a fresh
        conversation and grouping by that would leave a card per firing for a task that runs all night.

        Nobody is awaiting this turn, so a failed notification must not become the error that takes
        down the scheduler job (invariant 6).
        """
        try:
            await self._ui.alert(text, conversation_id=spec.conversation_id, group=spec.task_id)
        except Exception:
            logger.warning("A scheduled task ran; its notification could not be delivered", exc_info=True)

    async def _persist(self, conversation_id: str, user_index: int, *, token: Optional[str] = None) -> None:
        """Snapshot the turn onto its session, refreshing the sidebar if a title was just derived, and
        publish where the turn starts so a front end can offer an action on it.

        The publication comes after the write and reads the *stored* transcript through ``saved_turn``,
        so a front end is never offered a turn the store does not hold, nor an index naming no user turn
        there (a firing whose only user-role message was a loop injection, or a turn that committed none).

        ``token`` tells the front end which message it drew this turn was made of; None for a firing,
        which is nobody's typed message.
        """
        # A turn that ended during tool dispatch leaves calls with no results, which no provider accepts,
        # so every later message would fail. Answers are appended, so no stored metadata index moves.
        stranded = answer_stranded_tool_calls(self._book.agent_for(conversation_id).model_client.messages)
        if stranded:
            logger.warning(
                "conversation %s ended with %d tool call(s) pending (%s); recorded as unanswered",
                conversation_id,
                len(stranded),
                ", ".join(stranded),
            )
        title_derived = self._book.persist(conversation_id)
        # Between the write and the next await (invariant 3), so a switch-in cannot replay the turn twice.
        self._ui.end_catch_up(conversation_id)
        if title_derived:
            await self._push_conversations()
            # The derived title shows now; the generated one replaces it, with its own push, later.
            self._spawn_title(conversation_id)
        if self._ui.shows_saved_turn:
            branchable, turn = self._book.saved_turn(conversation_id, user_index)
            if branchable:
                await self._ui.turn_saved(conversation_id, user_index, token=token, turn=turn)
