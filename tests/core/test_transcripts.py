"""Reading a stored transcript: what counts as said, how it flattens, and how it is trimmed."""

from __future__ import annotations

import pytest

from aimu.models import PROVENANCE_CONTINUATION, PROVENANCE_KEY, PROVENANCE_PROACTIVE

from aimu.sessions import Session

from kokua.core.messages import (
    PROVENANCE_AGENT,
    PROVENANCE_BACKGROUND,
    PROVENANCE_MIXED,
    PROVENANCE_OPENING,
    PROVENANCE_OPENING_MESSAGE,
)
from kokua.core.transcripts import MAX_MESSAGE_CHARS, flatten_transcript, replay_items, search, truncate_lines


def _said(role: str, text, **extra) -> dict:
    return {"role": role, "content": text, **extra}


# --- flattening ------------------------------------------------------------------------------------


def test_flatten_keeps_only_what_was_said():
    lines = flatten_transcript(
        [
            _said("system", "you are a lean supervisor"),
            _said("user", "how is the weather"),
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "web_search"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "sunny, 21C"},
            _said("assistant", "It is sunny.", thinking="let me check the search result"),
        ]
    )
    assert lines == ["user: how is the weather", "assistant: It is sunny."]
    joined = "\n".join(lines)
    assert "web_search" not in joined
    assert "lean supervisor" not in joined
    assert "let me check" not in joined


def test_flatten_prefixes_the_message_time_when_present():
    stamped = flatten_transcript([_said("user", "hi", timestamp="2026-08-11T09:14:31.123456")])
    assert stamped == ["[2026-08-11 09:14] user: hi"]
    assert flatten_transcript([_said("user", "hi")]) == ["user: hi"]


def test_flatten_skips_injected_turns_and_labels_proactive():
    lines = flatten_transcript(
        [
            _said("user", "continue", **{PROVENANCE_KEY: PROVENANCE_CONTINUATION}),
            _said("assistant", "Your flight leaves at 8.", **{PROVENANCE_KEY: PROVENANCE_PROACTIVE}),
        ]
    )
    assert lines == ["assistant (proactive): Your flight leaves at 8."]


def test_flatten_replaces_image_blocks_with_a_placeholder():
    lines = flatten_transcript(
        [
            _said(
                "user",
                [
                    {"type": "text", "text": "look"},
                    {"type": "image_url", "image_url": {"url": "/images/ab.png"}},
                ],
            )
        ]
    )
    assert lines == ["user: look [image]"]
    assert "/images/ab.png" not in lines[0]


def test_flatten_cuts_one_oversized_message():
    (line,) = flatten_transcript([_said("user", "x" * 5000)])
    assert "[message truncated, 5000 chars total]" in line
    assert len(line) < MAX_MESSAGE_CHARS + 100


def test_truncate_lines_drops_oldest_and_counts_them():
    lines = [f"line {n}" for n in range(20)]
    kept, dropped = truncate_lines(lines, 30)
    assert kept == lines[len(lines) - len(kept) :]  # a suffix: the newest entries
    assert sum(len(line) + 1 for line in kept) <= 30
    assert dropped == len(lines) - len(kept)


def test_truncate_lines_keeps_at_least_the_newest_line():
    lines = ["old", "newest"]
    assert truncate_lines(lines, 1) == (["newest"], 1)


# --- search ------------------------------------------------------------------------------------------


def _session(key, *messages):
    return Session(key=key, metadata={}, messages=list(messages))


def _search(*sessions, query):
    return search(list(sessions), query, context_chars=20, snippets_per_conversation=2)


def test_search_prefers_the_phrase_and_says_it_did_not_fall_back():
    hits, by_terms = _search(_session("a", _said("user", "the dentist appointment")), query="dentist appointment")

    assert [session.key for session, _snippets in hits] == ["a"]
    assert by_terms is False


def test_search_falls_back_to_all_terms_in_one_message_and_flags_it():
    """A caller told nothing would read a loose match as a verbatim one, so the flag is the point."""
    hits, by_terms = _search(
        _session("a", _said("user", "the appointment with my dentist")), query="dentist appointment"
    )

    assert [session.key for session, _snippets in hits] == ["a"]
    assert by_terms is True


def test_search_requires_every_term_in_the_same_message():
    hits, _by_terms = _search(
        _session("split", _said("user", "dentist"), _said("assistant", "appointment")),
        query="dentist appointment",
    )

    assert hits == []


def test_search_does_not_fall_back_for_a_single_word():
    hits, by_terms = _search(_session("a", _said("user", "nothing here")), query="dentist")

    assert hits == [] and by_terms is False


# --- replay -------------------------------------------------------------------------------------


def test_replay_items_pairs_a_tool_result_with_its_call():
    """A stored transcript splits a call from its result across two messages, joined by id.

    Concurrent dispatch appends results in completion order, so the join is by id and never by
    position: a positional join silently attributes one tool's output to another tool's call.
    """
    messages = [
        {"role": "user", "content": "read it", "timestamp": "2026-08-25T14:00:00"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_b", "function": {"name": "read_file", "arguments": '{"path": "b"}'}},
                {"id": "call_a", "function": {"name": "read_file", "arguments": '{"path": "a"}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_a", "content": "contents of a"},
        {"role": "tool", "tool_call_id": "call_b", "content": "contents of b"},
    ]
    items = replay_items(messages)
    tools = [item for item in items if item["type"] == "tool"]
    assert [t["response"] for t in tools] == ["contents of b", "contents of a"]


def test_replay_items_carries_each_calls_recorded_toolset():
    """Joined by call id, as results are. A call with no record (a transcript stored before toolsets
    were recorded) replays bare rather than under a toolset looked up now, which could be wrong."""
    messages = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "function": {"name": "calculate", "arguments": "{}"}},
                {"id": "c2", "function": {"name": "read_file", "arguments": "{}"}},
            ],
        },
    ]
    items = replay_items(messages, toolsets={"0": {"c1": "compute"}})
    tools = [item for item in items if item["type"] == "tool"]
    assert tools[0]["toolset"] == "compute"
    assert "toolset" not in tools[1]


def test_replay_items_stamps_each_user_item_with_its_transcript_index():
    """The key a turn's recorded model, effort, usage, and failure are all stored under.

    An index that misses by one lands on another turn and every one of those lookups silently
    reports another turn's figures, which is worse than reporting none.
    """
    messages = [
        {"role": "system", "content": "you are helpful"},
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "second"},
    ]
    users = [item for item in replay_items(messages) if item["type"] == "user"]
    assert [item["message_index"] for item in users] == [1, 3]


# The transcript a turn carrying a mid-turn message leaves behind: the turn's own message at 0, a
# tool exchange, the message the user sent into the run at 3, and the answer it produced.
_MID_TURN_TURN = [
    {"role": "user", "content": "summarize the log"},
    {"role": "assistant", "tool_calls": [{"id": "id0", "function": {"name": "read_file", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "id0", "content": "lines"},
    {"role": "user", "content": "use the cache"},
    {"role": "assistant", "content": "done"},
]


def test_replay_items_renders_a_mid_turn_message_as_an_inbox_item():
    items = replay_items(_MID_TURN_TURN, mid_turn={"0": [3]})

    assert {"type": "inbox", "text": "use the cache"} in items
    assert not any(item["type"] == "user" and item["text"] == "use the cache" for item in items)


def test_replay_items_gives_a_mid_turn_message_no_index_to_truncate_at():
    """The destructive half, and the reason the provenance record exists.

    A renderer opens a turn at the first item carrying a ``message_index`` and stamps that bubble with
    the branch and delete-from-here controls. A mid-turn message replayed as a user item therefore
    gained a control whose index cuts its *host* turn in half, deleting the answer it was sent into.
    Only the turn's own message may carry an index.
    """
    indices = [
        item["message_index"] for item in replay_items(_MID_TURN_TURN, mid_turn={"0": [3]}) if "message_index" in item
    ]

    assert indices == [0]


def test_replay_items_keeps_a_mid_turn_message_inside_its_hosts_failure_notice():
    """A mid-turn message continues the turn in progress, so it must not close that turn the way a
    message the user sent on its own does."""
    items = replay_items(_MID_TURN_TURN, mid_turn={"0": [3]}, failure={"0": "failed: out of context"})

    assert items[-1] == {"type": "notice", "text": "failed: out of context"}


def test_replay_items_renders_an_undelivered_report_naming_sender_and_selector():
    """One of the turn's own agents sent this and nobody read it, so it never became a stored
    message at all. Both the sender and the selector are named, since "undelivered" alone tells a
    reader nothing they can act on, and carries no `message_index`: it has no turn of its own."""
    items = replay_items(
        _MID_TURN_TURN,
        undelivered={"0": [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}]},
    )

    report = next(item for item in items if item["type"] == "undelivered")
    assert report["sender"] == "researcher#1"
    assert report["to"] == "assistant"
    assert report["text"] == "look at the index"
    assert "message_index" not in report


def test_replay_items_renders_one_item_per_undelivered_report():
    """A turn can carry several of these, one per agent message nothing answered to."""
    items = replay_items(
        _MID_TURN_TURN,
        undelivered={
            "0": [
                {"sender": "researcher#1", "to": "assistant", "text": "a"},
                {"sender": "researcher#2", "to": "everyone", "text": "b"},
            ]
        },
    )

    reports = [item for item in items if item["type"] == "undelivered"]
    assert [(r["sender"], r["to"], r["text"]) for r in reports] == [
        ("researcher#1", "assistant", "a"),
        ("researcher#2", "everyone", "b"),
    ]


def test_replay_items_reports_a_turns_failure_before_its_undelivered_message():
    """The order the live turn itself produces them in: `TurnRunner.reactive` sends the failure from
    inside its own `except` branch, before its `finally` closes the bus that
    `_report_undeliverable` reads afterwards. A replay that reversed the two would show a turn
    explaining itself in the opposite order from the one it was watched in."""
    items = replay_items(
        _MID_TURN_TURN,
        mid_turn={"0": [3]},
        failure={"0": "failed: out of context"},
        undelivered={"0": [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}]},
    )

    assert [item["type"] for item in items[-2:]] == ["notice", "undelivered"]


# A second, ordinary turn appended after `_MID_TURN_TURN`, so a report attached to the *first* turn
# has somewhere to flush ahead of rather than only at the end of the transcript.
_TWO_TURN_TRANSCRIPT = _MID_TURN_TURN + [
    {"role": "user", "content": "second question"},
    {"role": "assistant", "content": "second answer"},
]


def test_replay_items_flushes_an_undelivered_report_at_the_end_of_its_own_turn():
    """Discovered only when the first turn's bus closes, with nowhere earlier to attach to, so it must
    not bleed into the turn that follows: a report sitting after the second turn's own items would
    read as having happened during that turn instead of the one that actually produced it."""
    items = replay_items(
        _TWO_TURN_TRANSCRIPT,
        undelivered={"0": [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}]},
    )

    undelivered_at = next(i for i, item in enumerate(items) if item["type"] == "undelivered")
    second_turn_at = next(i for i, item in enumerate(items) if item.get("message_index") == 5)
    assert undelivered_at < second_turn_at


def test_replay_items_renders_an_unrecorded_message_as_the_turn_it_was():
    """Without a record saying otherwise, a later user message is a turn of its own: that is every
    transcript stored before a turn recorded which of its messages were sent mid-turn."""
    users = [item for item in replay_items(_MID_TURN_TURN) if item["type"] == "user"]

    assert [item["message_index"] for item in users] == [0, 3]


# The same turn, with the mid-turn message sent by one of the turn's own agents rather than typed.
_AGENT_MESSAGE_TURN = [
    *_MID_TURN_TURN[:3],
    {"role": "user", "content": "look at the index", PROVENANCE_KEY: PROVENANCE_AGENT},
    _MID_TURN_TURN[4],
]


def test_replay_items_renders_an_agent_message_from_its_tag_with_no_record_at_all():
    """The tag's own job here, which is the one thing the mid-turn record cannot do: it rides the
    message, so a reader holding the messages without the turn's metadata still cannot draw a
    worker's note as a user bubble, and cannot stamp it with the controls that would cut the host
    turn in half. The test above is the same transcript without the tag, where the record is the
    only answer and its absence costs exactly that.
    """
    items = replay_items(_AGENT_MESSAGE_TURN)

    # `from` is how a reader that signs the words (the Markdown export) says who said them, rather
    # than assuming the user did.
    assert {"type": "inbox", "text": "look at the index", "from": "agent"} in items
    assert [item["message_index"] for item in items if "message_index" in item] == [0]


def test_replay_items_leaves_the_users_own_mid_turn_message_unattributed():
    """The user's is the default case and carries no ``from``, which is what keeps the key meaning
    "not the user" wherever it appears rather than being a field every reader has to interpret."""
    items = replay_items(_MID_TURN_TURN, mid_turn={"0": [3]})

    assert {"type": "inbox", "text": "use the cache"} in items


def test_replay_items_does_not_render_an_agent_message_as_a_loop_marker():
    """The tag is in ``messages.INJECTED_USER_PROVENANCE`` because an agent's message is not a turn
    the user took, and this is why the replay cannot key on that same set: a loop marker names which
    injection the loop made, and an agent's message is not one of them."""
    items = replay_items(_AGENT_MESSAGE_TURN, mid_turn={"0": [3]})

    assert not any(item["type"] == "loop" for item in items)


def test_an_agent_message_is_not_part_of_what_was_said():
    """Neither the user nor the assistant said it, so the Markdown export and search leave it out
    rather than attributing it to whichever of them its role suggests."""
    assert flatten_transcript(_AGENT_MESSAGE_TURN) == flatten_transcript(
        [message for message in _AGENT_MESSAGE_TURN if message.get(PROVENANCE_KEY) != PROVENANCE_AGENT]
    )
    assert not any("look at the index" in line for line in flatten_transcript(_AGENT_MESSAGE_TURN))


# The same turn again, with the mid-turn message carrying both the user's own words and an agent's,
# joined into the one appended text a mixed delivery becomes.
_MIXED_MESSAGE_TURN = [
    *_MID_TURN_TURN[:3],
    {
        "role": "user",
        "content": "use the cache\n\n[message from researcher#1] and the index",
        PROVENANCE_KEY: PROVENANCE_MIXED,
    },
    _MID_TURN_TURN[4],
]


def test_replay_items_marks_a_mixed_message_mixed_rather_than_agent_or_plain_user():
    """The third state this task adds: ``PROVENANCE_AGENT`` would claim none of this message is the
    user's, which is false, so a mixed delivery cannot carry it; but leaving it with no ``from`` at
    all is what let a transcript reader sign an agent's contributed half with the user's name. Mixed
    is neither of the other two.
    """
    items = replay_items(_MIXED_MESSAGE_TURN, mid_turn={"0": [3]})

    assert {
        "type": "inbox",
        "text": "use the cache\n\n[message from researcher#1] and the index",
        "from": "mixed",
    } in items
    assert not any(item.get("from") == "agent" for item in items)


def test_a_mixed_message_is_not_part_of_what_was_said_either():
    """The same exclusion the agent-only case gets, for the same reason: this text is not cleanly the
    user's, so search must not match it as something the user said. The cost is real (the user's own
    half of this message is unsearchable too), and it is the direction under-counting is supposed to
    err in, the same one ``MessageBus.tag_for_delivery`` takes for the stored tag itself.
    """
    assert flatten_transcript(_MIXED_MESSAGE_TURN) == flatten_transcript(
        [message for message in _MIXED_MESSAGE_TURN if message.get(PROVENANCE_KEY) != PROVENANCE_MIXED]
    )
    assert not any("and the index" in line for line in flatten_transcript(_MIXED_MESSAGE_TURN))


def _call(call_id, name):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}


def _turn_with_two_tool_rounds():
    return [
        {"role": "user", "content": "draw a cat"},  # 0
        {"role": "assistant", "content": "", "tool_calls": [_call("1", "list_capabilities")]},  # 1
        {"role": "tool", "tool_call_id": "1", "content": "image"},  # 2
        {"role": "assistant", "content": "", "tool_calls": [_call("2", "generate_image")]},  # 3
        {"role": "tool", "tool_call_id": "2", "content": "Generated image, shown to the user (/images/a.png)."},
        {"role": "assistant", "content": "Here's your cat."},  # 5
    ]


ARTIFACT = {"url": "/images/a.png", "filename": "cat.png", "mime": "image/png"}


def test_an_artifact_replays_after_the_tool_calls_of_the_message_it_was_published_after():
    items = replay_items(_turn_with_two_tool_rounds(), artifacts={"0": [{**ARTIFACT, "after": 3}]})
    kinds = [(item["type"], item.get("name") or item.get("url") or item.get("text")) for item in items]
    assert kinds == [
        ("user", "draw a cat"),
        ("tool", "list_capabilities"),
        ("tool", "generate_image"),
        ("artifact", "/images/a.png"),
        ("message", "Here's your cat."),
    ]


def test_an_artifact_whose_anchor_is_not_a_tool_call_replays_at_the_turns_end():
    items = replay_items(_turn_with_two_tool_rounds(), artifacts={"0": [{**ARTIFACT, "after": 99}]})
    assert items[-1]["type"] == "artifact"


def test_a_recorded_turn_does_not_also_regex_its_tool_results():
    items = replay_items(_turn_with_two_tool_rounds(), artifacts={"0": [{**ARTIFACT, "after": 3}]})
    assert [item["type"] for item in items].count("artifact") == 1
    assert "image" not in [item["type"] for item in items]


SHA_REFERENCE = "/images/" + "ab" * 32 + ".png"
# What AIMU named a generated image before Kokua moved it to its content address.
TIMESTAMP_REFERENCE = "/images/20261007-154751-ac0de876.png"


def _turn_whose_tool_result_says(text):
    return [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [_call("1", "fetch_page")]},
        {"role": "tool", "tool_call_id": "1", "content": text},
    ]


@pytest.mark.parametrize("reference", [SHA_REFERENCE, TIMESTAMP_REFERENCE])
def test_a_turn_stored_before_artifacts_were_recorded_still_shows_its_image(reference):
    items = replay_items(_turn_whose_tool_result_says(f"Generated image, shown to the user ({reference})."))
    assert {"type": "image", "url": reference, "from": "assistant"} in items


@pytest.mark.parametrize(
    "text",
    [
        # Each is from a fetched page in a real transcript, where it replayed as a broken image.
        "![](https://storage.googleapis.com/gweb-uniblog-publish-prod/images/CellGemma-V2.width-200.format-webp.webp)",
        "src=/sites/all/modules/highwire/highwire/images/twitter.png",
        "[![Senntric mark](/images/senntric-mark-96.png)](https://senntric.example)",
        "huggingface.co/datasets/x/resolve/main/images/image-31.png",
        # Kokua's own name shapes, inside someone else's URL.
        f"https://cdn.example.com{SHA_REFERENCE}",
        f"https://cdn.example.com/assets{TIMESTAMP_REFERENCE}",
    ],
)
def test_a_web_page_mentioning_an_images_path_replays_no_image(text):
    items = replay_items(_turn_whose_tool_result_says(text))
    assert "image" not in [item["type"] for item in items]


def test_a_turn_recorded_as_publishing_nothing_does_not_regex_its_tool_results():
    """A turn quoting an earlier image's reference (a conversation search, say) published nothing new."""
    items = replay_items(_turn_whose_tool_result_says(f"Earlier you made {SHA_REFERENCE}."), artifacts={"0": []})
    assert "image" not in [item["type"] for item in items]


def test_replay_places_lifecycle_item_after_its_message():
    messages = [_said("user", "first"), _said("assistant", "answer")]

    items = replay_items(messages, lifecycle=[{"after": 1, "text": "Reloaded.", "ts": "2026-11-30T10:00:00"}])

    assert [item["type"] for item in items] == ["user", "lifecycle", "message"]
    assert items[1] == {"type": "lifecycle", "text": "Reloaded.", "ts": "2026-11-30T10:00:00"}


def test_replay_clamps_a_lifecycle_record_past_the_end_to_the_end():
    """A truncation can leave `after` beyond the shortened transcript; the outcome is still shown."""
    messages = [_said("user", "first"), _said("assistant", "answer")]

    items = replay_items(messages, lifecycle=[{"after": 9, "text": "Reloaded."}])

    assert [item["type"] for item in items] == ["user", "message", "lifecycle"]


def test_replay_skips_a_malformed_lifecycle_record_and_keeps_the_rest(caplog):
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]

    with caplog.at_level("WARNING", logger="kokua.core.transcripts"):
        items = replay_items(
            messages,
            lifecycle=[{"after": "soon", "text": "Bad."}, "not a record", {"after": None}, {"after": 1, "text": "Ok."}],
        )

    assert [item.get("text") for item in items if item["type"] == "lifecycle"] == ["Ok."]
    assert [item["type"] for item in items] == ["user", "lifecycle", "message"]
    assert sum("malformed lifecycle record" in record.getMessage() for record in caplog.records) == 3


def test_replay_places_lifecycle_after_the_previous_turns_trailing_items():
    """The failure notice is deferred to the turn's end, so a record at the next turn's start follows it."""
    messages = [_said("user", "first"), _said("assistant", "answer"), _said("user", "second")]

    items = replay_items(messages, failure={"0": "It stopped."}, lifecycle=[{"after": 2, "text": "Reloaded."}])

    assert [item["type"] for item in items] == ["user", "message", "notice", "lifecycle", "user"]


def test_replay_places_lifecycle_before_a_mid_turn_message_and_the_turns_trailing_items():
    """A mid-turn message continues the turn, so its trailing failure notice still comes after both."""
    messages = [_said("user", "first"), _said("assistant", "answer"), _said("user", "also this")]

    items = replay_items(
        messages, failure={"0": "It stopped."}, mid_turn={"0": [2]}, lifecycle=[{"after": 2, "text": "Reloaded."}]
    )

    assert [item["type"] for item in items] == ["user", "message", "lifecycle", "inbox", "notice"]


@pytest.mark.parametrize("tag", [PROVENANCE_OPENING, PROVENANCE_OPENING_MESSAGE])
def test_replay_marks_opening_from_kokua(tag):
    messages = [
        {"role": "user", "content": "Use the `about-you` skill to begin.", PROVENANCE_KEY: tag},
        {"role": "assistant", "content": "Hello! Tell me about yourself."},
    ]

    [user] = [item for item in replay_items(messages) if item["type"] == "user"]

    assert user["from"] == "kokua"
    assert user["message_index"] == 0
    assert user["turn"] == 1


def test_a_background_result_replays_labeled_not_as_the_user():
    """A worker's words, and a turn of their own: the label and outcome come from the stored record."""
    messages = [
        {"role": "user", "content": '[Background task bg-1 "r" failed]\nboom', PROVENANCE_KEY: PROVENANCE_BACKGROUND},
        {"role": "assistant", "content": "The research failed."},
    ]
    record = {"handle": "bg-1", "label": "r", "outcome": "failed", "request": "research X"}

    [user] = [item for item in replay_items(messages, background={"0": record}) if item["type"] == "user"]

    assert (user["from"], user["handle"], user["label"], user["outcome"]) == ("background", "bg-1", "r", "failed")
    assert "request" not in user  # the reviewer's, never shown
    assert (user["message_index"], user["turn"]) == (0, 1)


def test_a_background_result_with_no_record_still_replays_as_the_workers():
    messages = [{"role": "user", "content": "[Background task bg-1 ...]", PROVENANCE_KEY: PROVENANCE_BACKGROUND}]

    [user] = [item for item in replay_items(messages) if item["type"] == "user"]

    assert user["from"] == "background"
    assert "label" not in user


def test_replay_leaves_a_users_own_message_unmarked():
    [user] = [item for item in replay_items([{"role": "user", "content": "hi"}]) if item["type"] == "user"]

    assert "from" not in user


def test_replay_welcome_first_and_chips_drop_after_reply():
    welcome = {"text": "Hello.", "suggestions": ["a", "b", "c"], "ts": "2026-12-01T09:00:00"}

    before = replay_items([], welcome=welcome)
    after = replay_items([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}], welcome=welcome)

    assert before == [{"type": "welcome", "text": "Hello.", "suggestions": ["a", "b", "c"], "ts": welcome["ts"]}]
    assert after[0] == {"type": "welcome", "text": "Hello.", "suggestions": [], "ts": welcome["ts"]}
    assert [item["type"] for item in after[1:]] == ["user", "message"]


def _composed(typed="read this", name="r.pdf", body="secretword in the body"):
    from kokua.attachments import Attachment, compose

    return compose(
        typed, [Attachment(name=name, src="/attachments/" + "e" * 64 + ".pdf", text=body, total_chars=len(body))]
    )


def test_replay_shows_typed_text_and_a_document_item():
    items = replay_items([_said("system", "sys"), _said("user", _composed())])

    user = [item for item in items if item["type"] in ("user", "document")]
    assert user[0]["type"] == "user" and user[0]["text"] == "read this"
    assert {key: value for key, value in user[1].items() if key != "ts"} == {
        "type": "document",
        "name": "r.pdf",
        "url": "/attachments/" + "e" * 64 + ".pdf",
        "truncated": False,
        "unreadable": None,
        "from": "user",
        "message_index": 1,
        "turn": user[0]["turn"],
    }
    assert all("secretword" not in str(item) for item in items)


def test_a_document_only_message_opens_its_turn_on_the_document_item():
    items = replay_items([_said("system", "sys"), _said("user", _composed(typed=""))])

    assert not [item for item in items if item["type"] == "user"]
    (document,) = [item for item in items if item["type"] == "document"]
    assert document["message_index"] == 1 and document["turn"] == 1


def test_readable_messages_read_a_placeholder_not_the_document():
    assert flatten_transcript([_said("user", _composed())]) == ["user: read this [document: r.pdf]"]


def test_search_does_not_find_a_documents_contents():
    hits, _ = _search(_session("a", _said("user", _composed())), query="secretword")

    assert hits == []


def test_a_replayed_document_says_whether_it_was_cut_or_unreadable():
    from kokua.attachments import Attachment, compose

    src = "/attachments/" + "e" * 64 + ".pdf"
    composed = compose(
        "",
        [
            Attachment(name="long.pdf", src=src, text="start", total_chars=90_000),
            Attachment(name="scan.pdf", src=src, text="", total_chars=0, unreadable="no text layer"),
        ],
    )

    documents = [item for item in replay_items([_said("user", composed)]) if item["type"] == "document"]

    assert [(d["truncated"], d["unreadable"]) for d in documents] == [(True, None), (False, "no text layer")]


# --- approval decisions ---------------------------------------------------------------------------


def _decision(by="user", outcome="allowed", **extra):
    return {"by": by, "outcome": outcome, "agent": "assistant", "tool": "compute.run_command", "ts": "T", **extra}


def _gated_turn():
    return [
        {"role": "user", "content": "list the files"},  # 0
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "toolu_1", "function": {"name": "run_command", "arguments": '{"command": "ls"}'}},
                {"id": "toolu_2", "function": {"name": "calculate", "arguments": '{"expression": "1+1"}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_1", "content": "a.txt"},
        {"role": "tool", "tool_call_id": "toolu_2", "content": "2"},
        {"role": "assistant", "content": "One file."},
    ]


def test_a_decision_replays_right_after_its_calls_card():
    """Beside the call it decided, with the call's name and arguments, so it reads as the live prompt did."""
    items = replay_items(_gated_turn(), approvals={"0": {"toolu_1": [_decision()]}})
    types = [item["type"] for item in items]
    assert types == ["user", "tool", "approval_record", "tool", "message"]
    assert items[2] == {
        "type": "approval_record",
        **_decision(),
        "call_id": "toolu_1",
        "name": "run_command",
        "arguments": {"command": "ls"},
    }


def test_a_tool_item_carries_its_call_id():
    """What joins a call to its decisions downstream (the export's "this call"), as a running turn's
    catch-up item already carries it; two calls of one name cannot be told apart any other way."""
    tools = [item for item in replay_items(_gated_turn()) if item["type"] == "tool"]
    assert [item["id"] for item in tools] == ["toolu_1", "toolu_2"]


def test_every_decision_about_a_call_replays_in_the_order_it_was_made():
    """An escalation and the user's answer, then a stop that landed after the approval: the last event
    is the call's outcome, so dropping any of them would replay a different ending."""
    events = [
        _decision("reviewer", "escalated", model="ollama:b", reason="deletes files"),
        _decision("user", "allowed"),
        _decision("stopped", "denied"),
    ]
    items = replay_items(_gated_turn(), approvals={"0": {"toolu_1": events}})
    records = [item for item in items if item["type"] == "approval_record"]
    assert [(r["by"], r["outcome"]) for r in records] == [
        ("reviewer", "escalated"),
        ("user", "allowed"),
        ("stopped", "denied"),
    ]
    assert records[0]["model"] == "ollama:b" and records[0]["reason"] == "deletes files"


def _delegating_turn():
    spawn = {
        "id": "s1",
        "function": {"name": "spawn_subagent", "arguments": '{"agent_type": "coder", "task": "fix it"}'},
    }
    return [
        {"role": "user", "content": "fix the bug"},  # 0
        {"role": "assistant", "content": "", "tool_calls": [spawn]},  # 1
        {"role": "tool", "tool_call_id": "s1", "content": "Fixed."},
        {"role": "assistant", "content": "Done."},
    ]


_WORKER_EVENTS = {
    "0": [
        {"id": "w-1", "role": "coder", "task": "fix it", "status": "running"},
        {
            "id": "w-1",
            "append": {"kind": "tool", "name": "write_file", "arguments": {"path": "a.py"}, "call_id": "toolu_w"},
        },
        {"id": "w-1", "status": "done", "append": {"kind": "answer", "text": "Fixed."}},
    ]
}


def test_a_workers_decision_replays_after_its_spawn_card():
    """After the card rather than inside it, because live the worker's prompt is its own bubble outside
    the card; the call's name and arguments come from the worker's tool row."""
    worker = {**_decision(), "agent": "coder", "tool": "fs_write.write_file"}
    items = replay_items(_delegating_turn(), subagent=_WORKER_EVENTS, approvals={"0": {"toolu_w": [worker]}})
    types = [item["type"] for item in items]
    assert types == ["user", "subagent", "subagent", "subagent", "approval_record", "message"]
    assert items[4]["name"] == "write_file"
    assert items[4]["arguments"] == {"path": "a.py"}
    assert items[4]["call_id"] == "toolu_w"


def test_a_gated_spawns_own_decision_replays_ahead_of_the_card_it_let_open():
    """The card stands in for the spawn call, and live the prompt came first: the worker only started
    once the call was allowed."""
    spawn_decision = {**_decision(), "tool": "core.spawn_subagent"}
    items = replay_items(_delegating_turn(), subagent=_WORKER_EVENTS, approvals={"0": {"s1": [spawn_decision]}})
    types = [item["type"] for item in items]
    assert types == ["user", "approval_record", "subagent", "subagent", "subagent", "message"]
    assert items[1]["name"] == "spawn_subagent"
    assert items[1]["arguments"] == {"agent_type": "coder", "task": "fix it"}


def test_a_decision_for_an_unknown_call_replays_at_the_turns_end():
    """A call the transcript never stored (a turn stopped mid-dispatch) still had its decision; it goes
    at the end of its own turn, before the notice saying why the turn stopped, with no arguments to show."""
    messages = [*_gated_turn(), {"role": "user", "content": "next"}]
    items = replay_items(
        messages,
        approvals={"0": {"toolu_gone": [_decision("stopped", "denied")]}},
        failure={"0": "Stopped."},
    )
    types = [item["type"] for item in items]
    assert types == ["user", "tool", "tool", "message", "approval_record", "notice", "user"]
    assert items[4]["call_id"] == "toolu_gone"
    assert "arguments" not in items[4] and "name" not in items[4]


def test_a_decision_belongs_to_its_own_turn_only():
    """Keyed by the turn's user message, so a later turn's call ids are never searched for it."""
    messages = [*_gated_turn(), {"role": "user", "content": "again"}, *_gated_turn()[1:]]
    items = replay_items(messages, approvals={"5": {"toolu_1": [_decision("user", "denied")]}})
    records = [index for index, item in enumerate(items) if item["type"] == "approval_record"]
    assert len(records) == 1
    assert records[0] > [item["type"] for item in items].index("user", 1)
