"""The Markdown export: what a reader judging a run has to be able to see."""

import re

from aimu.models import PROVENANCE_KEY
from aimu.sessions import Session

import pytest

from kokua.core.messages import (
    PROVENANCE_AGENT,
    PROVENANCE_BACKGROUND,
    PROVENANCE_MIXED,
    PROVENANCE_OPENING,
    PROVENANCE_OPENING_MESSAGE,
)
from kokua.transcript_export import (
    _approval_line,
    _format_tokens,
    _render_item,
    _render_subagent,
    _sum_usage,
    render_markdown,
    render_turn_markdown,
)


def _session(messages, metadata=None):
    meta = {"created_at": "2026-08-25T14:00:00", "updated_at": "2026-08-25T15:31:00"}
    meta.update(metadata or {})
    return Session(key="3f9a1c2b4d5e6f70", metadata=meta, messages=list(messages))


def test_header_carries_the_title_the_id_and_the_times():
    session = _session([{"role": "user", "content": "hello"}], {"title": "A conversation"})
    out = render_markdown(session)
    assert "# A conversation" in out
    assert "3f9a1c2b4d5e6f70" in out
    assert "2026-08-25 14:00" in out


def test_an_untitled_conversation_still_gets_a_heading():
    out = render_markdown(_session([{"role": "user", "content": "hello"}]))
    assert out.startswith("# ")


def test_a_turn_gets_a_heading_with_its_user_text_and_the_answer():
    session = _session(
        [
            {"role": "user", "content": "what is it", "timestamp": "2026-08-25T14:19:07"},
            {"role": "assistant", "content": "it is this", "timestamp": "2026-08-25T14:19:59"},
        ]
    )
    out = render_markdown(session)
    assert "## Turn 1" in out
    assert "14:19" in out
    assert "what is it" in out
    assert "it is this" in out


def test_reasoning_is_included_because_the_point_is_to_judge_it():
    session = _session(
        [
            {"role": "user", "content": "think"},
            {"role": "assistant", "content": "done", "thinking": "first I consider the options"},
        ]
    )
    out = render_markdown(session)
    assert "first I consider the options" in out


def test_a_verbose_trace_reasoning_segment_is_also_included():
    """replay_items emits `thinking` from an assistant message's own field, and `reasoning` from a
    verbose workflow trace's phase segments. They are two distinct item types, and a renderer that
    handled one and dropped the other would still pass the sibling test above, so this one must
    exercise the trace path specifically: a `trace` entry keyed by the turn's user message index,
    holding phase segments with a `text` field, which is exactly what replay_items reads to emit a
    `phase` item followed by a `reasoning` item.
    """
    session = _session(
        [{"role": "user", "content": "plan it"}],
        {"trace": {"0": [{"label": "Planner", "detail": "", "text": "weighing option A against B"}]}},
    )
    out = render_markdown(session)
    assert "weighing option A against B" in out


def test_the_model_and_effort_behind_a_turn_are_named():
    """Recorded per turn, because a conversation outlives the config that started it."""
    session = _session(
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hey"}],
        {"model": {"0": "openai-compat:qwen3@host:8000"}, "thinking": {"0": "high"}},
    )
    out = render_markdown(session)
    assert "openai-compat:qwen3@host:8000" in out
    assert "high" in out


def test_a_message_with_no_timestamp_gets_no_caption_rather_than_a_made_up_one():
    """Transcripts persisted before AIMU's inert timestamping have none, and inventing one would
    make the export lie about when a turn happened."""
    session = _session([{"role": "user", "content": "old"}, {"role": "assistant", "content": "reply"}])
    out = render_markdown(session)
    assert "1970" not in out
    assert "None" not in out


def test_an_empty_conversation_renders_a_header_and_says_it_is_empty():
    out = render_markdown(_session([]))
    assert "# " in out
    assert "no messages" in out.lower()


def test_multiple_turns_are_numbered_in_order():
    session = _session(
        [
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "a"},
            {"role": "user", "content": "two"},
            {"role": "assistant", "content": "b"},
        ]
    )
    out = render_markdown(session)
    assert out.index("## Turn 1") < out.index("## Turn 2")


def test_a_task_id_in_metadata_appears_in_the_header():
    """task_id is what nests a run under its scheduled task, and the thing a reader comparing runs
    would filter on, so its presence must actually change the rendered output."""
    session = _session([{"role": "user", "content": "hi"}], {"task_id": "nightly-digest"})
    out = render_markdown(session)
    assert "nightly-digest" in out


def test_no_task_id_means_no_task_line():
    """A conversation with no task_id must not fabricate one, so the header must differ from a
    session that has one."""
    without = render_markdown(_session([{"role": "user", "content": "hi"}]))
    with_task = render_markdown(_session([{"role": "user", "content": "hi"}], {"task_id": "nightly-digest"}))
    assert "nightly-digest" not in without
    assert "nightly-digest" in with_task


def test_a_tool_call_shows_its_name_arguments_and_result():
    session = _session(
        [
            {"role": "user", "content": "read it"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "the contents"},
            {"role": "assistant", "content": "here it is"},
        ]
    )
    out = render_markdown(session)
    assert "read_file" in out
    assert "a.txt" in out
    assert "the contents" in out


def test_a_tool_call_is_named_under_its_recorded_toolset():
    messages = [
        {"role": "user", "content": "read it"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "function": {"name": "read_file", "arguments": "{}"}},
                {"id": "c2", "function": {"name": "mystery", "arguments": "{}"}},
            ],
        },
    ]
    out = render_markdown(_session(messages, {"toolsets": {"0": {"c1": "fs"}}}))
    assert "**Tool call: `fs.read_file`**" in out
    assert "**Tool call: `mystery`**" in out


def test_a_sub_agents_tool_entry_is_named_under_its_toolset():
    messages = [
        {"role": "user", "content": "look it up"},
        {"role": "assistant", "content": "done"},
    ]
    events = [
        {"id": "s1", "role": "researcher", "task": "find", "status": "running"},
        {"id": "s1", "append": {"kind": "tool", "name": "get_web_content", "arguments": {}, "toolset": "web"}},
        {"id": "s1", "status": "done"},
    ]
    out = render_markdown(_session(messages, {"subagent": {"0": events}}))
    assert "**Tool call: `web.get_web_content`**" in out


def test_a_payload_containing_a_fence_does_not_break_out_of_its_block():
    """The single most likely silent failure in the export.

    Tool results and messages routinely contain triple-backtick fences. A block opened with a
    fence no longer than one inside its payload ends early, and every heading after it renders as
    code. The renderer opens with a longer fence than any run in the content.
    """
    payload = "here is code:\n```python\nprint('hi')\n```\ndone"
    session = _session(
        [
            {"role": "user", "content": "show me"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "function": {"name": "read_file", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": payload},
            {"role": "assistant", "content": "there"},
        ]
    )
    out = render_markdown(session)
    assert "````" in out, "the block must open with a fence longer than the one inside it"
    opening = next(line for line in out.splitlines() if line.startswith("````"))
    assert len(opening.rstrip()) > 3


def test_a_payload_of_nested_fences_escalates_past_the_longest_run():
    payload = "a\n````\nb\n````\nc"
    session = _session(
        [
            {"role": "user", "content": "x"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "function": {"name": "t", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": payload},
        ]
    )
    out = render_markdown(session)
    assert "`````" in out


def test_an_over_long_payload_is_cut_and_says_so():
    """Uncapped, one read_file over a large document buries the turn being judged. Cut silently,
    the export reads as complete when it is not."""
    session = _session(
        [
            {"role": "user", "content": "x"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "function": {"name": "t", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "x" * 5000},
        ]
    )
    out = render_markdown(session, max_payload_chars=100)
    assert "truncated" in out
    assert "5000" in out


def test_the_cap_can_be_lifted():
    session = _session(
        [
            {"role": "user", "content": "x"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "function": {"name": "t", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "y" * 5000},
        ]
    )
    out = render_markdown(session, max_payload_chars=None)
    assert "truncated" not in out
    assert "y" * 5000 in out


def test_a_tool_call_with_no_result_says_so_rather_than_showing_an_empty_block():
    """A turn cancelled mid-call leaves a call with no answer, which is worth seeing."""
    session = _session(
        [
            {"role": "user", "content": "x"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "function": {"name": "t", "arguments": "{}"}}],
            },
        ]
    )
    out = render_markdown(session)
    assert "no result" in out.lower()


# --- a spilled sub-agent tool response (response_ref) -----------------------------------------


def test_a_spilled_response_is_noted_even_though_its_preview_is_under_the_cap():
    """core/subagents.py caps a spilled response's stored preview at RESPONSE_PREVIEW_CHARS, the
    same value as DEFAULT_MAX_PAYLOAD_CHARS, so the ordinary cap-and-note in _capped never triggers
    here: the preview already fits under the cap. A response_ref must be noted regardless of length,
    or an abridged export reads as a complete one."""
    events = [
        {"id": "s1", "role": "worker", "task": "fetch", "status": "running"},
        {
            "id": "s1",
            "append": {
                "kind": "tool",
                "name": "fetch_url",
                "arguments": "{}",
                "response": "preview text",
                "response_ref": "/payloads/" + "a" * 64,
                "response_bytes": 9000,
            },
        },
        {"id": "s1", "status": "done"},
    ]
    out = "\n".join(_render_subagent(events, 4000))
    assert "preview text" in out
    assert "9,000 chars" in out
    assert "/payloads/" + "a" * 64 in out


def test_full_export_reads_a_spilled_response_back_from_its_payload_file(tmp_path):
    """Under max_payload_chars=None (``--full``), the whole response is read back off disk rather
    than leaving the reader with the RESPONSE_PREVIEW_CHARS preview, believing it complete."""
    from kokua import payloads

    full_text = "z" * 9000
    reference = payloads.save_text(tmp_path, full_text)
    session = _session(
        [{"role": "user", "content": "go"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [
                    {"id": "s1", "role": "worker", "task": "fetch", "status": "running"},
                    {
                        "id": "s1",
                        "append": {
                            "kind": "tool",
                            "name": "fetch_url",
                            "arguments": "{}",
                            "response": full_text[:4000],
                            "response_ref": reference,
                            "response_bytes": len(full_text),
                        },
                    },
                    {"id": "s1", "status": "done"},
                ]
            }
        },
    )
    out = render_markdown(session, max_payload_chars=None, payloads_path=tmp_path)
    assert full_text in out


def test_full_export_falls_back_to_the_preview_with_a_note_when_the_payload_file_is_gone(tmp_path):
    """A payload folder is never garbage collected by Kokua itself, but a user can clear it by hand.
    The export must say the full read failed rather than silently showing the preview as complete."""
    session = _session(
        [{"role": "user", "content": "go"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [
                    {"id": "s1", "role": "worker", "task": "fetch", "status": "running"},
                    {
                        "id": "s1",
                        "append": {
                            "kind": "tool",
                            "name": "fetch_url",
                            "arguments": "{}",
                            "response": "preview text",
                            "response_ref": "/payloads/" + "b" * 64,
                            "response_bytes": 9000,
                        },
                    },
                    {"id": "s1", "status": "done"},
                ]
            }
        },
    )
    out = render_markdown(session, max_payload_chars=None, payloads_path=tmp_path)
    assert "preview text" in out
    assert "could not be read back" in out


# --- item types the renderer dispatches on ---------------------------------------------------


def test_an_image_only_user_message_still_opens_a_turn_with_its_cost():
    """A user message with no text (an image sent alone) yields no ``"user"`` item at all; its image
    item has to open the turn instead, or the heading, the cost line, and the model/effort line all
    go missing while the header total still counts the turn. Regresses if the turn-opening item's
    ``message_index`` is only ever stamped on a ``"user"``-typed item."""
    session = _session(
        [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://ex.test/a.png"}}]}],
        {
            "usage": {
                "0": {"calls": 1, "input_tokens": 50, "output_tokens": 5, "model_seconds": 1.0, "wall_seconds": 1.5}
            }
        },
    )
    out = render_markdown(session)
    assert "## Turn 1" in out
    assert "a.png" in out
    assert "50" in out, "the turn's own cost must still render, not just the header total"


def test_an_image_item_with_a_url_names_it():
    assert _render_item({"type": "image", "url": "https://ex.test/a.png"}, None) == ["_[image: https://ex.test/a.png]_"]


def test_an_image_item_without_a_url_still_renders_a_placeholder():
    """Not reachable through a real message (``image_refs_of`` only ever returns a non-empty url),
    but ``replay_items``'s output shape does not guarantee one, so the renderer must not assume it."""
    assert _render_item({"type": "image", "url": ""}, None) == ["_[image]_"]


def test_a_loop_continuation_item_names_the_injected_prompt():
    session = _session(
        [
            {"role": "user", "content": "do it"},
            {"role": "assistant", "content": "partial"},
            {"role": "user", "content": "keep going", "provenance": "continuation"},
            {"role": "assistant", "content": "done"},
        ]
    )
    assert "[continued: keep going]" in render_markdown(session)


def test_a_forced_wrap_up_item_says_the_cap_was_reached():
    """Exported as a different phrase from a nudge, because the two told the model opposite things
    and an export is what someone reads when the run is long over."""
    session = _session(
        [
            {"role": "user", "content": "do it"},
            {"role": "assistant", "content": "partial"},
            {"role": "user", "content": "answer now", "provenance": "final_answer"},
            {"role": "assistant", "content": "done"},
        ]
    )
    assert "[tool-use limit reached: answer now]" in render_markdown(session)


def test_a_cards_injected_round_is_rendered_inside_the_card():
    """The card and the top level share one label helper, so a reader sees one phrasing
    throughout."""
    events = [
        {"id": "r-1", "role": "researcher", "task": "compare pricing", "status": "running"},
        {"id": "r-1", "append": {"kind": "loop", "reason": "final_answer", "text": "answer now"}},
        {"id": "r-1", "status": "done"},
    ]
    out = "\n".join(_render_subagent(events, None))
    assert "[tool-use limit reached: answer now]" in out


def test_a_loop_item_with_no_reason_reads_as_a_continuation():
    """Every producer sends a reason, so this covers one that omitted the key rather than any stored
    artifact: absent is read as the commoner injection instead of losing the round entirely."""
    assert _render_item({"type": "loop", "text": "keep going"}, None) == ["_[continued: keep going]_"]


def test_a_loop_item_with_an_unrecognized_reason_shows_the_raw_reason():
    """The one case where absent and unknown must not agree. Labelling a third injection kind
    "continued" would assert the wrong thing about what the model was told, which is the failure
    naming the injection exists to prevent; the raw word is merely unfamiliar."""
    item = {"type": "loop", "reason": "some_new_kind", "text": "do something else"}
    assert _render_item(item, None) == ["_[some_new_kind: do something else]_"]


def test_a_cards_loop_entry_falls_back_and_caps_like_its_siblings():
    """A card's loop entry goes through the same two fallbacks, and its prompt is capped like every
    other model-supplied payload: a caller may set its own final-answer prompt, so nothing bounds
    the length of what lands here."""
    events = [
        {"id": "r-1", "role": "researcher", "task": "compare pricing", "status": "running"},
        {"id": "r-1", "append": {"kind": "loop", "text": "x" * 40}},
        {"id": "r-1", "append": {"kind": "loop", "reason": "some_new_kind", "text": "short"}},
        {"id": "r-1", "status": "done"},
    ]
    out = "\n".join(_render_subagent(events, 10))
    assert "_[continued: xxxxxxxxxx\n... [truncated, 40 chars total]]_" in out
    assert "_[some_new_kind: short]_" in out


def test_a_cards_message_entry_is_not_dropped():
    """A `message` card entry matched none of the branches here before this test existed, so the
    loop fell through to appending nothing: the blank line ahead of the `if`/`elif` chain stayed,
    and the text itself vanished. Total loss for an agent-to-worker message specifically, since a
    message delivered into a running worker never becomes a message in `session.messages` at all
    (`core/subagents.py`'s own docstring says so) -- this card entry is the only place its words
    exist anywhere in the stored record, live or exported."""
    events = [
        {"id": "r-1", "role": "researcher", "task": "compare pricing", "status": "running"},
        {"id": "r-1", "append": {"kind": "message", "text": "[message from assistant] use the index"}},
        {"id": "r-1", "status": "done"},
    ]
    out = "\n".join(_render_subagent(events, None))
    assert "**Message (mid-turn):** [message from assistant] use the index" in out


def test_a_cards_ending_is_rendered_and_its_request_adds_nothing():
    events = [
        {"id": "r-1", "role": "researcher", "task": "compare pricing", "status": "running"},
        {"id": "r-1", "append": {"kind": "request", "round": 0, "payload_ref": None}},
        {
            "id": "r-1",
            "append": {"kind": "ending", "ended_by": "wrap_up", "round": 5, "max_iterations": 5, "error": None},
        },
        {"id": "r-1", "status": "done"},
    ]
    lines = _render_subagent(events, None)
    assert "_[ended: tool-use limit of 5 rounds reached; answered on a forced wrap-up call]_" in lines
    ending_at = lines.index("_[ended: tool-use limit of 5 rounds reached; answered on a forced wrap-up call]_")
    assert lines[ending_at - 1] == ""
    assert lines[ending_at - 2] != ""  # the request entry left no blank line of its own


def test_the_export_words_every_ending_the_way_the_terminal_does():
    from kokua.transcript_export import _ending_line

    base = {"round": 0, "max_iterations": 10, "error": None}
    assert _ending_line({**base, "ended_by": "answered"}) == "_[ended: answered at round 1 of 10]_"
    assert _ending_line({**base, "ended_by": "answered", "truncated": True}) == (
        "_[ended: answered at round 1 of 10; the reply was cut off at the output limit]_"
    )
    assert _ending_line({**base, "ended_by": "wrap_up", "max_iterations": None}) == (
        "_[ended: tool-use limit reached; answered on a forced wrap-up call]_"
    )
    assert _ending_line({**base, "ended_by": "error", "error": "boom"}) == "_[ended: error (boom) at round 1 of 10]_"
    assert _ending_line({**base, "ended_by": "error"}) == "_[ended: error at round 1 of 10]_"
    assert _ending_line({**base, "ended_by": None, "max_iterations": None}) == "_[ended at round 1]_"


def test_a_payload_with_no_system_prompt_shape_says_so_once_per_agent_per_turn(tmp_path):
    odd = _save(tmp_path, {"prompt": "raw"})
    session = _session(
        [
            {"role": "user", "content": "q0"},
            {"role": "assistant", "content": "a0"},
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
        ],
        {
            "requests": {
                "2": {
                    "entry_run_id": "e",
                    "calls": [_call("e", "assistant", 0, odd), _call("e", "assistant", 1, odd)],
                    "endings": [],
                }
            }
        },
    )
    out = render_markdown(session, payloads_path=tmp_path)
    note = "_(system prompt not found in the recorded request; see kokua export --turn 2)_"
    assert out.count(note) == 1


def test_a_cards_message_entry_is_capped_like_its_siblings():
    events = [
        {"id": "r-1", "role": "researcher", "task": "compare pricing", "status": "running"},
        {"id": "r-1", "append": {"kind": "message", "text": "x" * 40}},
        {"id": "r-1", "status": "done"},
    ]
    out = "\n".join(_render_subagent(events, 10))
    assert "xxxxxxxxxx\n... [truncated, 40 chars total]" in out


def test_a_phase_with_detail_shows_both_the_label_and_the_detail():
    session = _session(
        [{"role": "user", "content": "plan it"}],
        {"trace": {"0": [{"label": "Planner", "detail": "round 1", "text": ""}]}},
    )
    out = render_markdown(session)
    assert "**Planner**" in out
    assert "(round 1)" in out


def test_a_phase_with_no_detail_shows_only_the_label():
    session = _session(
        [{"role": "user", "content": "plan it"}],
        {"trace": {"0": [{"label": "Planner", "detail": "", "text": ""}]}},
    )
    out = render_markdown(session)
    assert "**Planner**" in out
    assert "(" not in out.split("**Planner**")[1].split("\n")[0]


def test_an_unrecognized_item_type_gets_a_visible_placeholder_not_silence():
    """A type ``replay_items`` grows after this renderer was written must still show up as
    something, rather than vanishing from the export with no trace it was ever there."""
    assert _render_item({"type": "a-future-type"}, None) == ["_(unrendered item type: a-future-type)_"]


# --- cost, delegation, and failure -----------------------------------------------------------
#
# metadata["usage"][idx] is what core/metrics.py's TurnMetrics.record actually produces: always
# calls/model_seconds/wall_seconds/models, plus input_tokens/output_tokens only when at least one
# call reported them, plus reported_calls alongside those two, plus by_agent only when more than
# one agent contributed. metadata["subagent"][idx] is a *sequence* of lifecycle events per spawn id
# (SubagentReporter in core/subagents.py): a create event carrying "role"/"task"/"status": "running"
# (plus "model"/"thinking" when configured), zero or more {"id", "append": {"kind": ...}} chunks,
# and a terminal {"id", "status": "done"|"stopped"|"error"} that may itself carry a final "append".
# replay_items emits one {"type": "subagent", **event} item per event, so a card is several items
# sharing one "id" that the renderer has to regroup.


def test_a_turns_cost_is_reported_beside_it():
    session = _session(
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hey"}],
        {
            "usage": {
                "0": {
                    "calls": 4,
                    "input_tokens": 41230,
                    "output_tokens": 3120,
                    "model_seconds": 37.4,
                    "wall_seconds": 52.1,
                    "models": ["m"],
                }
            }
        },
    )
    out = render_markdown(session)
    assert "41,230" in out, "large figures are grouped, because a reader compares them by eye"
    assert "3,120" in out
    # The call count as a standalone token. Asserting a bare "4" would pass on the fixture's own
    # "14:00" timestamp (from _session's default created_at) without the count ever rendering.
    assert re.search(r"\b4\b\s*(model )?calls?", out), "the number of model calls should be stated"


def _cached_usage(written, read):
    return {
        "calls": 1,
        "input_tokens": 3205,
        "output_tokens": 10,
        "cache_creation_input_tokens": written,
        "cache_read_input_tokens": read,
        "model_seconds": 1.0,
        "wall_seconds": 1.0,
    }


def test_token_figures_show_how_much_of_the_input_was_cached():
    text = _format_tokens(_cached_usage(written=200, read=3000))
    assert text == "3,205 in (3,000 read from cache, 200 written to cache) / 10 out tokens"


def test_a_reported_zero_cache_read_is_shown():
    """A turn that wrote the cache and read none of it is the case worth noticing."""
    text = _format_tokens(_cached_usage(written=3200, read=0))
    assert text == "3,205 in (0 read from cache, 3,200 written to cache) / 10 out tokens"


def test_the_conversation_total_sums_cache_figures_from_the_turns_that_have_them():
    uncached = {"calls": 1, "input_tokens": 100, "output_tokens": 10}
    total = _sum_usage([_cached_usage(written=3200, read=0), _cached_usage(written=5, read=3200), uncached])
    assert total["cache_creation_input_tokens"] == 3205
    assert total["cache_read_input_tokens"] == 3200


def test_a_turn_whose_provider_reported_no_tokens_says_not_reported():
    """Never zero. A stored absence rendered as 0 is a false claim about what the run cost."""
    session = _session(
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hey"}],
        {"usage": {"0": {"calls": 2, "model_seconds": 3.0, "wall_seconds": 4.0, "models": ["m"]}}},
    )
    out = render_markdown(session)
    assert "not reported" in out
    assert "0 in" not in out


def test_a_turn_with_partially_reported_calls_is_qualified_not_presented_as_complete():
    """reported_calls below calls means only some of the turn's model calls told us their token
    counts. The summed figure is still real, but showing it unqualified would let a partial sum
    read as a complete one."""
    session = _session(
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hey"}],
        {
            "usage": {
                "0": {
                    "calls": 5,
                    "reported_calls": 3,
                    "input_tokens": 300,
                    "output_tokens": 30,
                    "model_seconds": 2.0,
                    "wall_seconds": 3.0,
                }
            }
        },
    )
    out = render_markdown(session)
    assert "300" in out
    assert "3 of 5" in out, "the qualifier must name both how many calls reported and how many ran"


def test_totals_across_the_conversation_appear_in_the_header():
    session = _session(
        [
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "a"},
            {"role": "user", "content": "two"},
            {"role": "assistant", "content": "b"},
        ],
        {
            "usage": {
                "0": {"calls": 1, "input_tokens": 100, "output_tokens": 10, "model_seconds": 1.0, "wall_seconds": 2.0},
                "2": {"calls": 1, "input_tokens": 200, "output_tokens": 20, "model_seconds": 3.0, "wall_seconds": 4.0},
            }
        },
    )
    out = render_markdown(session)
    header = out.split("## Turn 1")[0]
    # "30" alone would be satisfied by "300" containing it as a prefix, so both figures are pinned
    # to the word next to them rather than asserted as bare substrings.
    assert "300 in" in header
    assert "30 out" in header


def test_the_headers_total_is_qualified_when_some_turns_measured_nothing():
    """One turn made 5 calls a local provider never reported tokens for; another turn made 1
    measured call. Six calls happened, one was measured, and summing the two turns' calls while
    dropping reported_calls would let the single measured call's figure stand in for the whole
    conversation's, unqualified: the same rule that keeps a per-turn figure from presenting a
    partial sum as complete has to hold one level up, in the header total, or it isn't a rule."""
    session = _session(
        [
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "a"},
            {"role": "user", "content": "two"},
            {"role": "assistant", "content": "b"},
        ],
        {
            "usage": {
                "0": {"calls": 5, "model_seconds": 5.0, "wall_seconds": 6.0},
                "2": {
                    "calls": 1,
                    "reported_calls": 1,
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "model_seconds": 1.0,
                    "wall_seconds": 2.0,
                },
            }
        },
    )
    out = render_markdown(session)
    header = out.split("## Turn 1")[0]
    assert "6 model calls" in header or re.search(r"\b6\b\s*(model )?calls?", header)
    assert "1 of 6" in header, "the total must be qualified, not presented as a complete six-call figure"


def test_a_conversation_with_no_usage_omits_totals_rather_than_printing_zeros():
    session = _session([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hey"}])
    out = render_markdown(session)
    assert "Totals" not in out


def test_a_spawned_sub_agent_appears_with_its_own_model_and_cost():
    session = _session(
        [{"role": "user", "content": "delegate"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [
                    {"id": "s1", "role": "research", "task": "research the thing", "status": "running", "model": "m2"},
                    {"id": "s1", "status": "done", "append": {"kind": "answer", "text": "found it"}},
                ]
            },
            "usage": {
                "0": {
                    "calls": 5,
                    "input_tokens": 1000,
                    "output_tokens": 100,
                    "model_seconds": 9.0,
                    "wall_seconds": 10.0,
                    "by_agent": {
                        "assistant": {"calls": 2, "input_tokens": 100, "output_tokens": 10},
                        "subagent-research": {"calls": 3, "input_tokens": 900, "output_tokens": 90},
                    },
                }
            },
        },
    )
    out = render_markdown(session)
    assert "research the thing" in out
    assert "found it" in out
    assert "m2" in out
    assert "900" in out
    assert "subagent-research" in out, "the measured breakdown must name the agent it measured, not just a number"
    assert "not counted" not in out.lower(), "a measured spawn must not also be flagged as uncounted"


def test_spawns_that_happened_without_being_measured_are_named_as_uncounted():
    """Distinct from "no spawns happened". An entry-agent total presented as the whole run's cost
    would read as a cheap delegating run, which is the opposite of true."""
    session = _session(
        [{"role": "user", "content": "delegate"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [
                    {"id": "s1", "role": "subagent", "task": "research", "status": "running"},
                    {"id": "s1", "status": "done", "append": {"kind": "answer", "text": "found it"}},
                ]
            },
            "usage": {
                "0": {
                    "calls": 2,
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "model_seconds": 1.0,
                    "wall_seconds": 2.0,
                }
            },
        },
    )
    out = render_markdown(session)
    assert "not counted" in out.lower()


def test_a_multi_round_sub_agent_groups_all_its_events_into_one_card():
    """A spawn's lifecycle arrives as several events sharing one id: a create, then whatever it
    produced, then a terminal status. replay_items emits one item per event, so the renderer has to
    regroup them into a single card instead of one heading per event."""
    session = _session(
        [{"role": "user", "content": "delegate"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [
                    {"id": "s1", "role": "research", "task": "look into it", "status": "running"},
                    {"id": "s1", "append": {"kind": "reasoning", "text": "checking sources"}},
                    {
                        "id": "s1",
                        "append": {"kind": "tool", "name": "web_search", "arguments": "{}", "response": "results"},
                    },
                    {"id": "s1", "status": "done", "append": {"kind": "answer", "text": "the answer"}},
                ]
            }
        },
    )
    out = render_markdown(session)
    assert out.count("research") >= 1
    assert out.count("Sub-agent") == 1, "one spawn is one card, not one heading per lifecycle event"
    assert "checking sources" in out
    assert "web_search" in out
    assert "the answer" in out


def test_a_spawn_made_by_a_worker_is_quoted_inside_its_parents_card_where_it_was_made():
    """A composed worker can compose another. Rendered flat, the two cards read as siblings and the
    document cannot say which agent made which call, so the child is quoted inside its parent's card at
    the point in the parent's run it was spawned, with the parent's later output after it."""
    session = _session(
        [{"role": "user", "content": "delegate"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [
                    {"id": "outer", "role": "maker", "task": "make it", "status": "running"},
                    {"id": "outer", "append": {"kind": "reasoning", "text": "delegating"}},
                    {"id": "inner", "role": "generator", "task": "generate", "status": "running", "parent": "outer"},
                    {"id": "inner", "status": "done", "append": {"kind": "answer", "text": "inner result"}},
                    {"id": "outer", "status": "done", "append": {"kind": "answer", "text": "outer result"}},
                ]
            }
        },
    )
    out = render_markdown(session)
    assert "> **Sub-agent (generator):** generate" in out
    assert "> _status: done_" in out
    assert out.index("delegating") < out.index("generator") < out.index("outer result")


def test_a_spawn_whose_parent_is_not_in_the_record_is_still_rendered():
    session = _session(
        [{"role": "user", "content": "delegate"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [
                    {"id": "inner", "role": "generator", "task": "generate", "status": "running", "parent": "gone"},
                    {"id": "inner", "status": "done", "append": {"kind": "answer", "text": "inner result"}},
                ]
            }
        },
    )
    out = render_markdown(session)
    assert "**Sub-agent (generator):** generate" in out
    assert "inner result" in out


def test_two_interleaved_spawns_each_get_their_own_card():
    """Concurrent spawns append into the same list in emission order, so a card has to be assembled
    by id, not by contiguous position."""
    session = _session(
        [{"role": "user", "content": "delegate"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [
                    {"id": "s1", "role": "a", "task": "task a", "status": "running"},
                    {"id": "s2", "role": "b", "task": "task b", "status": "running"},
                    {"id": "s1", "status": "done", "append": {"kind": "answer", "text": "answer a"}},
                    {"id": "s2", "status": "done", "append": {"kind": "answer", "text": "answer b"}},
                ]
            }
        },
    )
    out = render_markdown(session)
    assert out.count("Sub-agent") == 2
    assert "answer a" in out
    assert "answer b" in out


def test_a_sub_agent_answer_containing_a_fence_does_not_break_the_document():
    """A spawn's answer is arbitrary model-produced text, exactly like a tool result, and can
    contain a fence of its own. Rendered with a fence no longer than the payload's own, everything
    after it would render as code."""
    payload = "here:\n```python\nx = 1\n```\ndone"
    session = _session(
        [{"role": "user", "content": "go"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [
                    {"id": "s1", "role": "coder", "task": "write it", "status": "running"},
                    {"id": "s1", "status": "done", "append": {"kind": "answer", "text": payload}},
                ]
            }
        },
    )
    out = render_markdown(session)
    assert "````" in out


def test_a_reviewer_verdict_round_renders_its_issues():
    """A workflow reviewer's verdict shares the "subagent" item type with a real spawn but is a
    different shape entirely: planning/runner.py's ``_verdict_event`` persists it as
    ``{"role", "status", "issues": [...], "round"}`` with **no** "id" at all ("the persisted
    (id-less) form of a reviewer verdict, for replay", per that function's own docstring). It has to
    render (its issues are the whole point of the round) and must not trip the uncounted-delegation
    note, since no delegation happened at all."""
    session = _session(
        [{"role": "user", "content": "plan it"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [{"role": "Plan reviewer", "status": "rejected", "issues": ["skips error handling"], "round": 0}]
            }
        },
    )
    out = render_markdown(session)
    assert "skips error handling" in out
    assert "not counted" not in out.lower()


def test_an_approved_verdict_with_no_issues_still_renders():
    """An approved round's ``issues`` list is empty, not absent; the card must say it approved
    rather than rendering nothing (or breaking on an empty list where text was expected)."""
    session = _session(
        [{"role": "user", "content": "plan it"}, {"role": "assistant", "content": "done"}],
        {"subagent": {"0": [{"role": "Plan reviewer", "status": "approved", "issues": [], "round": 0}]}},
    )
    out = render_markdown(session)
    assert "approved" in out.lower()


def test_multiple_id_less_verdict_rounds_in_one_turn_each_get_their_own_card():
    """Every round is already a complete, standalone record (there is no lifecycle to reassemble,
    unlike a spawn's create/chunks/terminal sequence), and none of them carries an id. Grouping by
    id would put every id-less event in the same bucket and collapse two rounds of one reviewer
    plus one round of another into a single mislabeled card, discarding two of the three verdicts."""
    session = _session(
        [{"role": "user", "content": "plan it"}, {"role": "assistant", "content": "done"}],
        {
            "subagent": {
                "0": [
                    {"role": "Plan reviewer", "status": "rejected", "issues": ["missing rollback plan"], "round": 0},
                    {"role": "Plan reviewer", "status": "approved", "issues": [], "round": 1},
                    {"role": "Result reviewer", "status": "rejected", "issues": ["unverified claim"], "round": 0},
                ]
            }
        },
    )
    out = render_markdown(session)
    assert "missing rollback plan" in out
    assert "unverified claim" in out
    assert out.count("Plan reviewer") == 2
    assert out.count("Result reviewer") == 1


def test_a_failed_turn_carries_its_reason_after_the_output_it_cut_short():
    session = _session(
        [{"role": "user", "content": "do it"}, {"role": "assistant", "content": "partial"}],
        {"failure": {"0": "couldn't reach the model server: connection refused"}},
    )
    out = render_markdown(session)
    assert "connection refused" in out
    assert out.index("partial") < out.index("connection refused")


def test_a_failure_notice_renders_as_a_blockquote_aside():
    session = _session(
        [{"role": "user", "content": "do it"}, {"role": "assistant", "content": "partial"}],
        {"failure": {"0": "boom"}},
    )
    out = render_markdown(session)
    assert re.search(r"^> .*boom", out, re.MULTILINE)


def test_a_very_long_failure_reason_is_capped_like_any_other_payload():
    session = _session(
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "partial"}],
        {"failure": {"0": "x" * 5000}},
    )
    out = render_markdown(session, max_payload_chars=100)
    assert "truncated" in out


def test_an_undelivered_report_is_rendered_as_a_blockquote_naming_sender_and_selector():
    """Like ``failure``'s notice, this is the turn reporting on itself rather than more of what it
    produced, which is why it is a blockquote too. Unlike ``inbox``, this message never reached a
    stored transcript message at all, so there is no provenance tag to read it off: the sender and
    the selector come straight from the item, and both are named because neither alone tells a
    reader anything to act on."""
    item = {"type": "undelivered", "sender": "researcher#1", "to": "assistant", "text": "look at the index"}
    lines = _render_item(item, None)
    assert len(lines) == 1
    assert lines[0].startswith("> ")
    assert "researcher#1" in lines[0]
    assert "assistant" in lines[0]
    assert "look at the index" in lines[0]


def test_an_undelivered_report_is_exported_end_to_end():
    """Through ``replay_items`` and ``record_turn_provenance``'s own metadata shape, not a hand-built
    item, so the export is pinned against the same ``undelivered`` map the turn actually writes."""
    session = _session(
        [{"role": "user", "content": "summarize the log"}, {"role": "assistant", "content": "done"}],
        {"undelivered": {"0": [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}]}},
    )
    out = render_markdown(session)
    assert "researcher#1" in out and "look at the index" in out


def test_a_lifecycle_record_is_exported_as_a_blockquote_after_its_message():
    """The assistant reporting on itself, as a failure notice is, so a blockquote, one line per line of the
    report, through ``replay_items`` and the shape ``ConversationBook.record_lifecycle`` writes."""
    session = _session(
        [{"role": "user", "content": "reload please"}, {"role": "assistant", "content": "done"}],
        {"lifecycle": [{"after": 2, "text": "Reloaded: running config.toml.\nChanged: assistant.model."}]},
    )
    out = render_markdown(session)
    assert re.search(r"^> Reloaded: running config\.toml\.$", out, re.MULTILINE)
    assert re.search(r"^> Changed: assistant\.model\.$", out, re.MULTILINE)
    assert out.index("done") < out.index("> Reloaded")


def test_a_scheduled_runs_task_is_named_in_the_header():
    session = _session([{"role": "user", "content": "run"}], {"task_id": "nightly-digest"})
    assert "nightly-digest" in render_markdown(session).split("## Turn")[0]


def test_a_mid_turn_message_is_exported_inside_the_turn_it_was_sent_into():
    """One turn, not two: a message sent into a running turn has no turn of its own, and a heading
    for it would claim the answer below it was a reply to it."""
    session = _session(
        [
            {"role": "user", "content": "summarize the log"},
            {"role": "user", "content": "use the cache"},
            {"role": "assistant", "content": "done"},
        ],
        {"messages": {"0": [1]}},
    )
    out = render_markdown(session)
    assert out.count("## Turn ") == 1
    assert "**User (mid-turn):** use the cache" in out


def test_an_inbox_item_is_attributed_to_the_user_who_sent_it():
    """Its own label rather than ``loop``'s italic machine note: these are a person's words, and the
    export says so for the reason the page gives this row the foreground colour."""
    assert _render_item({"type": "inbox", "text": "use the cache"}, None) == ["**User (mid-turn):** use the cache"]


def test_an_agent_sent_inbox_item_is_not_signed_by_the_user():
    """The label is the one place this export states who spoke, so it has to read the item rather
    than assume: one of the turn's own agents can send a mid-turn message too, and signing a
    worker's note "User" is the impersonation the provenance tag exists to stop."""
    item = {"type": "inbox", "text": "look at the index", "from": "agent"}
    assert _render_item(item, None) == ["**Agent (mid-turn):** look at the index"]


def test_an_agent_message_is_exported_as_agent_sent_end_to_end():
    """Through ``replay_items`` rather than from a hand-written item, because the flag the renderer
    reads has to be the one the tagged message produces."""
    session = _session(
        [
            {"role": "user", "content": "summarize the log"},
            {"role": "user", "content": "look at the index", PROVENANCE_KEY: PROVENANCE_AGENT},
            {"role": "assistant", "content": "done"},
        ],
        {"messages": {"0": [1]}},
    )
    out = render_markdown(session)
    assert out.count("## Turn ") == 1
    assert "**Agent (mid-turn):** look at the index" in out
    assert "User (mid-turn)" not in out


def test_a_mixed_sent_inbox_item_is_not_signed_by_the_user_either():
    """A delivery that joined the user's own words with an agent's is not one the tag can call
    ``PROVENANCE_AGENT`` (that would claim none of it is the user's, which is false), but it is not
    the user's words alone either, and signing the whole of it "User" would credit an agent's half to
    the user: the same impersonation the ``agent``-only case exists to stop, by a different route."""
    item = {"type": "inbox", "text": "use the cache\n\n[message from researcher#1] and the index", "from": "mixed"}
    assert _render_item(item, None) == [
        "**Mixed (mid-turn):** use the cache\n\n[message from researcher#1] and the index"
    ]


def test_a_mixed_message_is_exported_as_mixed_not_user_end_to_end():
    """Through ``replay_items`` rather than from a hand-written item, the same way the agent-only
    case is pinned end to end, so the flag asserted here is the one ``PROVENANCE_MIXED`` actually
    produces rather than one this test assumes."""
    session = _session(
        [
            {"role": "user", "content": "summarize the log"},
            {
                "role": "user",
                "content": "use the cache\n\n[message from researcher#1] and the index",
                PROVENANCE_KEY: PROVENANCE_MIXED,
            },
            {"role": "assistant", "content": "done"},
        ],
        {"messages": {"0": [1]}},
    )
    out = render_markdown(session)
    assert out.count("## Turn ") == 1
    assert "**Mixed (mid-turn):** use the cache\n\n[message from researcher#1] and the index" in out
    assert "**User (mid-turn):**" not in out


def test_render_item_names_an_artifact_by_its_filename_and_reference():
    item = {"type": "artifact", "url": "/images/a.png", "filename": "cat.png", "mime": "image/png"}
    assert _render_item(item, None) == ["_[image: cat.png (/images/a.png)]_"]


def test_render_item_names_a_non_image_artifact_as_a_file():
    item = {"type": "artifact", "url": "/download/x.pdf", "filename": "x.pdf", "mime": "application/pdf"}
    assert _render_item(item, None) == ["_[file: x.pdf (/download/x.pdf)]_"]


def test_an_ending_renders_as_one_italic_line_inside_its_turn_and_a_request_renders_nothing():
    session = _session(
        [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "partial"},
        ],
        {
            "requests": {
                "0": {
                    "entry_run_id": "e",
                    "calls": [{"run_id": "e", "parent_run_id": None, "round": 0, "endpoint": "m"}],
                    "endings": [
                        {
                            "run_id": "e",
                            "parent_run_id": None,
                            "agent": "assistant",
                            "ended_by": "wrap_up",
                            "round": 10,
                            "max_iterations": 10,
                            "error": None,
                        }
                    ],
                }
            }
        },
    )
    out = render_markdown(session)
    assert "_[ended: tool-use limit of 10 rounds reached; answered on a forced wrap-up call]_" in out
    assert out.index("partial") < out.index("_[ended:")
    assert "unrendered" not in out


def test_turn_headings_skip_a_mid_turn_message():
    session = _session(
        [
            {"role": "user", "content": "one"},
            {"role": "user", "content": "typed while it ran"},
            {"role": "assistant", "content": "a"},
            {"role": "user", "content": "two"},
            {"role": "assistant", "content": "b"},
        ],
        {"messages": {"0": [1]}},
    )
    out = render_markdown(session)
    assert "## Turn 1" in out and "## Turn 2" in out and "## Turn 3" not in out


def test_system_prompt_of_reads_both_payload_shapes():
    from kokua.transcript_export import system_prompt_of

    assert system_prompt_of({"system": "be brief", "messages": []}) == "be brief"
    assert system_prompt_of({"system": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}) == "a\n\nb"
    assert (
        system_prompt_of({"messages": [{"role": "system", "content": "be kind"}, {"role": "user", "content": "x"}]})
        == "be kind"
    )
    assert system_prompt_of({"prompt": "raw"}) is None


def _call(run_id, agent, round_, payload_ref, **extra):
    call = {
        "run_id": run_id,
        "parent_run_id": None,
        "agent": agent,
        "round": round_,
        "provider": "anthropic",
        "endpoint": "https://api.example/v1/messages",
        "model": "m",
        "payload_ref": payload_ref,
        "stop_reason": "end_turn",
        "response_ref": None,
        "error": None,
    }
    call.update(extra)
    return call


def _save(tmp_path, payload):
    import json

    from kokua import payloads

    return payloads.save_text(tmp_path, json.dumps(payload))


def test_system_prompts_appear_when_first_seen_and_when_changed(tmp_path):
    first = _save(tmp_path, {"system": "be brief", "messages": []})
    changed = _save(tmp_path, {"system": "be verbose", "messages": []})
    messages = []
    requests = {}
    for turn, ref in enumerate([first, first, changed]):
        requests[str(len(messages))] = {
            "entry_run_id": f"e{turn}",
            "calls": [_call(f"e{turn}", "assistant", 0, ref)],
            "endings": [],
        }
        messages += [{"role": "user", "content": f"q{turn}"}, {"role": "assistant", "content": f"a{turn}"}]
    session = _session(messages, {"requests": requests})
    out = render_markdown(session, payloads_path=tmp_path)
    assert out.count("**System prompt (assistant):**") == 2
    assert out.index("be brief") < out.index("## Turn 2") < out.index("be verbose")
    assert "be brief" not in render_markdown(session)


def test_system_prompts_are_tracked_per_agent_and_a_missing_payload_is_skipped(tmp_path):
    ref = _save(tmp_path, {"system": "same text", "messages": []})
    session = _session(
        [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}],
        {
            "requests": {
                "0": {
                    "entry_run_id": "e",
                    "calls": [
                        _call("e", "assistant", 0, ref),
                        _call("w", "worker", 0, ref, parent_run_id="e"),
                        _call("x", "other", 0, "/payloads/" + "0" * 64),
                        _call("y", "none", 0, None),
                    ],
                    "endings": [],
                }
            }
        },
    )
    out = render_markdown(session, payloads_path=tmp_path)
    assert "**System prompt (assistant):**" in out
    assert "**System prompt (worker):**" in out
    assert "(other)" not in out and "(none)" not in out


def _two_turn_session(tmp_path):
    request_ref = _save(tmp_path, {"system": "sys", "messages": [{"role": "user", "content": "```x```"}]})
    response_ref = _save(tmp_path, {"text": "the answer", "thinking": "hmm", "tool_calls": [{"name": "f"}]})
    return _session(
        [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "one"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "two"},
        ],
        {
            "requests": {
                "2": {
                    "entry_run_id": "e",
                    "calls": [
                        _call("w", "worker", 0, None, parent_run_id="e", endpoint=None),
                        _call("e", "assistant", 0, request_ref, response_ref=response_ref),
                    ],
                    "endings": [
                        {
                            "run_id": "e",
                            "parent_run_id": None,
                            "agent": "assistant",
                            "ended_by": "answered",
                            "round": 0,
                            "max_iterations": 10,
                            "error": None,
                        }
                    ],
                }
            }
        },
    )


def test_turn_markdown_lists_runs_entry_first_with_request_and_response(tmp_path):
    from kokua.transcript_export import render_turn_markdown

    out = render_turn_markdown(_two_turn_session(tmp_path), 2, payloads_path=tmp_path)
    assert "turn 2" in out.splitlines()[0]
    assert "second" in out
    assert out.index("### assistant · round 1") < out.index("### worker · round 1")
    assert '"system": "sys"' in out
    assert "````json" in out  # the payload holds a fence of its own
    assert "the answer" in out and "hmm" in out
    assert "no wire request" in out
    assert "_not captured_" in out  # the worker's null payload_ref
    assert "_[ended: answered at round 1 of 10]_" in out


def test_turn_markdown_survives_an_unreadable_payload(tmp_path):
    from kokua.transcript_export import render_turn_markdown

    session = _two_turn_session(tmp_path)
    session.metadata["requests"]["2"]["calls"][1]["payload_ref"] = "/payloads/" + "0" * 64
    out = render_turn_markdown(session, 2, payloads_path=tmp_path)
    assert out.count("_not captured_") >= 2


def test_turn_markdown_says_when_the_turn_recorded_no_calls(tmp_path):
    from kokua.transcript_export import render_turn_markdown

    out = render_turn_markdown(_two_turn_session(tmp_path), 1, payloads_path=tmp_path)
    assert out.endswith("**User:** first\n\n_No model calls were recorded for this turn._\n")


def test_turn_markdown_rejects_a_turn_out_of_range(tmp_path):
    import pytest

    from kokua.transcript_export import render_turn_markdown

    with pytest.raises(ValueError, match="turns 1 to 2"):
        render_turn_markdown(_two_turn_session(tmp_path), 5, payloads_path=tmp_path)
    with pytest.raises(ValueError, match="no turns"):
        render_turn_markdown(_session([], {}), 1, payloads_path=tmp_path)


def test_turn_markdown_fences_a_response_containing_backticks_and_tolerates_odd_types(tmp_path):
    from kokua.transcript_export import render_turn_markdown

    session = _two_turn_session(tmp_path)
    calls = session.metadata["requests"]["2"]["calls"]
    calls[1]["response_ref"] = _save(tmp_path, {"text": "```py\nx\n```", "thinking": 7, "tool_calls": None})
    out = render_turn_markdown(session, 2, payloads_path=tmp_path)
    assert "````\n```py\nx\n```\n````" in out
    assert "\n7\n" in out


@pytest.mark.parametrize("tag", [PROVENANCE_OPENING, PROVENANCE_OPENING_MESSAGE])
def test_export_heads_opening_as_kokua(tag):
    session = _session(
        [
            {"role": "user", "content": "Use the `about-you` skill to begin.", PROVENANCE_KEY: tag},
            {"role": "assistant", "content": "Hello!"},
        ]
    )

    out = render_markdown(session)

    assert "**Kokua (opening):** Use the `about-you` skill to begin." in out
    assert "**User:**" not in out


@pytest.mark.parametrize("tag", [PROVENANCE_OPENING, PROVENANCE_OPENING_MESSAGE])
def test_a_single_turn_export_heads_an_opening_as_kokua(tag, tmp_path):
    session = _session(
        [
            {"role": "user", "content": "Use the `about-you` skill to begin.", PROVENANCE_KEY: tag},
            {"role": "assistant", "content": "Hello!"},
        ]
    )

    out = render_turn_markdown(session, 1, payloads_path=tmp_path)

    assert "**Kokua (opening):** Use the `about-you` skill to begin." in out


_BACKGROUND_SESSION = (
    [
        {
            "role": "user",
            "content": '[Background task bg-1 "r" finished]\nX is fine.',
            PROVENANCE_KEY: PROVENANCE_BACKGROUND,
        },
        {"role": "assistant", "content": "X checks out."},
    ],
    {"background": {"0": {"handle": "bg-1", "label": "r", "outcome": "answer", "request": "research X"}}},
)


def test_export_names_a_background_result_by_its_task():
    out = render_markdown(_session(*_BACKGROUND_SESSION))

    assert '**Background task bg-1 (r):** [Background task bg-1 "r" finished]' in out
    assert "**User:**" not in out


def test_a_single_turn_export_names_a_background_result_by_its_task(tmp_path):
    out = render_turn_markdown(_session(*_BACKGROUND_SESSION), 1, payloads_path=tmp_path)

    assert '**Background task bg-1 (r):** [Background task bg-1 "r" finished]' in out


def test_export_renders_a_welcome_note_as_kokuas_with_no_messages():
    session = Session(key="w" * 32, metadata={"title": "Welcome to Kokua", "welcome": {"text": "Hello there."}})

    text = render_markdown(session)

    assert "**Kokua:**" in text and "Hello there." in text
    assert "no messages" not in text


def _composed(typed="read this", name="r.pdf", body="secretword in the body"):
    from kokua.attachments import Attachment, compose

    return compose(
        typed, [Attachment(name=name, src="/attachments/" + "e" * 64 + ".pdf", text=body, total_chars=len(body))]
    )


def test_export_shows_a_document_as_a_placeholder_and_never_its_text(tmp_path):
    session = _session([{"role": "user", "content": _composed()}, {"role": "assistant", "content": "done"}])

    out = render_markdown(session)

    assert "read this" in out
    assert "_[document: r.pdf (/attachments/" in out
    assert "secretword" not in out
    assert "secretword" not in render_turn_markdown(session, 1, payloads_path=tmp_path)


def _gated_session():
    call = {"id": "toolu_1", "function": {"name": "run_command", "arguments": '{"command": "pytest"}'}}
    decision = {"agent": "assistant", "tool": "compute.run_command", "ts": "2026-12-10T09:00:00"}
    worker_events = [
        {"id": "w-1", "role": "coder", "task": "fix it", "status": "running"},
        {
            "id": "w-1",
            "append": {"kind": "tool", "name": "write_file", "arguments": {"path": "a.py"}, "call_id": "toolu_w"},
        },
        {"id": "w-1", "status": "done", "append": {"kind": "answer", "text": "Fixed."}},
    ]
    spawn = {
        "id": "s1",
        "function": {"name": "spawn_subagent", "arguments": '{"agent_type": "coder", "task": "fix it"}'},
    }
    return _session(
        [
            {"role": "user", "content": "run the tests"},
            {"role": "assistant", "content": "", "tool_calls": [call, spawn]},
            {"role": "tool", "tool_call_id": "toolu_1", "content": "3 passed"},
            {"role": "tool", "tool_call_id": "s1", "content": "Fixed."},
            {"role": "assistant", "content": "All green."},
        ],
        {
            "subagent": {"0": worker_events},
            "approvals": {
                "0": {
                    "toolu_1": [
                        {
                            **decision,
                            "by": "reviewer",
                            "outcome": "allowed",
                            "model": "ollama:b",
                            "reason": "runs the test suite.",
                        },
                    ],
                    "toolu_w": [
                        {
                            **decision,
                            "agent": "coder",
                            "tool": "fs_write.write_file",
                            "by": "user",
                            "outcome": "allowed",
                        }
                    ],
                }
            },
        },
    )


def test_only_a_full_export_shows_decisions():
    """The default export is what was said and done; who allowed each call is evidence for a full one."""
    session = _gated_session()
    full = render_markdown(session, max_payload_chars=None)
    assert "_Approval: ollama:b auto-approved this call: runs the test suite._" in full
    assert full.index("3 passed") < full.index("_Approval: ollama:b")
    # Not under its own tool, so it names the call it is about.
    assert "_Approval: you allowed coder's `fs_write.write_file` call._" in full

    default = render_markdown(session)
    assert "Approval" not in default
    assert "unrendered" not in default
    # A decision skipped by the default export leaves no blank line where it would have been.
    without = dict(session.metadata)
    del without["approvals"]
    assert default == render_markdown(_session(session.messages, without))


def test_a_decision_under_another_call_of_the_same_name_is_not_this_call():
    """A spawn whose card never opened replays as a plain call, and the next spawn's decision goes just
    before that spawn's card, so it lands right under the first: same name, different call."""
    spawn_args = '{"agent_type": "coder", "task": "%s"}'
    first = {"id": "s1", "function": {"name": "spawn_subagent", "arguments": spawn_args % "never opened"}}
    second = {"id": "s2", "function": {"name": "spawn_subagent", "arguments": spawn_args % "fix it"}}
    decision = {"agent": "assistant", "tool": "core.spawn_subagent", "ts": "2026-12-10T09:00:00", "by": "user"}
    session = _session(
        [
            {"role": "user", "content": "fix it"},
            {"role": "assistant", "content": "", "tool_calls": [first, second]},
            {"role": "tool", "tool_call_id": "s1", "content": "no card"},
            {"role": "tool", "tool_call_id": "s2", "content": "Fixed."},
        ],
        {
            "subagent": {
                "0": [
                    {"id": "w-1", "role": "coder", "task": "fix it", "status": "running"},
                    {"id": "w-1", "status": "done", "append": {"kind": "answer", "text": "Fixed."}},
                ]
            },
            "approvals": {"0": {"s2": [{**decision, "outcome": "denied"}]}},
        },
    )

    full = render_markdown(session, max_payload_chars=None)

    assert "this call" not in full
    assert "_Approval: you denied assistant's `core.spawn_subagent` call._" in full


def test_each_kind_of_decision_has_its_own_line():
    base = {"type": "approval_record", "agent": "assistant", "tool": "compute.run_command", "name": "run_command"}
    cases = [
        ({"by": "user", "outcome": "allowed"}, "_Approval: you allowed this call._"),
        ({"by": "user", "outcome": "denied"}, "_Approval: you denied this call._"),
        (
            {"by": "reviewer", "outcome": "escalated", "model": "ollama:b", "reason": "deletes files"},
            "_Approval: ollama:b asked you to approve this call: deletes files._",
        ),
        (
            {"by": "unattended", "outcome": "denied"},
            "_Approval: denied, because nobody was there to approve this call._",
        ),
        (
            {"by": "stopped", "outcome": "denied"},
            "_Approval: not run: the turn stopped before this call ran._",
        ),
    ]
    for event, line in cases:
        assert _approval_line({**base, **event}, beneath=True) == line
    assert _approval_line({**base, "by": "user", "outcome": "denied"}, beneath=False) == (
        "_Approval: you denied assistant's `compute.run_command` call._"
    )


@pytest.mark.parametrize(
    ("record", "speaker"),
    [
        ({"source": "timer", "handle": "wake-1", "label": "check the agent"}, "Wake-up wake-1 (check the agent)"),
        ({"source": "task", "handle": "wake-1", "label": "digest"}, "Scheduled task (digest)"),
    ],
)
def test_an_export_names_a_wake_up_by_what_it_is(record, speaker):
    from kokua.core.messages import background_attribution
    from kokua.transcript_export import _speaker

    assert _speaker(background_attribution(record)) == speaker
