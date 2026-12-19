"""Serial gate for local Ollama model calls (8GB VRAM rule).

The AI director (qwen3-janetto-text-v2:latest) and the VLM critic
(qwen3-vl-janetto-v3:latest) must never be
loaded at the same time.  Pipeline calls are already sequential, and this
shared re-entrant lock keeps direct/parallel callers sequential too.  Each
request also sends keep_alive=0 so Ollama unloads the model right after the
single call instead of keeping it resident for the default 5 minutes.
"""
from __future__ import annotations

import threading

MODEL_LOCK = threading.RLock()
KEEP_ALIVE_UNLOAD = 0


def keep_alive_unload():
    """Value sent as keep_alive to unload the model after the call."""
    return KEEP_ALIVE_UNLOAD
