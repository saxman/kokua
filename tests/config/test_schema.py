"""AssistantConfig: the derived paths and defaults."""

from __future__ import annotations


import pytest

from kokua.cli import build_arg_parser, resolve_config
from kokua.config import AssistantConfig
from kokua.config.schema import ALL_TOOLSETS, AgentConfig, ResolvedReviewer, ReviewerConfig


def test_sessions_path_under_data_dir(tmp_path):
    cfg = AssistantConfig(data_dir=tmp_path)
    assert cfg.sessions_path == tmp_path / "sessions.json"


def test_logs_path_under_data_dir(tmp_path):
    cfg = AssistantConfig(data_dir=tmp_path)
    assert cfg.logs_path == tmp_path / "logs"


def test_task_runs_path_is_under_data_dir(tmp_path):
    cfg = AssistantConfig(data_dir=tmp_path)
    assert cfg.task_runs_path == tmp_path / "task_runs.json"


def test_default_confirm_tools():
    """The code-level default gates the eight tools the shipped example does, and the example covers
    the same eight by splitting them across the pair: the three that install something to run later
    and the two document writers ask the user, and the three that act once ask a reviewer first. Both
    ask before every document write, since a collection can be a folder the user keeps outside Kokua,
    so a config with no [assistant.tools] table must not be the one that writes into it unprompted. The
    shipped example also gates `lifecycle`, `profile.update_profile`, `memory.edit_topic`, and `fs`, toolsets
    a config may not declare."""
    six = [
        "skills.add_skill_script",
        "mcp.add_mcp_server",
        "compute.execute_python",
        "compute.run_command",
        "fs_write",
        "config.update_config",
    ]
    document_writes = [
        "documents.save_document",
        "documents.edit_document",
        "documents.delete_document",
        "documents.add_document_collection",
    ]
    assert AssistantConfig().default_confirm == six + document_writes
    assert AssistantConfig().default_review == []
    shipped = resolve_config(build_arg_parser().parse_args([]))
    assert shipped.default_confirm == [
        "skills.add_skill_script",
        "mcp.add_mcp_server",
        "config.update_config",
        "profile.update_profile",
        "memory.edit_topic",
        "documents.save_document",
        "documents.edit_document",
        "documents.delete_document",
        "documents.add_document_collection",
        "fs",
        "lifecycle",
    ]
    assert shipped.default_review == ["compute.run_command", "compute.execute_python", "fs_write"]
    assert sorted(shipped.default_confirm + shipped.default_review) == sorted(
        six + document_writes + ["lifecycle", "profile.update_profile", "memory.edit_topic", "fs"]
    )


# --- the default model: one resolution, carrying whatever the string carries ----------


def _stub_resolver(monkeypatch, value="ollama:qwen3.8:27b@http://gpu-box:11434"):
    """Stand in for AIMU's default resolver, recording how it was called."""
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        return value

    monkeypatch.setattr("aimu.models.resolve_default_text_model", fake)
    return calls


def test_default_model_prefers_what_the_file_declares(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    cfg = AssistantConfig(model="ollama:qwen3:8b")
    assert cfg.default_model == "ollama:qwen3:8b"
    assert calls == [], "a declared default must not be second-guessed by a probe"


def test_default_model_keeps_the_endpoint_aimu_resolved(monkeypatch):
    """The regression this property exists for.

    With [assistant].model unset the default comes from AIMU_LANGUAGE_MODEL, which may carry an
    ``@base_url``. Recovering it from a built client instead returns a resolved enum, which cannot
    hold an endpoint, so every sub-agent Kokua rebuilt from that answer ran against the provider
    default while the entry agent talked to the override.
    """
    _stub_resolver(monkeypatch)
    assert AssistantConfig().default_model == "ollama:qwen3.8:27b@http://gpu-box:11434"


def test_default_model_skips_the_huggingface_probe(monkeypatch):
    """Kokua builds async clients, and the aio surface cannot construct an in-process ``hf:`` model
    from a string, so a default resolved with the HuggingFace cache included could name a model no
    agent here can be built on."""
    calls = _stub_resolver(monkeypatch)
    AssistantConfig().default_model
    assert calls == [{"include_hf_cache": False}]


def test_default_model_is_resolved_once_per_config(monkeypatch):
    """Cached, because the fallback path probes a local server over HTTP and compose_subagent asks
    for the default on every call."""
    calls = _stub_resolver(monkeypatch)
    cfg = AssistantConfig()
    assert cfg.default_model == cfg.default_model
    assert len(calls) == 1


def test_model_for_falls_back_to_the_resolved_default(monkeypatch):
    """``model_for`` is total: with nothing declared anywhere it still answers with a string, so no
    caller has to reconstruct the default from somewhere lossier."""
    _stub_resolver(monkeypatch)
    cfg = AssistantConfig(agents={"assistant": AgentConfig()}, entry_agent="assistant")
    assert cfg.model_for("assistant") == "ollama:qwen3.8:27b@http://gpu-box:11434"


# --- reviewers: a persona resolved from the [reviewers.*] table and the [assistant] tiers -------


def test_reviewer_for_falls_back_to_assistant_tiers():
    config = AssistantConfig(model="ollama:a", thinking="high", generation={"temperature": 0.7})
    resolved = config.reviewer_for("plan")
    assert resolved == ResolvedReviewer(
        name="plan",
        model="ollama:a",
        thinking="high",
        generation={"temperature": 0.7},
        system_message="",
        request_timeout_seconds=600.0,
        model_keep_alive_seconds=None,
    )


def test_reviewer_for_carries_the_assistant_request_timeout():
    """A reviewer has no timeout of its own: a stalled reviewer holds a turn exactly as a stalled agent does."""
    assert AssistantConfig(request_timeout_seconds=42).reviewer_for("plan").request_timeout_seconds == 42


def test_reviewer_for_prefers_its_own_declaration():
    config = AssistantConfig(
        model="ollama:a",
        thinking="high",
        generation={"temperature": 0.7, "context_length": 32768},
        reviewers={
            "plan": ReviewerConfig(
                model="ollama:b", thinking=False, generation={"temperature": 0.0}, system_message="judge it"
            )
        },
    )
    resolved = config.reviewer_for("plan")
    assert resolved.model == "ollama:b"
    assert resolved.thinking is False
    # Merged per key, like generation_for: the reviewer wanted a colder temperature, not a smaller window.
    assert resolved.generation == {"temperature": 0.0, "context_length": 32768}
    assert resolved.system_message == "judge it"


def test_reviewer_generation_is_a_fresh_dict_per_call():
    config = AssistantConfig(model="ollama:a", generation={"temperature": 0.7})
    first = config.reviewer_for("plan").generation
    first["temperature"] = 1.0
    assert config.reviewer_for("plan").generation == {"temperature": 0.7}


def test_approval_entries_for_a_declared_agent_and_the_default():
    config = AssistantConfig(
        agents={
            "coder": AgentConfig(available=["compute"], confirm=["compute.run_command"], review=[]),
            "researcher": AgentConfig(available=["web"]),
        },
        default_confirm=["fs_write"],
        default_review=["compute.run_command"],
    )
    assert config.approval_entries_for("coder") == (["compute.run_command"], [], "[agents.coder.tools]")
    assert config.approval_entries_for("researcher") == (["fs_write"], ["compute.run_command"], "[assistant.tools]")
    assert config.approval_entries_for("composed:x") == (["fs_write"], ["compute.run_command"], "[assistant.tools]")


def test_the_sentinel_refuses_iteration():
    with pytest.raises(TypeError, match="available_for"):
        list(ALL_TOOLSETS)


def test_the_sentinel_reprs_as_all():
    assert repr(ALL_TOOLSETS) == "all"


def test_copying_or_pickling_a_config_keeps_the_sentinel_identical():
    import copy
    import pickle

    agent = AgentConfig(available=ALL_TOOLSETS, resident=["time"])
    assert copy.copy(agent).available is ALL_TOOLSETS
    assert copy.deepcopy(agent).available is ALL_TOOLSETS
    assert pickle.loads(pickle.dumps(agent)).available is ALL_TOOLSETS
