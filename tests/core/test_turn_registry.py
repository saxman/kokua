"""Unit tests for TurnTracker: per-conversation in-flight turn bookkeeping."""

from __future__ import annotations

from types import SimpleNamespace

from kokua.core.turn_registry import TurnInfo, TurnTracker


def _handle(done=False):
    return SimpleNamespace(done=done, cancel=lambda: True)


def test_add_get_and_running():
    tracker = TurnTracker()
    info = TurnInfo(handle=_handle(), started=1.0, preview="hi")
    tracker.add("c1", info)
    assert tracker.get("c1") is info
    assert tracker.running("c1") is True
    assert tracker.get("other") is None
    assert tracker.running("other") is False


def test_running_false_when_handle_done():
    tracker = TurnTracker()
    tracker.add("c1", TurnInfo(handle=_handle(done=True), started=1.0, preview="x"))
    assert tracker.running("c1") is False


def test_running_still_reports_a_turn_whose_entry_a_later_one_replaced():
    """A displaced turn is still running, and a caller about to mutate the conversation must be told so.

    Reading the one-per-conversation entry answers False here, because the newer turn owns the entry and
    its own done-callback clears it. A destructive edit that trusted that answer would pass its refusal
    check and then park on the gate behind the turn still running.
    """
    tracker = TurnTracker()
    first = TurnInfo(handle=_handle(), started=1.0, preview="first")
    second = TurnInfo(handle=_handle(), started=2.0, preview="second")

    tracker.add("c1", first)
    tracker.add("c1", second)
    tracker.remove_if("c1", second.handle)  # the newer turn finishes first, taking the entry with it

    assert tracker.get("c1") is None
    assert tracker.running("c1") is True

    tracker.remove_if("c1", first.handle)
    assert tracker.running("c1") is False


def test_all_reports_every_tracked_conversation():
    tracker = TurnTracker()
    tracker.add("c1", TurnInfo(handle=_handle(), started=1.0, preview="a"))
    tracker.add("c2", TurnInfo(handle=_handle(), started=2.0, preview="b"))
    assert {cid for cid, _ in tracker.all()} == {"c1", "c2"}


def test_remove_if_only_removes_matching_handle():
    """A finished turn's callback must clear only its own entry, never a newer turn's for the same
    conversation (a first turn's done-callback removing a second turn's entry)."""
    tracker = TurnTracker()
    first = TurnInfo(handle=_handle(done=True), started=1.0, preview="first")
    second = TurnInfo(handle=_handle(), started=2.0, preview="second")

    tracker.add("c1", first)
    # A second turn replaced the entry (as add() overwrites). The first turn's stale callback fires:
    tracker.add("c1", second)
    tracker.remove_if("c1", first.handle)
    assert tracker.get("c1") is second  # the newer entry survives

    # The matching handle removes its own entry.
    tracker.remove_if("c1", second.handle)
    assert tracker.get("c1") is None

    tracker.remove_if("missing", first.handle)  # no entry -> no error


def test_for_task_reports_only_the_running_firings_of_that_task():
    """Stopping a task's runs starts here: a task can have more than one firing in flight (a run-now
    alongside an armed one), and a finished entry must not be offered up for cancellation."""
    tracker = TurnTracker()
    tracker.add("c1", TurnInfo(handle=_handle(), started=1.0, preview="a", task_id="t1"))
    tracker.add("c2", TurnInfo(handle=_handle(), started=2.0, preview="b", task_id="t1"))
    tracker.add("c3", TurnInfo(handle=_handle(), started=3.0, preview="c", task_id="t2"))
    tracker.add("c4", TurnInfo(handle=_handle(done=True), started=4.0, preview="d", task_id="t1"))
    tracker.add("c5", TurnInfo(handle=_handle(), started=5.0, preview="e"))  # a reactive turn

    assert {cid for cid, _ in tracker.for_task("t1")} == {"c1", "c2"}
    assert {cid for cid, _ in tracker.for_task("t2")} == {"c3"}
    assert tracker.for_task("nope") == []


def test_live_keeps_a_turn_whose_entry_a_later_one_replaced():
    """Replacing a conversation's entry does not end the turn it replaced, so the entries are not the
    list of turns still running. Shutdown needs that list: it closes the session store, and a turn still
    running when it does dies part way through the record it makes on its way down."""
    tracker = TurnTracker()
    first = _handle()
    second = _handle()

    tracker.add("c1", TurnInfo(handle=first, started=1.0, preview="first"))
    tracker.add("c1", TurnInfo(handle=second, started=2.0, preview="second"))

    assert tracker.get("c1").handle is second
    assert tracker.live() == [first, second]


def test_live_drops_a_displaced_turn_once_it_finishes():
    """The displaced handle no longer matches its conversation's entry, so its own done-callback is the
    only thing that can clear it. If it did not, shutdown would wait on a turn that already ended."""
    tracker = TurnTracker()
    first = _handle()
    second = _handle()
    tracker.add("c1", TurnInfo(handle=first, started=1.0, preview="first"))
    tracker.add("c1", TurnInfo(handle=second, started=2.0, preview="second"))

    tracker.remove_if("c1", first)

    assert tracker.live() == [second]
    assert tracker.get("c1").handle is second, "clearing a displaced turn must not evict the live entry"


def test_live_on_names_every_running_turn_of_one_conversation_displaced_ones_included():
    tracker = TurnTracker()
    first, second, elsewhere = _handle(), _handle(), _handle()
    tracker.add("c1", TurnInfo(handle=first, started=1.0, preview="first"))
    tracker.add("c2", TurnInfo(handle=elsewhere, started=1.5, preview="elsewhere"))
    tracker.add("c1", TurnInfo(handle=second, started=2.0, preview="second"))
    tracker.add("c1", TurnInfo(handle=_handle(done=True), started=3.0, preview="finished"))

    assert tracker.live_on("c1") == [first, second]


def test_live_omits_a_turn_that_has_already_finished():
    tracker = TurnTracker()
    tracker.add("c1", TurnInfo(handle=_handle(done=True), started=1.0, preview="done"))

    assert tracker.live() == []


def test_attach_bus_puts_the_bus_on_the_conversations_entry():
    tracker = TurnTracker()
    info = TurnInfo(handle=_handle(), started=1.0, preview="hi")
    tracker.add("c1", info)

    bus = object()
    tracker.attach_bus("c1", bus)

    assert info.bus is bus
    tracker.attach_bus("missing", bus)  # no entry -> no error


def test_a_burst_of_two_turns_leaves_the_newer_turns_bus_on_the_entry():
    """Two messages already queued are submitted in one loop step, then step in creation order.

    ``Queue.get`` on a non-empty queue does not suspend and the submit block takes no ``await``
    between starting a turn and adding its entry, so both ``add`` calls land before either body's
    first statement; ``RunHandle.start`` defers those bodies, which then run oldest first. So the
    older turn publishes into the *newer* turn's entry. A "only if the entry has no bus yet"
    guard would accept that write and refuse the newer turn's, leaving a closed bus on the entry
    routing reads and leaving the turn actually running with nowhere for a message to land. Last
    write wins instead.
    """
    tracker = TurnTracker()
    older = TurnInfo(handle=_handle(), started=1.0, preview="first")
    newer = TurnInfo(handle=_handle(), started=2.0, preview="second")
    tracker.add("c1", older)
    tracker.add("c1", newer)

    older_bus, newer_bus = object(), object()
    tracker.attach_bus("c1", older_bus)
    tracker.attach_bus("c1", newer_bus)

    assert tracker.get("c1").bus is newer_bus


def test_a_displaced_turns_entry_keeps_its_own_bus():
    """The flip side of last-write-wins: ``add`` carries no bus over, so the older turn's own
    entry (still in ``live()`` until its callback fires) is unaffected by the newer turn's write."""
    tracker = TurnTracker()
    older = TurnInfo(handle=_handle(), started=1.0, preview="first")
    tracker.add("c1", older)
    older_bus = object()
    tracker.attach_bus("c1", older_bus)

    newer = TurnInfo(handle=_handle(), started=2.0, preview="second")
    tracker.add("c1", newer)

    assert newer.bus is None
    assert older.bus is older_bus
