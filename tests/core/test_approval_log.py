"""A turn's approval decisions, kept per tool call id so replay can put each beside its call."""

from __future__ import annotations

from datetime import datetime

from kokua.core.approval_log import ApprovalLog, current_approval_log


def test_a_decision_without_a_call_id_is_not_recorded(caplog):
    """A record with no call to attach to could never be shown beside one, so it is dropped loudly."""
    log = ApprovalLog()
    assert log.record(None, by="user", outcome="allowed", agent="assistant", tool="compute.run_command") is None
    assert log.decisions == {} and "call id" in caplog.text


def test_a_decision_records_who_what_and_when_but_no_arguments():
    log = ApprovalLog()
    event = log.record("toolu_1", by="user", outcome="allowed", agent="coder", tool="compute.run_command")
    assert event == {
        "by": "user",
        "outcome": "allowed",
        "agent": "coder",
        "tool": "compute.run_command",
        "ts": event["ts"],
    }
    datetime.fromisoformat(event["ts"])  # the form the page's timestamp captions parse
    assert log.decisions == {"toolu_1": [event]}


def test_a_reviewers_model_and_reason_ride_its_event():
    log = ApprovalLog()
    event = log.record(
        "toolu_1",
        by="reviewer",
        outcome="escalated",
        agent="assistant",
        tool="compute.run_command",
        model="ollama:b",
        reason="cannot be undone",
    )
    assert event["model"] == "ollama:b" and event["reason"] == "cannot be undone"


def test_a_calls_decisions_keep_their_order():
    log = ApprovalLog()
    log.record("toolu_1", by="reviewer", outcome="escalated", agent="assistant", tool="t", model="m", reason="r")
    log.record("toolu_2", by="user", outcome="denied", agent="assistant", tool="t")
    log.record("toolu_1", by="user", outcome="allowed", agent="assistant", tool="t")
    assert [(e["by"], e["outcome"]) for e in log.decisions["toolu_1"]] == [
        ("reviewer", "escalated"),
        ("user", "allowed"),
    ]
    assert [e["outcome"] for e in log.decisions["toolu_2"]] == ["denied"]


def test_outside_a_turn_there_is_no_log():
    assert current_approval_log.get() is None
