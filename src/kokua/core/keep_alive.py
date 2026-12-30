"""How long an Ollama server keeps a model loaded after Kokua uses it.

Applied to every client Kokua uses, titles and reviews included, because the server restarts a model's
unload timer on each request from whatever that request says. One client left out would undo the setting
for the model it shares with the others.
"""

from __future__ import annotations

from typing import Optional


def apply_keep_alive(client, seconds: Optional[int]) -> None:
    """Set ``seconds`` on ``client``, or do nothing when it is None or the provider has no such setting.

    Set on a built client, and not passed to its constructor, so that a spawned worker's client, which AIMU
    builds, takes the same path as the rest.
    """
    if seconds is not None and hasattr(client, "model_keep_alive_seconds"):
        client.model_keep_alive_seconds = seconds
