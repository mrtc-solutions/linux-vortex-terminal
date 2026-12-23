"""Local secret slots. Values never go to logs, reports, or API responses."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

try:
    from .fileio import atomic_write, exclusive_file_lock, read_owner_text
except ImportError:  # pragma: no cover - direct module import
    from fileio import atomic_write, exclusive_file_lock, read_owner_text  # type: ignore

ALLOWED = ("ollama_token", "openai_api_key", "anthropic_api_key")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_SECRET_LEN = 4096


def _path() -> Path:
    try:
        from vortex_backend import config_root
    except ImportError:
        from backend.vortex_backend import config_root
    return config_root() / "secrets.json"


def status() -> dict[str, Any]:
    path = _path()
    configured = []
    if path.is_file():
        try:
            data = json.loads(read_owner_text(path, max_bytes=64 * 1024))
            configured = [key for key in ALLOWED if isinstance(data, dict) and data.get(key)]
        except (OSError, ValueError):
            configured = []
    return {"slots": ALLOWED, "configured": configured, "values": None}


def _loaded_values_internal() -> list[str]:
    """Internal-only secret values for redaction; never returned by any API."""
    path = _path()
    if not path.is_file():
        return []
    try:
        loaded = json.loads(read_owner_text(path, max_bytes=64 * 1024))
    except (OSError, ValueError):
        return []
    if not isinstance(loaded, dict):
        return []
    return [str(loaded[k]) for k in ALLOWED if loaded.get(k) and isinstance(loaded.get(k), str)]


def put(slot: str, value: str) -> dict[str, Any]:
    if slot not in ALLOWED:
        raise ValueError("unknown secret slot")
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError("secret value must be a string")
    if len(value) > _MAX_SECRET_LEN:
        raise ValueError(f"secret value exceeds maximum length ({_MAX_SECRET_LEN})")
    if _CONTROL_RE.search(value):
        raise ValueError("secret value must not contain control characters")
    path = _path()
    with exclusive_file_lock(path):
        data = {}
        if path.is_file():
            try:
                loaded = json.loads(read_owner_text(path, max_bytes=64 * 1024))
                data = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                data = {}
        if value:
            data[slot] = value
        else:
            data.pop(slot, None)
        atomic_write(path, json.dumps(data, sort_keys=True), mode=0o600)
    try:
        try:
            from .providers import keys as _keys
        except ImportError:
            from backend.providers import keys as _keys  # type: ignore
        _keys.invalidate_cache()
    except Exception:
        pass
    return status()
