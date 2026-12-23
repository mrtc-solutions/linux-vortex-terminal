"""Operator settings stored locally with owner-only permissions."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

try:
    from .fileio import atomic_write, exclusive_file_lock, read_owner_text
except ImportError:  # pragma: no cover - direct module import
    from fileio import atomic_write, exclusive_file_lock, read_owner_text  # type: ignore

try:
    from security.guardian import policy_defaults
except ImportError:
    from backend.security.guardian import policy_defaults

DEFAULTS = {
    **policy_defaults("safe"),
    "developer_mode": False,
    "ollama_endpoint": "http://127.0.0.1:11434",
    "ai_enabled": True,
    "ai_verbosity": "balanced",
    # qwen2.5:3b is the confirmed primary local model. Llama 3.2 and the
    # other catalog entries are optional accelerators, never requirements.
    "model_primary": "qwen2.5:3b",
    "model_planner": "qwen2.5:3b",
    "model_fast": "qwen2.5:3b",
    "model_specialist": "gemma3:4b",
    # Multi-provider AI layer (conversation routing + cost protection).
    "local_primary_model": "qwen2.5:3b",
    "free_only_mode": True,
    "allow_paid_providers": False,
    "allow_unknown_pricing": False,
    "conversation_provider": "auto",
    "conversation_model": "",
    "secondary_ai_mode": "on-demand",
    "cloud_timeout_seconds": 30,
    "local_chat_timeout_seconds": 90,
    "model_timeout_seconds": 12,
    "model_max_parallel": 2,
    "model_keepalive": "15m",
    "gguf_enabled": True,
    "models_dir": "",
    # GGUF files are on-disk weights only; they are never treated as live
    # Ollama model identifiers. Qwen2.5 is the default for every role —
    # the Llama 3.2 file remains optional.
    "gguf_primary": "Qwen2.5-3B-Instruct-Q4_K_M.gguf",
    "gguf_planner": "Qwen2.5-3B-Instruct-Q4_K_M.gguf",
    "gguf_fast": "Qwen2.5-3B-Instruct-Q4_K_M.gguf",
    "gguf_specialist": "Qwen2.5-3B-Instruct-Q4_K_M.gguf",
    "gguf_ctx": 2048,
    "gguf_threads": 4,
    "gguf_timeout_seconds": 20,
    "llamafile_model": "",
    "llamafile_endpoint": "",
    "llamafile_gpu": False,
    "llamafile_timeout_seconds": 20,
    # Local orchestrator (models/orchestrator.py). "auto" picks the lowest-cost
    # adequate mode; anything else is an operator override.
    "local_ai_mode": "auto",
    "local_ai_council_participants": 2,
    "local_ai_council_timeout_seconds": 600,
    "local_ai_council_summary": False,
    "local_ai_timeout_seconds": 180,
    "local_ai_memory_reserve_mb": 1024,
    "local_ai_context_tokens": 2048,
    "local_ai_max_output_tokens": 384,
    "local_ai_max_retries": 1,
    "local_ai_max_downloads": 1,
    "local_ai_preferred_model": "",
    "local_ai_allow_fallback": True,
    "local_ai_fallback_model": "",
    "local_ai_specialist_coding": "",
    "local_ai_specialist_security_coding": "",
    "local_ai_specialist_security_analysis": "",
    "local_ai_specialist_ids": "",
    "first_run_complete": False,
    "host_tool_access": False,
    # Evidence-grounded intelligence: uses only installed models approved
    # through the existing model governance system; never downloads or upgrades.
    "intelligence_enabled": True,
    "intelligence_approved_models": "",  # optional comma-separated operator allow-list
    "intelligence_model_timeout_seconds": 90,
    # Authorized remote desktop. Transports default to verified TLS; plaintext
    # VNC needs this deployment-level opt-in *and* a per-session acknowledgement.
    "remote_desktop_allow_unencrypted": False,
    "remote_desktop_idle_seconds": 900,
    "remote_desktop_max_sessions": 4,
}


LOCAL_AI_MODES = ("auto", "fast", "specialist", "council")
_LOCAL_AI_BOUNDS = {
    "local_ai_council_participants": (2, 3),
    "local_ai_council_timeout_seconds": (60, 1800),
    "local_ai_timeout_seconds": (20, 900),
    "local_ai_memory_reserve_mb": (256, 8192),
    "local_ai_context_tokens": (1024, 4096),
    "local_ai_max_output_tokens": (64, 1024),
    "local_ai_max_retries": (0, 2),
    "local_ai_max_downloads": (1, 2),
}


def _clamp_local_ai(data: dict[str, Any]) -> None:
    if data.get("local_ai_mode") not in LOCAL_AI_MODES:
        data["local_ai_mode"] = "auto"
    for key, (low, high) in _LOCAL_AI_BOUNDS.items():
        data[key] = max(low, min(int(data[key]), high))
    # An answer budget as large as the context would leave no room for a question.
    data["local_ai_max_output_tokens"] = min(data["local_ai_max_output_tokens"], data["local_ai_context_tokens"] // 3)


def _load_backend_paths():
    try:
        from .vortex_backend import config_root, canonical
    except ImportError:
        from vortex_backend import config_root, canonical
    return config_root, canonical


def settings_path() -> Path:
    config_root, _ = _load_backend_paths()
    return config_root() / "settings.json"


def _typed_value(key: str, value: Any) -> Any:
    expected = type(DEFAULTS[key])
    if expected is bool:
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be a boolean")
        return value
    if expected is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
        return value
    if expected is str:
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        return value[:200]
    return value


def _load_settings_unlocked() -> dict[str, Any]:
    path = settings_path()
    data = dict(DEFAULTS)
    if path.is_file():
        try:
            loaded = json.loads(read_owner_text(path, max_bytes=256 * 1024))
            if isinstance(loaded, dict):
                for key, value in loaded.items():
                    if key not in DEFAULTS:
                        continue
                    try:
                        data[key] = _typed_value(key, value)
                    except ValueError:
                        # Corrupt or pre-typed files keep the compiled default.
                        continue
        except (OSError, ValueError):
            pass
    env_offline = str(os.environ.get("VORTEX_OFFLINE") or "").strip().lower()
    if env_offline in {"1", "true", "yes"}:
        data["offline"] = True
    if data.get("profile") not in {"safe", "standard", "expert"}:
        data["profile"] = "safe"
    if data.get("privacy_mode") not in {"local", "hybrid", "cloud"}:
        data["privacy_mode"] = "local"
    if data.get("ai_verbosity") not in {"brief", "balanced", "detailed"}:
        data["ai_verbosity"] = "balanced"
    if data.get("secondary_ai_mode") not in {"off", "on-demand", "auto", "consensus"}:
        data["secondary_ai_mode"] = "on-demand"
    # free_only_mode is the $0 guarantee; paid providers stay off unless the
    # operator explicitly turns free-only off AND allows paid providers.
    if data.get("free_only_mode") is True:
        data["allow_paid_providers"] = False
        data["allow_unknown_pricing"] = False
    data["conversation_provider"] = str(data.get("conversation_provider") or "auto")[:64]
    data["conversation_model"] = str(data.get("conversation_model") or "")[:200]
    data["local_primary_model"] = str(data.get("local_primary_model") or "qwen2.5:3b")[:120]
    data["cloud_timeout_seconds"] = max(5, min(int(data.get("cloud_timeout_seconds") or 30), 120))
    data["local_chat_timeout_seconds"] = max(10, min(int(data.get("local_chat_timeout_seconds") or 90), 600))
    data["model_timeout_seconds"] = max(2, min(int(data.get("model_timeout_seconds") or 12), 60))
    data["model_max_parallel"] = max(1, min(int(data.get("model_max_parallel") or 2), 3))
    data["gguf_ctx"] = max(512, min(int(data.get("gguf_ctx") or 2048), 8192))
    data["gguf_threads"] = max(1, min(int(data.get("gguf_threads") or 4), 8))
    data["gguf_timeout_seconds"] = max(2, min(int(data.get("gguf_timeout_seconds") or 20), 120))
    data["models_dir"] = str(data.get("models_dir") or "")[:300]
    for _role in ("gguf_primary", "gguf_planner", "gguf_fast", "gguf_specialist"):
        data[_role] = str(data.get(_role) or "")[:160]
    data["remote_desktop_idle_seconds"] = max(60, min(int(data.get("remote_desktop_idle_seconds") or 900), 86400))
    data["remote_desktop_max_sessions"] = max(1, min(int(data.get("remote_desktop_max_sessions") or 4), 16))
    _clamp_local_ai(data)
    data["auto_low_risk"] = data["profile"] in {"standard", "expert"}
    data["auto_medium_risk"] = False
    data["allow_root"] = False
    try:
        from models.router import DEFAULT_OLLAMA, loopback_http_endpoint
    except ImportError:
        from backend.models.router import DEFAULT_OLLAMA, loopback_http_endpoint
    canonical_endpoint = loopback_http_endpoint(str(data.get("ollama_endpoint") or ""), default="")
    data["ollama_endpoint"] = canonical_endpoint or DEFAULT_OLLAMA
    raw_llamafile_ep = str(data.get("llamafile_endpoint") or "").strip()
    data["llamafile_endpoint"] = loopback_http_endpoint(raw_llamafile_ep, default="") if raw_llamafile_ep else ""
    return data


def load_settings() -> dict[str, Any]:
    # Atomic replacement means readers never see partial JSON. They need no
    # shared lock and therefore stay cheap on hot health/model paths.
    return _load_settings_unlocked()


def save_settings(updates: dict[str, Any]) -> dict[str, Any]:
    _, canonical = _load_backend_paths()
    path = settings_path()
    with exclusive_file_lock(path):
        current = _load_settings_unlocked()
        for key, value in updates.items():
            if key not in DEFAULTS:
                raise ValueError(f"unknown setting: {key}")
            current[key] = _typed_value(key, value)
            # A mode the operator did not choose must never be saved silently.
            if key == "local_ai_mode" and value not in LOCAL_AI_MODES:
                raise ValueError("local_ai_mode must be auto, fast, specialist, or council")
        if current["privacy_mode"] not in {"local", "hybrid", "cloud"}:
            current["privacy_mode"] = "local"
        if current["profile"] not in {"safe", "standard", "expert"}:
            current["profile"] = "safe"
        if current.get("ai_verbosity") not in {"brief", "balanced", "detailed"}:
            current["ai_verbosity"] = "balanced"
        if current.get("secondary_ai_mode") not in {"off", "on-demand", "auto", "consensus"}:
            current["secondary_ai_mode"] = "on-demand"
        if current.get("free_only_mode") is True:
            current["allow_paid_providers"] = False
            current["allow_unknown_pricing"] = False
        current["conversation_provider"] = str(current.get("conversation_provider") or "auto")[:64]
        current["conversation_model"] = str(current.get("conversation_model") or "")[:200]
        current["local_primary_model"] = str(current.get("local_primary_model") or "qwen2.5:3b")[:120]
        current["cloud_timeout_seconds"] = max(5, min(int(current.get("cloud_timeout_seconds") or 30), 120))
        current["local_chat_timeout_seconds"] = max(10, min(int(current.get("local_chat_timeout_seconds") or 90), 600))
        current["model_timeout_seconds"] = max(2, min(int(current.get("model_timeout_seconds") or 12), 60))
        current["model_max_parallel"] = max(1, min(int(current.get("model_max_parallel") or 2), 3))
        current["gguf_ctx"] = max(512, min(int(current.get("gguf_ctx") or 2048), 8192))
        current["gguf_threads"] = max(1, min(int(current.get("gguf_threads") or 4), 8))
        current["gguf_timeout_seconds"] = max(2, min(int(current.get("gguf_timeout_seconds") or 20), 120))
        current["models_dir"] = str(current.get("models_dir") or "")[:300]
        current["remote_desktop_idle_seconds"] = max(60, min(int(current.get("remote_desktop_idle_seconds") or 900), 86400))
        current["remote_desktop_max_sessions"] = max(1, min(int(current.get("remote_desktop_max_sessions") or 4), 16))
        # Migrate the legacy "0m" keep-alive default (never user-selectable):
        # immediate unload forces a full model reload every turn on slow CPUs.
        if str(current.get("model_keepalive") or "").strip() in {"", "0", "0m", "0s"}:
            current["model_keepalive"] = "15m"
        for _role in ("gguf_primary", "gguf_planner", "gguf_fast", "gguf_specialist"):
            current[_role] = str(current.get(_role) or "")[:160]
        _clamp_local_ai(current)
        # Safe always confirms. HTTP/settings cannot unlock medium auto-run or root.
        current["auto_low_risk"] = current["profile"] in {"standard", "expert"}
        current["auto_medium_risk"] = False
        current["allow_root"] = False
        try:
            from models.router import DEFAULT_OLLAMA, loopback_http_endpoint
        except ImportError:
            from backend.models.router import DEFAULT_OLLAMA, loopback_http_endpoint
        canonical_endpoint = loopback_http_endpoint(str(current.get("ollama_endpoint") or ""), default="")
        current["ollama_endpoint"] = canonical_endpoint or DEFAULT_OLLAMA
        raw_llamafile_ep = str(current.get("llamafile_endpoint") or "").strip()
        current["llamafile_endpoint"] = loopback_http_endpoint(raw_llamafile_ep, default="") if raw_llamafile_ep else ""
        atomic_write(path, canonical(current), mode=0o600)
        return current
