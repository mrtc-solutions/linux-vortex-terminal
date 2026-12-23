"""Resource-aware execution of one local model at a time.

``infer`` is the only place where an orchestrated model is loaded or run. It
checks memory before every load, unloads the previous model when needed, keeps
the context and output bounded, and returns real metrics.
"""
from __future__ import annotations

import threading
import time
from typing import Any

try:
    from . import local_registry as registry
    from .evidence import estimate_tokens
    from .local_models import canonical_name
    from .ollama_client import GATE, OllamaClient, OllamaError
    from .router import _read_meminfo
except ImportError:  # pragma: no cover - direct module import
    from models import local_registry as registry  # type: ignore
    from models.evidence import estimate_tokens  # type: ignore
    from models.local_models import canonical_name  # type: ignore
    from models.ollama_client import GATE, OllamaClient, OllamaError  # type: ignore
    from models.router import _read_meminfo  # type: ignore

BASE_CONTEXT = 2048


def available_mb() -> int | None:
    value = _read_meminfo().get("MemAvailable")
    return int(value / 1024) if value else None


def known_models(settings: dict[str, Any]) -> set[str]:
    """Models Vortex may unload. Models loaded by other programs are left alone."""
    keys = ("model_primary", "model_planner", "model_fast", "model_specialist", "local_primary_model")
    return {str(settings.get(key) or "").lower() for key in keys} - {""}


def unload_others(client: OllamaClient, settings: dict[str, Any], keep: str) -> list[str]:
    released = []
    mine = known_models(settings)
    for row in client.ps():
        name = row["name"]
        if name.lower() != keep.lower() and (canonical_name(name) or name.lower() in mine):
            client.unload(name)
            released.append(name)
    return released


def choose_context(settings: dict[str, Any], prompt_tokens: int, output_tokens: int, model_limit: Any) -> int:
    """2048 by default; grow only when the prompt needs it and the operator allows it."""
    limit = int(settings.get("local_ai_context_tokens") or BASE_CONTEXT)
    needed = prompt_tokens + output_tokens + 64
    context = min(limit, BASE_CONTEXT if needed <= BASE_CONTEXT else 4096)
    if isinstance(model_limit, int) and model_limit > 0:
        context = min(context, model_limit)
    if needed > context:
        raise OllamaError("too_large", f"The task needs about {needed} tokens, but the context limit is {context}. Shorten the evidence or raise the context limit.")
    return context


def prepare(store: Any, client: OllamaClient, settings: dict[str, Any], model: dict[str, Any], context: int) -> dict[str, Any]:
    """Make room for ``model`` and refuse a load that would exhaust RAM."""
    details = dict(model.get("details") or {})
    raw = registry.rows(store).get(model["name"], {}).get("details_json") or "{}"
    details = registry.json.loads(raw) or details
    memory = registry.memory_estimate(details, model.get("size_bytes"), context)
    released = unload_others(client, settings, model["name"])
    loaded = any(row["name"].lower() == model["name"].lower() and int(row.get("context_length") or context) >= context for row in client.ps())
    free = available_mb()
    reserve = int(settings.get("local_ai_memory_reserve_mb") or 1024)
    record = {**memory, "available_before_mb": free, "reserve_mb": reserve, "already_loaded": loaded, "unloaded": released}
    if not loaded and free is not None:
        required = memory["required_mb"]
        if required is None:
            minimum_free = reserve + registry.RUNTIME_OVERHEAD_MB
            if free < minimum_free:
                for _ in range(10 if released else 0):
                    time.sleep(0.2)
                    free = available_mb()
                    if free is not None and free >= minimum_free:
                        record["available_before_mb"] = free
                        return record
                raise OllamaError("memory", f"{model['name']} memory size is unknown, and only {free} MB is available (need at least {minimum_free} MB including the {reserve} MB reserve). The model was not loaded.")
        elif free - required < reserve:
            # Give the kernel a moment to return pages from a model just unloaded.
            for _ in range(10 if released else 0):
                time.sleep(0.2)
                free = available_mb()
                if free is not None and free - required >= reserve:
                    record["available_before_mb"] = free
                    return record
            raise OllamaError("memory", f"{model['name']} needs about {required} MB, but {free} MB is available and {reserve} MB must stay free. The model was not loaded.")
    return record


def infer(store: Any, settings: dict[str, Any], model: dict[str, Any], messages: list[dict[str, str]], *,
          schema: dict[str, Any] | None = None, max_tokens: int | None = None, timeout: float | None = None, deadline: float | None = None,
          cancel: threading.Event | None = None, client: OllamaClient | None = None,
          keep_alive: Any = None, on_token: Any = None) -> dict[str, Any]:
    """Run one bounded inference and return text, metrics, and memory facts.

    ``timeout`` starts when this model gets its turn: waiting for another
    inference is not its fault. ``deadline`` (monotonic) also covers the wait.
    """
    client = client or registry.client_for(settings)
    output = int(max_tokens or settings.get("local_ai_max_output_tokens") or 384)
    limit = float(timeout or settings.get("local_ai_timeout_seconds") or 180)
    prompt_tokens = sum(estimate_tokens(item["content"]) + 8 for item in messages)
    context = choose_context(settings, prompt_tokens, output, (model.get("details") or {}).get("context_length"))
    thinking = "thinking" in ((model.get("details") or {}).get("ollama_capabilities") or [])
    wait = limit if deadline is None else min(limit, deadline - time.monotonic())
    with GATE.slot(model["name"], wait_seconds=wait, cancel=cancel):
        ends = time.monotonic() + limit
        if deadline is not None:
            ends = min(ends, deadline)
        memory = prepare(store, client, settings, model, context)
        reply = client.chat(
            model["name"], messages, stream=True, format=schema,
            options={"temperature": 0.1, "seed": 7, "num_ctx": context, "num_predict": output, "repeat_penalty": 1.1},
            # Hidden reasoning would spend the small output budget.
            think=False if thinking else None,
            keep_alive=keep_alive if keep_alive is not None else str(settings.get("model_keepalive") or "15m"),
            timeout=max(1.0, ends - time.monotonic()), cancel=cancel, on_token=on_token)
        measured = next((int(row.get("size") or 0) // 1024 ** 2 for row in client.ps() if row["name"].lower() == model["name"].lower()), 0)
    memory["available_after_mb"] = available_mb()
    if measured:
        memory["measured_mb"] = measured
        registry.record_memory(store, model["name"], measured, context)
    return {**reply, "context_tokens": context, "memory": memory}


def load(store: Any, settings: dict[str, Any], name: str) -> dict[str, Any]:
    """Operator-requested load of one model, with the same memory guard."""
    name = registry.require(name)
    client = registry.client_for(settings)
    model = next(row for row in registry.snapshot(store, settings, client=client)["models"] if row["name"] == name)
    if not model["available"]:
        raise ValueError("The model is not installed and verified through Ollama.")
    if not model["enabled"]:
        raise ValueError("The model is disabled.")
    context = choose_context(settings, 0, 64, model["details"].get("context_length"))
    with GATE.slot(name, wait_seconds=10):
        memory = prepare(store, client, settings, model, context)
        reply = client.load(name, keep_alive=str(settings.get("model_keepalive") or "15m"),
                            options={"num_ctx": context}, timeout=float(settings.get("local_ai_timeout_seconds") or 180))
        measured = next((int(row.get("size") or 0) // 1024 ** 2 for row in client.ps() if row["name"].lower() == name.lower()), 0)
    if not measured:
        raise OllamaError("invalid_response", "Ollama accepted the load, but does not list the model as loaded.")
    registry.record_memory(store, name, measured, context)
    return {"name": name, "loaded": True, "metrics": reply["metrics"], "memory": {**memory, "measured_mb": measured}}


def unload(settings: dict[str, Any], name: str) -> dict[str, Any]:
    name = registry.require(name)
    with GATE.slot(name, wait_seconds=10):
        client = registry.client_for(settings)
        if not any(row["name"].lower() == name.lower() for row in client.ps()):
            return {"name": name, "loaded": False, "message": "The model was not loaded."}
        gone = client.unload(name)
    return {"name": name, "loaded": not gone}
