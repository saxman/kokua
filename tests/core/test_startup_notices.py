"""The startup notices, computed from a config without starting an assistant. How each is worded and when it
appears is covered through a real start, in tests/core/test_approval.py."""

from __future__ import annotations

from types import SimpleNamespace

from kokua.config import AssistantConfig
from kokua.config.schema import AgentConfig, DocumentCollectionConfig
from kokua.core import approval
from kokua.core.agents import build_registry
from kokua.core.startup_notices import startup_notices


def _config(tmp_path) -> AssistantConfig:
    return AssistantConfig(
        data_dir=tmp_path,
        agents={"assistant": AgentConfig(available=["documents", "profile"])},
        document_collections=[DocumentCollectionConfig("vault", tmp_path / "vault", writable=True)],
        default_confirm=[],
        default_review=[],
    )


def _state(config):
    return SimpleNamespace(
        config=config,
        registry=build_registry(config),
        tools_by_toolset={},
        skill_manager=SimpleNamespace(skills={}),
    )


def test_notices_come_in_a_fixed_order(tmp_path):
    config = _config(tmp_path)
    notices = list(startup_notices(config, _state(config)))
    assert notices[0].startswith("Document writes are not gated for 'assistant'")
    assert notices[1].startswith("Profile writes are not gated for 'assistant'")


def test_a_notice_that_cannot_be_computed_does_not_stop_the_next(tmp_path, monkeypatch):
    def broken(*_):
        raise RuntimeError("no")

    monkeypatch.setattr(approval, "ungated_document_writes", broken)
    config = _config(tmp_path)
    assert next(startup_notices(config, _state(config))).startswith("Profile writes are not gated")
