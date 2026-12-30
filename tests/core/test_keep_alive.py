"""`[assistant].model_keep_alive_seconds` reaches every client Kokua uses.

Each path is checked on the client AIMU builds, because one left out restarts the shared model's unload timer from the
server's setting and undoes this one.
"""

from __future__ import annotations

import aimu
import pytest
from aimu import aio

from kokua.config import AssistantConfig
from kokua.core import agents, auto_approval
from kokua.core.build import build_model_client
from kokua.core.keep_alive import apply_keep_alive

# By name, so these are the functions themselves: conftest stubs the module's attributes in every test.
from kokua.core.titles import summarize_conversation_title, summarize_title
from kokua.toolsets import aimu_agents
from kokua.workflows import critics
from kokua.workflows.planning import critics as planning_critics

MODEL = "ollama:qwen3:8b"


class _Reached(Exception):
    """Raised in place of the model call, once the client has been built."""


@pytest.fixture
def config(tmp_path):
    return AssistantConfig(data_dir=tmp_path, model=MODEL, model_keep_alive_seconds=-1)


@pytest.fixture
def built(monkeypatch):
    """Every client AIMU's two factories build, each refusing to reach a server."""
    clients: list = []

    def recording(factory):
        def build(*args, **kwargs):
            client = factory(*args, **kwargs)

            async def refuse(*args, **kwargs):
                raise _Reached

            client.chat = refuse
            clients.append(client)
            return client

        return build

    monkeypatch.setattr(aio, "client", recording(aio.client))
    monkeypatch.setattr(aimu, "client", recording(aimu.client))
    return clients


def _keep_alives(clients) -> list:
    return [client.model_keep_alive_seconds for client in clients]


def test_an_agents_client(config, built):
    build_model_client(config, "system", config.entry_agent)
    assert _keep_alives(built) == [-1]


def test_an_approval_reviewers_client(config, built):
    auto_approval._build_client(config.reviewer_for("approval"))
    assert _keep_alives(built) == [-1]


async def test_both_title_clients(config, built):
    await summarize_title(MODEL, "plan a trip", model_keep_alive_seconds=-1)
    await summarize_conversation_title(MODEL, "user: plan a trip", model_keep_alive_seconds=-1)
    assert _keep_alives(built) == [-1, -1]


async def test_every_planning_reviewers_client(config, built, monkeypatch):
    async def no_run(self, *args, **kwargs):
        raise _Reached

    monkeypatch.setattr(critics.aio.Agent, "run", no_run)
    plan, result = config.reviewer_for("plan"), config.reviewer_for("result")
    for review in (
        planning_critics.review_plan(plan, "request", "plan"),
        planning_critics.review_result(result, "request", "plan", "answer"),
        planning_critics.stream_plan_review(plan, "request", "plan"),
        planning_critics.stream_result_review(result, "request", "plan", "answer"),
    ):
        with pytest.raises(_Reached):
            await review
    assert _keep_alives(built) == [-1] * 4


def test_a_workers_client(config):
    """AIMU builds this one, so it can only be set once the client arrives."""
    client = aio.client(MODEL)
    worker = {"system_message": "Look things up.", "tools": [], "tool_approval": None, "inbox": None}
    agents.build_worker("researcher", worker, client, config)
    assert client.model_keep_alive_seconds == -1


def test_a_prebuilt_agents_client(config, built, monkeypatch):
    class Prebuilt:
        def __init__(self, client, **kwargs):
            pass

        def run(self, task):
            return "done"

    monkeypatch.setattr(aimu_agents, "CodeReviewAgent", Prebuilt)
    tools = {tool.__name__: tool for tool in aimu_agents.build(config)}
    assert tools["code_review"]("x = 1") == "done"
    assert _keep_alives(built) == [-1]


def test_unset_leaves_the_client_sending_nothing(config, built):
    config.model_keep_alive_seconds = None
    build_model_client(config, "system", config.entry_agent)
    assert _keep_alives(built) == [None]


def test_a_provider_without_the_setting_is_left_alone():
    client = aio.client("ollama-openai:qwen3:8b")
    apply_keep_alive(client, -1)
    assert not hasattr(client, "model_keep_alive_seconds")
