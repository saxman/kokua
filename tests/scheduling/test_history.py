import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from kokua.scheduling.history import (
    RUNS_KEPT,
    RunOutcome,
    TaskRun,
    append_run,
    load_runs,
    remove_runs,
    rename_runs,
    retain_runs,
)


def make_run(hour=7, day=16, **overrides):
    started = datetime(2026, 12, day, hour, 0, tzinfo=timezone.utc)
    fields = dict(
        started_at=started,
        finished_at=started + timedelta(minutes=5),
        outcome=RunOutcome.COMPLETED,
        manual=False,
        conversation_id="abc",
    )
    return TaskRun(**{**fields, **overrides})


def test_append_then_load_round_trips_a_run(tmp_path):
    path = tmp_path / "runs.json"
    zone = timezone(timedelta(hours=-8))
    started = datetime(2026, 12, 16, 7, 0, tzinfo=zone)
    run = make_run(started_at=started, finished_at=started + timedelta(minutes=3), manual=True, conversation_id=None)
    append_run(path, "brief", run)
    [loaded] = load_runs(path, "brief")
    assert loaded == run
    assert loaded.started_at.utcoffset() == timedelta(hours=-8)


def test_runs_are_newest_start_first_even_when_appended_out_of_order(tmp_path):
    path = tmp_path / "runs.json"
    append_run(path, "t", make_run(hour=8))
    append_run(path, "t", make_run(hour=7))
    assert [r.started_at.hour for r in load_runs(path, "t")] == [8, 7]


def test_append_keeps_only_runs_kept(tmp_path):
    path = tmp_path / "runs.json"
    for day in range(1, RUNS_KEPT + 4):
        append_run(path, "t", make_run(day=day))
    days = [r.started_at.day for r in load_runs(path, "t")]
    assert len(days) == RUNS_KEPT
    assert min(days) == 4


def test_a_name_with_quotes_and_non_ascii_round_trips(tmp_path):
    path = tmp_path / "runs.json"
    name = 'brief "café" ☕'
    append_run(path, name, make_run())
    assert len(load_runs(path, name)) == 1


def test_rename_moves_runs_and_remove_deletes_them(tmp_path):
    path = tmp_path / "runs.json"
    append_run(path, "old", make_run())
    rename_runs(path, "old", "new")
    assert load_runs(path, "old") == []
    assert len(load_runs(path, "new")) == 1
    remove_runs(path, "new")
    assert load_runs(path, "new") == []


def test_retain_drops_tasks_not_named(tmp_path):
    path = tmp_path / "runs.json"
    append_run(path, "a", make_run())
    append_run(path, "b", make_run())
    retain_runs(path, {"a"})
    assert load_runs(path, "b") == []
    assert len(load_runs(path, "a")) == 1


def test_a_missing_file_reads_empty_and_mutators_are_no_ops(tmp_path):
    path = tmp_path / "runs.json"
    assert load_runs(path, "t") == []
    rename_runs(path, "a", "b")
    remove_runs(path, "a")
    retain_runs(path, {"a"})
    assert not path.exists()


def test_a_malformed_file_reads_empty_and_the_next_append_replaces_it(tmp_path, caplog):
    path = tmp_path / "runs.json"
    path.write_text("{not json")
    with caplog.at_level(logging.WARNING):
        assert load_runs(path, "t") == []
    assert caplog.records
    run = make_run()
    append_run(path, "t", run)
    assert list(json.loads(path.read_text())) == ["t"]
    assert load_runs(path, "t") == [run]


def test_concurrent_appends_for_different_tasks_all_survive(tmp_path):
    path = tmp_path / "runs.json"
    names = [f"task{i}" for i in range(40)]
    barrier = threading.Barrier(len(names))

    def record(name):
        barrier.wait()
        append_run(path, name, make_run())

    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        list(pool.map(record, names))
    assert all(len(load_runs(path, name)) == 1 for name in names)


def test_a_naive_timestamp_is_a_malformed_entry_and_the_next_append_replaces_it(tmp_path, caplog):
    """A hand-edited entry without an offset cannot be ordered against an aware one, so sorting would raise
    outside every handler. It is read as malformed instead, which history already survives."""
    path = tmp_path / "runs.json"
    naive = {
        "started_at": "2026-12-16T07:00:00",
        "finished_at": "2026-12-16T07:05:00",
        "outcome": "completed",
        "manual": False,
        "conversation_id": None,
    }
    aware = {**naive, "started_at": "2026-12-16T06:00:00+00:00", "finished_at": "2026-12-16T06:05:00+00:00"}
    path.write_text(json.dumps({"t": [naive, aware]}))
    with caplog.at_level(logging.WARNING):
        assert load_runs(path, "t") == []
    assert caplog.records
    run = make_run()
    append_run(path, "t", run)
    assert load_runs(path, "t") == [run]
